"""Alexa からの要求かを確かめる（公開している受け口 /api/alexa/skill 用）。

条件は Amazon の「Host a Custom Skill as a Web Service」の決まりに合わせる:
スキル ID の一致、時刻のずれ 150 秒以内、証明書の URL・期限・名前・信頼の連鎖、本文の署名（Signature-256）。
一つでも欠ければ拒む。ALEXA_SKILL_ID が未設定のときも拒む（確かめられないまま通さない）。
"""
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
MAX_CACHED_CERTS = 8
TIMESTAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{1,6})?(Z|[+-]\d\d:\d\d)")


class AlexaVerificationError(Exception):
    """Alexa からの要求と確かめられなかった。文言はログ用で、相手には返さない。"""


def cert_url(value: str) -> str:
    """証明書の URL を確かめ、取得に使う正規化した URL を返す（Amazon の S3 の決まった場所以外には取りに行かない）。"""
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
    async with httpx.AsyncClient(timeout=3.0, follow_redirects=False) as client:
        async with client.stream("GET", url) as response:
            if response.status_code != 200:
                raise AlexaVerificationError("証明書を取得できません")
            data = b""
            async for chunk in response.aiter_bytes():
                data += chunk
                if len(data) > MAX_CERT_BYTES:
                    raise AlexaVerificationError("証明書が大きすぎます")
            return data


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
        self._certs: dict[str, list[x509.Certificate]] = {}

    async def verify(self, headers: Mapping[str, str], body: bytes) -> dict:
        """確かめた本文を返す。通らなければ AlexaVerificationError。通信の要らない確認を先にする。"""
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
        self._check_timestamp(data)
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
        if not isinstance(value, str) or not TIMESTAMP.fullmatch(value):
            raise AlexaVerificationError("時刻がありません")
        try:
            # Python 3.10 の fromisoformat は Z と、3・6 桁以外の小数を読めない
            base, fraction, zone = re.fullmatch(r"([^.Z+]+?)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)", value).groups()
            sent = datetime.fromisoformat(f"{base}.{(fraction or '0'):0<6}{'+00:00' if zone == 'Z' else zone}")
            drift = abs((self._now() - sent).total_seconds())
        except (ValueError, OverflowError):
            raise AlexaVerificationError("時刻が不正です") from None
        if drift > TOLERANCE_SECONDS:
            raise AlexaVerificationError("時刻がずれています")

    async def _leaf(self, url: str) -> x509.Certificate:
        chain = self._certs.get(url)
        if chain is None:
            try:
                chain = x509.load_pem_x509_certificates(await self._fetch(url))
            except (httpx.HTTPError, ValueError):
                raise AlexaVerificationError("証明書を取得できません") from None
        # 期限切れを見逃さないよう、控えを使うときも毎回確かめる
        if self._store is None:
            self._store = Store(self._roots if self._roots is not None else _roots())
        try:
            policy = PolicyBuilder().store(self._store).time(self._now())
            policy.build_server_verifier(x509.DNSName(CERT_NAME)).verify(chain[0], chain[1:])
        except (VerificationError, ValueError):
            self._certs.pop(url, None)
            raise AlexaVerificationError("証明書を信頼できません") from None
        if not isinstance(chain[0].public_key(), rsa.RSAPublicKey):
            raise AlexaVerificationError("証明書の鍵の種類が違います")
        if url not in self._certs and len(self._certs) >= MAX_CACHED_CERTS:
            self._certs.pop(next(iter(self._certs)))
        self._certs[url] = chain
        return chain[0]
