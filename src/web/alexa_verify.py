"""Alexa からの要求かを確かめる（公開している受け口 /api/alexa/skill 用）。

条件は Amazon の「Host a Custom Skill as a Web Service」の決まりに合わせる:
スキル ID の一致、時刻のずれ 150 秒以内、証明書の URL・期限・名前・信頼の連鎖、本文の署名（Signature-256）。
一つでも欠ければ拒む。ALEXA_SKILL_ID が未設定のときも拒む（確かめられないまま通さない）。
"""
import asyncio
import base64
import binascii
import hmac
import json
import posixpath
import re
import warnings
from datetime import datetime, timezone
from typing import Awaitable, Callable, Mapping, Optional, Sequence
from urllib.parse import urlsplit

import certifi
import httpx
from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.utils import CryptographyDeprecationWarning
from cryptography.x509.verification import PolicyBuilder, Store, VerificationError

CERT_HOST = "s3.amazonaws.com"
CERT_PATH = "/echo.api/"
CERT_NAME = "echo-api.amazon.com"
TOLERANCE_SECONDS = 150
MAX_BODY_BYTES = 64 * 1024
MAX_CERT_BYTES = 64 * 1024
MAX_URL_LENGTH = 300
MAX_CACHED_CERTS = 8
CERT_CACHE_SECONDS = 3600
FETCH_SECONDS = 3
WAIT_SECONDS = 5  # 順番待ちと取得を合わせた上限（Alexa は約 8 秒で打ち切る）
MAX_WAITING = 8
MAX_FAILED = 64
FAILED_SECONDS = 60
TIMESTAMP = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,6}))?(Z|[+-]\d\d:\d\d)", re.ASCII)


class AlexaVerificationError(Exception):
    """Alexa からの要求と確かめられなかった。文言はログ用で、相手には返さない。"""


def cert_url(value: str) -> str:
    """証明書の URL を確かめ、取得に使う正規化した URL を返す（Amazon の S3 の決まった場所以外には取りに行かない）。"""
    if len(value) > MAX_URL_LENGTH:
        raise AlexaVerificationError("証明書の URL が不正です")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise AlexaVerificationError("証明書の URL が不正です") from None
    path = posixpath.normpath(parts.path)
    if (parts.scheme.lower() != "https" or (parts.hostname or "").lower() != CERT_HOST or port not in (None, 443)
            or parts.username is not None or parts.password is not None or parts.query or parts.fragment
            or not re.fullmatch(re.escape(CERT_PATH) + r"[A-Za-z0-9._/-]+", path)):
        raise AlexaVerificationError("証明書の URL が不正です")
    return f"https://{CERT_HOST}{path}"


async def fetch_cert(url: str) -> bytes:
    async with httpx.AsyncClient(timeout=FETCH_SECONDS, follow_redirects=False) as client:
        async with client.stream("GET", url) as response:
            if response.status_code != 200:
                raise AlexaVerificationError("証明書を取得できません")
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data.extend(chunk)
                if len(data) > MAX_CERT_BYTES:
                    raise AlexaVerificationError("証明書が大きすぎます")
            return bytes(data)


def _roots() -> Sequence[x509.Certificate]:
    """信頼する認証局。古い形式で読めないものが混じっていても、その 1 枚だけを飛ばす（全体を止めない）。"""
    roots = []
    with open(certifi.where(), "rb") as f, warnings.catch_warnings():
        warnings.simplefilter("ignore", CryptographyDeprecationWarning)
        for pem in re.findall(rb"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", f.read(), re.S):
            try:
                roots.append(x509.load_pem_x509_certificate(pem))
            except ValueError:
                continue
    return roots


class AlexaVerifier:
    def __init__(self, skill_id: str, *, fetch: Callable[[str], Awaitable[bytes]] = fetch_cert,
                 roots: Optional[Sequence[x509.Certificate]] = None,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self.skill_id = skill_id.strip()
        self._fetch, self._roots, self._now = fetch, roots, now
        self._store: Optional[Store] = None
        self._certs: dict[str, tuple[datetime, list[x509.Certificate]]] = {}
        self._failed: dict[str, datetime] = {}
        self._lock, self._waiting = asyncio.Lock(), 0

    async def verify(self, headers: Mapping[str, str], body: bytes) -> dict:
        """確かめた本文を返す。headers のキーは小文字か、大文字小文字を区別しないもの（Starlette の Headers）。

        通らなければ AlexaVerificationError。通信の要らない確認を先にする。"""
        if not self.skill_id:
            raise AlexaVerificationError("ALEXA_SKILL_ID が未設定です")
        url, signature = headers.get("signaturecertchainurl"), headers.get("signature-256")
        if not url or not signature:
            raise AlexaVerificationError("署名のヘッダーがありません")
        url = cert_url(url)
        try:
            signature_bytes = base64.b64decode(signature, validate=True)
        except (binascii.Error, ValueError):
            raise AlexaVerificationError("署名の形が不正です") from None
        try:
            data = json.loads(body)
        except (ValueError, RecursionError):
            raise AlexaVerificationError("本文が JSON ではありません") from None
        if not isinstance(data, dict):
            raise AlexaVerificationError("本文の形が不正です")
        self._check_skill_id(data)
        self._check_timestamp(data)  # 受け取った時点で比べる（このあとの取得は WAIT_SECONDS まで）
        leaf = await self._leaf(url)
        try:
            leaf.public_key().verify(signature_bytes, body, padding.PKCS1v15(), hashes.SHA256())
        except InvalidSignature:
            raise AlexaVerificationError("署名が本文と合いません") from None
        return data

    def _check_skill_id(self, data: dict) -> None:
        found = []
        for keys in (("context", "System", "application"), ("session", "application")):
            node = data
            for key in keys:
                node = node.get(key) if isinstance(node, dict) else None
            if node is not None:
                found.append(node.get("applicationId") if isinstance(node, dict) else None)
        if not found or not all(isinstance(v, str) and hmac.compare_digest(v.encode("utf-8", "replace"),
                                                                           self.skill_id.encode("utf-8")) for v in found):
            raise AlexaVerificationError("スキル ID が一致しません")

    def _check_timestamp(self, data: dict) -> None:
        request = data.get("request")
        value = request.get("timestamp") if isinstance(request, dict) else None
        match = TIMESTAMP.fullmatch(value) if isinstance(value, str) else None
        if not match:
            raise AlexaVerificationError("時刻がありません")
        try:
            # Python 3.10 の fromisoformat は Z と、3・6 桁以外の小数を読めない
            base, fraction, zone = match.groups()
            sent = datetime.fromisoformat(f"{base}.{(fraction or '0'):0<6}{'+00:00' if zone == 'Z' else zone}")
            drift = abs((self._now() - sent).total_seconds())
        except (ValueError, OverflowError):
            raise AlexaVerificationError("時刻が不正です") from None
        if drift > TOLERANCE_SECONDS:
            raise AlexaVerificationError("時刻がずれています")

    async def _leaf(self, url: str) -> x509.Certificate:
        saved = self._certs.get(url)
        if saved and self._age(saved[0]) < CERT_CACHE_SECONDS:
            try:
                return self._trusted(saved[1])  # 期限切れを見逃さないよう、控えを使うときも毎回確かめる
            except AlexaVerificationError:
                pass  # 期限が切れた控えは取り直す
        # 署名を確かめる前に外へ取りに行くので、取得は1つずつにし、待つ数・時間と、失敗した URL の取り直しを抑える
        self._reject_if_failed(url)
        if self._waiting >= MAX_WAITING:
            raise AlexaVerificationError("証明書の取得が混み合っています")
        self._waiting += 1
        try:
            return await asyncio.wait_for(self._refresh(url, saved), WAIT_SECONDS)
        except asyncio.TimeoutError:
            raise AlexaVerificationError("証明書の取得が時間内に終わりません") from None
        finally:
            self._waiting -= 1

    async def _refresh(self, url: str, saved: Optional[tuple]) -> x509.Certificate:
        async with self._lock:
            latest = self._certs.get(url)
            if latest is not None and latest is not saved:  # 待っている間に、ほかの要求が取ってきた
                return self._trusted(latest[1])
            self._reject_if_failed(url)
            self._certs.pop(url, None)
            try:
                chain = await self._load(url)
                leaf = self._trusted(chain)
            except AlexaVerificationError:
                self._remember(self._failed, url, self._now(), MAX_FAILED)
                raise
            self._failed.pop(url, None)
            self._remember(self._certs, url, (self._now(), chain), MAX_CACHED_CERTS)
            return leaf

    def _reject_if_failed(self, url: str) -> None:
        failed = self._failed.get(url)
        if failed and self._age(failed) < FAILED_SECONDS:
            raise AlexaVerificationError("証明書を取得できません（少し前に失敗）")

    def _age(self, since: datetime) -> float:
        return abs((self._now() - since).total_seconds())

    @staticmethod
    def _remember(store: dict, key: str, value, limit: int) -> None:
        store.pop(key, None)
        while len(store) >= limit:
            store.pop(next(iter(store)))
        store[key] = value

    async def _load(self, url: str) -> list[x509.Certificate]:
        try:
            return x509.load_pem_x509_certificates(await asyncio.wait_for(self._fetch(url), FETCH_SECONDS))
        except (httpx.HTTPError, httpx.InvalidURL, asyncio.TimeoutError, OSError, ValueError):
            raise AlexaVerificationError("証明書を取得できません") from None

    def _trusted(self, chain: list[x509.Certificate]) -> x509.Certificate:
        """信頼の連鎖・期限・名前を確かめ、署名に使う証明書を返す。"""
        if self._store is None:
            try:
                self._store = Store(self._roots if self._roots is not None else _roots())
            except (OSError, ValueError) as exc:
                raise AlexaVerificationError(f"信頼する認証局の一覧を読めません（{type(exc).__name__}）") from None
        leaf = chain[0]
        try:
            policy = PolicyBuilder().store(self._store).time(self._now())
            policy.build_server_verifier(x509.DNSName(CERT_NAME)).verify(leaf, chain[1:])
            names = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(x509.DNSName)
        except (VerificationError, ValueError, x509.ExtensionNotFound):
            raise AlexaVerificationError("証明書を信頼できません") from None
        # 上の確認は *.amazon.com のような証明書も通すので、名前そのものが入っていることも確かめる
        if CERT_NAME not in (name.lower() for name in names):
            raise AlexaVerificationError("証明書を信頼できません（名前が違います）")
        if not isinstance(leaf.public_key(), rsa.RSAPublicKey):
            raise AlexaVerificationError("証明書の鍵の種類が違います")
        return leaf
