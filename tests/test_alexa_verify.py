"""Alexa の受け口の送り主の確認。自作の認証局で署名し、正しい要求だけが通ることを確かめる（通信はしない）。"""
import asyncio
import base64
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from fastapi.testclient import TestClient

from src.config import settings
from src.core.interface_service import build_interface_controller
from src.web import alexa_verify
from src.web.alexa_verify import CERT_NAME, MAX_BODY_BYTES, AlexaVerificationError, AlexaVerifier, cert_url
from src.web.app import create_app

SKILL = "amzn1.ask.skill.test"
URL = "https://s3.amazonaws.com/echo.api/echo-api-cert-99.pem"
NOW = datetime(2026, 12, 17, 3, 0, tzinfo=timezone.utc)


def new_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def make_ca():
    key, name = new_key(), x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test CA")])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(NOW - timedelta(days=365)).not_valid_after(NOW + timedelta(days=365))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .sign(key, hashes.SHA256()))
    return key, cert


def make_leaf(ca, name=CERT_NAME, start=NOW - timedelta(days=1), end=NOW + timedelta(days=30)):
    ca_key, ca_cert = ca
    key = new_key()
    cert = (x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)]))
            .issuer_name(ca_cert.subject).public_key(key.public_key()).serial_number(2)
            .not_valid_before(start).not_valid_after(end)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256()))
    return key, cert.public_bytes(serialization.Encoding.PEM)


@pytest.fixture(scope="module")
def ca():
    return make_ca()


@pytest.fixture(scope="module")
def leaf(ca):
    return make_leaf(ca)


def envelope(skill=SKILL, timestamp="2026-12-17T03:00:00Z", **request):
    return {"version": "1.0", "session": {"application": {"applicationId": skill}},
            "context": {"System": {"application": {"applicationId": skill}}},
            "request": {"type": "LaunchRequest", "timestamp": timestamp, **request}}


def signed(key, data, url=URL):
    body = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode("utf-8")
    signature = key.sign(body, padding.PKCS1v15(), hashes.SHA256())
    return {"signaturecertchainurl": url, "signature-256": base64.b64encode(signature).decode()}, body


def verifier(ca, pem, skill=SKILL, now=NOW):
    return AlexaVerifier(skill, fetch=AsyncMock(return_value=pem), roots=[ca[1]], now=lambda: now)


async def test_valid_request_passes_and_certificate_is_fetched_once(ca, leaf):
    v = verifier(ca, leaf[1])
    for _ in range(2):
        assert (await v.verify(*signed(leaf[0], envelope())))["request"]["type"] == "LaunchRequest"
    v._fetch.assert_awaited_once_with(URL)


@pytest.mark.parametrize("stamp, ok", [
    ("2026-12-17T02:57:30Z", True), ("2026-12-17T02:57:29Z", False),
    ("2026-12-17T03:02:30Z", True), ("2026-12-17T03:02:31Z", False),
    ("2026-12-17T12:00:00+09:00", True), ("2026-12-17T03:00:00.12Z", True),
    ("2026-12-16T22:00:00-05:00", True), ("２０２６-12-17T03:00:00Z", False),
    ("2026-12-17T03:00:00", False), ("2026-13-17T03:00:00Z", False), ("", False), (None, False), (1797476400, False)])
async def test_timestamp(ca, leaf, stamp, ok):
    call = verifier(ca, leaf[1]).verify(*signed(leaf[0], envelope(timestamp=stamp)))
    if ok:
        await call
    else:
        with pytest.raises(AlexaVerificationError, match="時刻"):
            await call


@pytest.mark.parametrize("data", [
    envelope(skill="amzn1.ask.skill.other"), envelope(skill=None), envelope(skill="日本語"),
    {"request": envelope()["request"]}, {**envelope(), "session": {"application": {"applicationId": "other"}}},
    {**envelope(), "context": {"System": {"application": "x"}}}])
async def test_other_skill_is_rejected_before_fetching(ca, leaf, data):
    v = verifier(ca, leaf[1])
    with pytest.raises(AlexaVerificationError, match="スキル ID"):
        await v.verify(*signed(leaf[0], data))
    v._fetch.assert_not_awaited()


@pytest.mark.parametrize("skill", ["", "  "])
async def test_unset_skill_id_rejects_everything(ca, leaf, skill):
    with pytest.raises(AlexaVerificationError, match="未設定"):
        await verifier(ca, leaf[1], skill=skill).verify(*signed(leaf[0], envelope(skill=skill)))


async def test_tampered_body_and_foreign_key(ca, leaf):
    headers, body = signed(leaf[0], envelope())
    with pytest.raises(AlexaVerificationError, match="署名が本文"):
        await verifier(ca, leaf[1]).verify(headers, body.replace(b"LaunchRequest", b"IntentRequest"))
    with pytest.raises(AlexaVerificationError, match="署名が本文"):
        await verifier(ca, leaf[1]).verify(*signed(new_key(), envelope()))


@pytest.mark.parametrize("missing", ["signaturecertchainurl", "signature-256"])
async def test_missing_header(ca, leaf, missing):
    headers, body = signed(leaf[0], envelope())
    del headers[missing]
    with pytest.raises(AlexaVerificationError, match="ヘッダー"):
        await verifier(ca, leaf[1]).verify(headers, body)


@pytest.mark.parametrize("body", [b"", b"not json", b"[]", b"[" * 60000, b"\xff\xfe"])
async def test_malformed_body(ca, leaf, body):
    with pytest.raises(AlexaVerificationError, match="本文"):
        await verifier(ca, leaf[1]).verify(*signed(leaf[0], body))


async def test_untrusted_wrong_name_and_expired_certificates(ca, leaf):
    cases = [make_leaf(make_ca()), make_leaf(ca, name="example.com"),
             make_leaf(ca, start=NOW - timedelta(days=9), end=NOW - timedelta(days=1)),
             make_leaf(ca, start=NOW + timedelta(days=1))]
    for key, pem in cases:
        with pytest.raises(AlexaVerificationError, match="信頼"):
            await verifier(ca, pem).verify(*signed(key, envelope()))
    with pytest.raises(AlexaVerificationError, match="取得"):
        await verifier(ca, b"garbage").verify(*signed(leaf[0], envelope()))


async def test_cached_certificate_stops_working_when_it_expires(ca):
    key, pem = make_leaf(ca, end=NOW + timedelta(minutes=5))
    clock = [NOW]
    v = AlexaVerifier(SKILL, fetch=AsyncMock(return_value=pem), roots=[ca[1]], now=lambda: clock[0])
    await v.verify(*signed(key, envelope()))
    clock[0] = NOW + timedelta(minutes=6)  # 控えの期限（1時間）より前に、証明書だけが切れる
    with pytest.raises(AlexaVerificationError, match="信頼"):
        await v.verify(*signed(key, envelope(timestamp="2026-12-17T03:06:00Z")))


async def test_waiting_for_other_fetches_has_a_time_limit(ca, leaf, monkeypatch):
    monkeypatch.setattr(alexa_verify, "FETCH_SECONDS", 0.2)
    monkeypatch.setattr(alexa_verify, "WAIT_SECONDS", 0.3)

    async def hang(url):
        await asyncio.sleep(60)
    v = AlexaVerifier(SKILL, fetch=hang, roots=[ca[1]], now=lambda: NOW)
    urls = [URL.replace("99", str(n)) for n in range(6)]
    start = asyncio.get_running_loop().time()
    results = await asyncio.gather(*(v.verify(*signed(leaf[0], envelope(), url=u)) for u in urls), return_exceptions=True)
    assert asyncio.get_running_loop().time() - start < 1
    assert all(isinstance(r, AlexaVerificationError) for r in results)
    assert v._waiting == 0 and not v._lock.locked()


async def test_request_behind_a_hanging_fetch_still_passes(ca, leaf, monkeypatch):
    monkeypatch.setattr(alexa_verify, "FETCH_SECONDS", 0.05)
    monkeypatch.setattr(alexa_verify, "WAIT_SECONDS", 5)
    bad = URL.replace("99", "1")

    async def fetch(url):
        if url == bad:
            await asyncio.sleep(60)
        return leaf[1]
    v = AlexaVerifier(SKILL, fetch=fetch, roots=[ca[1]], now=lambda: NOW)
    first, second = await asyncio.gather(v.verify(*signed(leaf[0], envelope(), url=bad)),
                                         v.verify(*signed(leaf[0], envelope())), return_exceptions=True)
    assert isinstance(first, AlexaVerificationError) and bad in v._failed
    assert second["request"]["type"] == "LaunchRequest"


async def test_expired_saved_certificate_is_fetched_again(ca, leaf):
    key, pem = make_leaf(ca, end=NOW + timedelta(minutes=5))
    clock = [NOW]
    fetch = AsyncMock(side_effect=[pem, leaf[1]])
    v = AlexaVerifier(SKILL, fetch=fetch, roots=[ca[1]], now=lambda: clock[0])
    await v.verify(*signed(key, envelope()))
    clock[0] = NOW + timedelta(minutes=6)
    await v.verify(*signed(leaf[0], envelope(timestamp="2026-12-17T03:06:00Z")))
    assert fetch.await_count == 2


@pytest.mark.parametrize("reply, ok", [
    (httpx.Response(200, content=b"cert"), True), (httpx.Response(404), False),
    (httpx.Response(302, headers={"location": "https://evil.example/"}), False),
    (httpx.Response(200, content=b"x" * (alexa_verify.MAX_CERT_BYTES + 1)), False)])
async def test_fetch_cert(monkeypatch, reply, ok):
    seen, client = [], httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: seen.append(str(request.url)) or reply)
    monkeypatch.setattr(alexa_verify.httpx, "AsyncClient", lambda **kw: client(transport=transport, **kw))
    if ok:
        assert await alexa_verify.fetch_cert(URL) == b"cert"
    else:
        with pytest.raises(AlexaVerificationError):
            await alexa_verify.fetch_cert(URL)
    assert seen == [URL]


async def test_disconnect_while_reading_is_not_a_server_error(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "layout_file_path", tmp_path / "layout.json")
    sent = []

    async def receive():
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
             "path": "/api/alexa/skill", "raw_path": b"/api/alexa/skill", "query_string": b"", "root_path": "",
             "headers": [], "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 8000)}
    await create_app(build_interface_controller(mock_mode=True))(scope, receive, send)
    assert sent[0]["status"] == 400


async def test_known_bad_url_does_not_take_a_place_in_the_queue(ca, leaf):
    gate, bad = asyncio.Event(), URL.replace("99", "1")

    async def fetch(url):
        if url == bad:
            raise OSError("x")
        await gate.wait()
        return leaf[1]
    v = AlexaVerifier(SKILL, fetch=fetch, roots=[ca[1]], now=lambda: NOW)
    with pytest.raises(AlexaVerificationError):
        await v.verify(*signed(leaf[0], envelope(), url=bad))
    good = asyncio.create_task(v.verify(*signed(leaf[0], envelope())))
    await asyncio.sleep(0.01)
    for _ in range(20):
        with pytest.raises(AlexaVerificationError, match="少し前"):
            await v.verify(*signed(leaf[0], envelope(), url=bad))
    assert v._waiting == 1
    gate.set()
    await good


async def test_wildcard_certificate_is_not_enough(ca):
    key, pem = make_leaf(ca, name="*.amazon.com")
    with pytest.raises(AlexaVerificationError, match="名前"):
        await verifier(ca, pem).verify(*signed(key, envelope()))


async def test_concurrent_requests_share_one_fetch_and_the_queue_is_bounded(ca, leaf):
    gate, calls = asyncio.Event(), []

    async def slow(url):
        calls.append(url)
        await gate.wait()
        return leaf[1]
    v = AlexaVerifier(SKILL, fetch=slow, roots=[ca[1]], now=lambda: NOW)
    tasks = [asyncio.create_task(v.verify(*signed(leaf[0], envelope()))) for _ in range(alexa_verify.MAX_WAITING)]
    await asyncio.sleep(0.01)
    with pytest.raises(AlexaVerificationError, match="混み合"):
        await v.verify(*signed(leaf[0], envelope()))
    gate.set()
    await asyncio.gather(*tasks)
    assert calls == [URL] and v._waiting == 0


@pytest.mark.parametrize("error", [httpx.ConnectError("x"), httpx.InvalidURL("x"), OSError("x"), asyncio.TimeoutError()])
async def test_failed_fetch_is_retried_only_after_a_while(ca, leaf, error):
    clock = [NOW]
    fetch = AsyncMock(side_effect=error)
    v = AlexaVerifier(SKILL, fetch=fetch, roots=[ca[1]], now=lambda: clock[0])
    for _ in range(3):
        with pytest.raises(AlexaVerificationError, match="取得"):
            await v.verify(*signed(leaf[0], envelope()))
    assert fetch.await_count == 1
    fetch.side_effect, fetch.return_value = None, leaf[1]
    clock[0] = NOW + timedelta(seconds=61)
    await v.verify(*signed(leaf[0], envelope()))


async def test_replaced_certificate_is_picked_up(ca, leaf):
    clock, new = [NOW], make_leaf(ca)
    fetch = AsyncMock(side_effect=[leaf[1], new[1]])
    v = AlexaVerifier(SKILL, fetch=fetch, roots=[ca[1]], now=lambda: clock[0])
    await v.verify(*signed(leaf[0], envelope()))
    clock[0] = NOW + timedelta(hours=1)
    await v.verify(*signed(new[0], envelope(timestamp="2026-12-17T04:00:00Z")))


async def test_unusable_root_store_rejects(ca, leaf, tmp_path, monkeypatch):
    monkeypatch.setattr(alexa_verify.certifi, "where", lambda: str(tmp_path / "missing.pem"))
    v = AlexaVerifier(SKILL, fetch=AsyncMock(return_value=leaf[1]), now=lambda: NOW)
    with pytest.raises(AlexaVerificationError, match="認証局"):
        await v.verify(*signed(leaf[0], envelope()))
    (tmp_path / "missing.pem").write_bytes(b"")
    v._failed.clear()
    with pytest.raises(AlexaVerificationError, match="認証局"):
        await v.verify(*signed(leaf[0], envelope()))


def test_default_roots_skip_unreadable_certificates(tmp_path, monkeypatch, ca):
    assert len(alexa_verify._roots()) > 50
    good = ca[1].public_bytes(serialization.Encoding.PEM)
    bundle = tmp_path / "roots.pem"
    bundle.write_bytes(b"-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n" + good)
    monkeypatch.setattr(alexa_verify.certifi, "where", lambda: str(bundle))
    assert alexa_verify._roots() == [ca[1]]


@pytest.mark.parametrize("url", [
    URL, "https://s3.amazonaws.com:443/echo.api/echo-api-cert-99.pem", "HTTPS://S3.AMAZONAWS.COM/echo.api/echo-api-cert-99.pem",
    "https://s3.amazonaws.com/echo.api/../echo.api/echo-api-cert-99.pem"])
def test_accepted_urls_are_normalized(url):
    assert cert_url(url) == URL


@pytest.mark.parametrize("url", [
    "http://s3.amazonaws.com/echo.api/c.pem", "https://notamazon.com/echo.api/c.pem",
    "https://s3.amazonaws.com/EcHo.aPi/c.pem", "https://s3.amazonaws.com/invalid.path/c.pem",
    "https://s3.amazonaws.com:563/echo.api/c.pem", "https://s3.amazonaws.com:x/echo.api/c.pem",
    "https://s3.amazonaws.com/echo.api/../other/c.pem", "https://s3.amazonaws.com/echo.api/%2e%2e/other/c.pem",
    "https://s3.amazonaws.com@evil.example/echo.api/c.pem", "https://u:p@s3.amazonaws.com/echo.api/c.pem",
    "https://s3.amazonaws.com.evil.example/echo.api/c.pem", "https://s3.amazonaws.com/echo.api/c.pem?x=1", "", "//",
    "https://s3.amazonaws.com/echo.api/" + "a" * 70000])
def test_rejected_urls(url):
    with pytest.raises(AlexaVerificationError, match="URL"):
        cert_url(url)


def test_endpoint_rejects_unsigned_and_accepts_signed(tmp_path, monkeypatch, ca, leaf):
    monkeypatch.setattr(settings, "layout_file_path", tmp_path / "layout.json")
    monkeypatch.setattr(settings, "alexa_skill_id", SKILL)
    controller = build_interface_controller(mock_mode=True)
    controller.echonet_client.set_air_purifier_state = AsyncMock()
    app = create_app(controller)
    assert app.state.alexa_verifier.skill_id == SKILL
    intent = envelope(type="IntentRequest", intent={"name": "HumidifierIntent", "slots": {"action": {"value": "つけて"}}})
    with TestClient(app) as client:
        for kwargs in ({"json": intent}, {"content": b""}, {"content": b"x" * (MAX_BODY_BYTES + 1)}):
            response = client.post("/api/alexa/skill", **kwargs)
            assert response.status_code == 400 and response.json() == {"detail": "Bad Request"}
        controller.echonet_client.set_air_purifier_state.assert_not_called()
        app.state.alexa_verifier = verifier(ca, leaf[1])
        headers, body = signed(leaf[0], envelope())
        response = client.post("/api/alexa/skill", content=body, headers=headers)
        odd = envelope(type="IntentRequest", intent={"name": "HumidifierIntent", "slots": {"action": {"value": ["on"]}}})
        headers2, body2 = signed(leaf[0], odd)
        assert "つけて、または" in client.post("/api/alexa/skill", content=body2, headers=headers2).text
        assert response.status_code == 200 and "空間コンフォート" in response.json()["response"]["outputSpeech"]["text"]
