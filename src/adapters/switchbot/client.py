"""SwitchBot Open API v1.1 adapter."""
import base64
import hashlib
import hmac
import math
import time
import uuid
from urllib.parse import quote
import httpx
from src.config import settings


def _generate_headers(token: str, secret: str) -> dict:
    nonce = str(uuid.uuid4())
    timestamp = str(round(time.time() * 1000))
    signature = hmac.new(secret.encode(), f"{token}{timestamp}{nonce}".encode(), hashlib.sha256).digest()
    return {"Authorization": token, "sign": base64.b64encode(signature).decode(),
            "nonce": nonce, "t": timestamp, "Content-Type": "application/json"}


class SwitchBotClient:
    BASE_URL = "https://api.switch-bot.com/v1.1"
    _generate_headers = staticmethod(_generate_headers)

    def __init__(self, token=None, secret=None, mock_mode=False, timeout=2.0, transport=None):
        self.token = settings.switchbot_token if token is None else token
        self.secret = settings.switchbot_secret if secret is None else secret
        self.mock_mode = mock_mode or not (self.token and self.secret)
        self.timeout, self.transport = timeout, transport

    def _request(self, method, device_id, endpoint, **kwargs):
        if not device_id:
            raise ValueError("Device ID is not configured")
        with httpx.Client(timeout=self.timeout, transport=self.transport) as client:
            response = client.request(method, f"{self.BASE_URL}/devices/{quote(device_id, safe='')}/{endpoint}",
                                      headers=_generate_headers(self.token, self.secret), **kwargs)
            response.raise_for_status()
            payload = response.json()
        if payload.get("statusCode") != 100:
            raise ValueError("SwitchBot API rejected request")
        return payload.get("body", {})

    def get_meter_status(self, device_id: str) -> dict:
        if self.mock_mode:
            return {"temperature": 24.5, "humidity": 55, "battery": 98}
        body = self._request("GET", device_id, "status")
        # Hub 2 has a temperature/humidity sensor but no battery, so "battery" is optional.
        values = {key: float(body[key]) for key in ("temperature", "humidity", "battery") if key in body}
        if "temperature" not in values or "humidity" not in values:
            raise ValueError("SwitchBot device reports no temperature/humidity")
        if not all(math.isfinite(v) for v in values.values()) or not 0 <= values['humidity'] <= 100 \
                or not 0 <= values.get('battery', 100) <= 100:
            raise ValueError("Invalid SwitchBot measurement")
        return values

    def set_aircon_ir(self, device_id: str, temp: float, mode: str, volume: str, power: str) -> bool:
        modes = {"auto": 1, "cool": 2, "dry": 3, "fan": 4, "heat": 5}
        volumes = {"auto": 1, "low": 2, "med": 3, "high": 4}
        if mode not in modes or volume not in volumes or power not in ("on", "off") or not math.isfinite(temp) or not 16 <= temp <= 30:
            raise ValueError("Invalid infrared aircon parameters")
        if self.mock_mode:
            return True
        self._request("POST", device_id, "commands", json={"command": "setAll", "commandType": "command",
            "parameter": f"{temp:g},{modes[mode]},{volumes[volume]},{power}"})
        return True
