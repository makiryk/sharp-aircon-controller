import base64
import hashlib
import hmac
import json
from unittest.mock import patch
import httpx
import pytest
from src.adapters.switchbot.client import SwitchBotClient, _generate_headers


def test_signature():
    with patch("src.adapters.switchbot.client.time.time", return_value=1234.5), patch("src.adapters.switchbot.client.uuid.uuid4", return_value="nonce"):
        headers = _generate_headers("token", "secret")
    expected = base64.b64encode(hmac.new(b"secret", b"token1234500nonce", hashlib.sha256).digest()).decode()
    assert headers == {"Authorization": "token", "sign": expected, "nonce": "nonce", "t": "1234500", "Content-Type": "application/json"}


def test_status_and_ir():
    requests = []
    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"statusCode": 100, "body": {"temperature": 23.8, "humidity": 55, "battery": 98}})
    client = SwitchBotClient("token", "secret", transport=httpx.MockTransport(handler))
    assert client.get_meter_status("meter") == {"temperature": 23.8, "humidity": 55, "battery": 98}
    assert client.set_aircon_ir("ir", 25, "cool", "auto", "on")
    assert requests[0].url.path == "/v1.1/devices/meter/status"
    assert json.loads(requests[1].content) == {"command": "setAll", "commandType": "command", "parameter": "25,2,1,on"}


def test_hub2_without_battery():
    # Real Hub 2 response (2026-11-01): temperature/humidity sensor, no battery field.
    body = {"version": "V4.1-3.0", "temperature": 24.7, "lightLevel": 1, "humidity": 48,
            "deviceId": "C00000000002", "deviceType": "Hub 2", "hubDeviceId": "C00000000002"}
    client = SwitchBotClient("token", "secret", transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"statusCode": 100, "body": body})))
    assert client.get_meter_status("C00000000002") == {"temperature": 24.7, "humidity": 48}


@pytest.mark.parametrize("status,payload,error", [
    (200, {"statusCode": 100, "body": {"deviceType": "Curtain3", "battery": 90}}, ValueError),
    (401, {}, httpx.HTTPStatusError), (200, {"statusCode": 190}, ValueError), (200, {"statusCode": 100, "body": {"temperature": 25, "humidity": 101, "battery": 50}}, ValueError)])
def test_errors(status, payload, error):
    client = SwitchBotClient("token", "secret", transport=httpx.MockTransport(lambda r: httpx.Response(status, json=payload)))
    with pytest.raises(error):
        client.get_meter_status("meter")


def test_missing_credentials_mock():
    assert SwitchBotClient("", "").get_meter_status("")["temperature"] == 24.5
