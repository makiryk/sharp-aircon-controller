from unittest.mock import patch

import httpx
import pytest

from src.adapters.weather import client as weather
from src.domain.layout import FloorMapLayout

OPEN_METEO = {
    "current": {"temperature_2m": 21.5, "relative_humidity_2m": 55, "weather_code": 1,
                "apparent_temperature": 20.8, "precipitation": 0.0, "wind_speed_10m": 6.2},
    "daily": {"temperature_2m_max": [24.0], "temperature_2m_min": [15.5],
              "precipitation_probability_max": [10], "weather_code": [1]},
}
HEARTRAILS = {"response": {"location": [{"city": "千代田区", "prefecture": "東京都", "town": "千代田",
                                         "x": "139.7528", "y": "35.6852", "postal": "1000001"}]}}


def handler_client(handler):
    real = httpx.Client
    return patch.object(weather.httpx, "Client",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))


@pytest.fixture(autouse=True)
def clean_cache():
    weather.clear_cache()
    yield
    weather.clear_cache()


@pytest.mark.parametrize("value,expected", [("100-0001", "1000001"), ("1000001", "1000001"),
                                            ("１００−0001".replace("−", "-"), "1000001"),
                                            ("100-001", None), ("abcdefg", None), ("", None), (None, None)])
def test_normalize_postal(value, expected):
    assert weather.normalize_postal(value) == expected


def test_lookup_postal_code_heartrails():
    seen = []

    def handler(request):
        seen.append(request.url)
        return httpx.Response(200, json=HEARTRAILS)

    with handler_client(handler):
        result = weather.lookup_postal_code("100-0001")
    assert result == {"postal": "1000001", "prefecture": "東京都", "city": "千代田区", "town": "千代田",
                      "lat": 35.6852, "lon": 139.7528}
    assert seen[0].params["postal"] == "1000001"


def test_lookup_postal_code_falls_back_to_zipcloud():
    def handler(request):
        if request.url.host == "geoapi.heartrails.com" and request.url.params["method"] == "searchByPostal":
            return httpx.Response(500)
        if request.url.host == "zipcloud.ibsnet.co.jp":
            return httpx.Response(200, json={"results": [
                {"address1": "東京都", "address2": "千代田区", "address3": "千代田"}]})
        return httpx.Response(200, json=HEARTRAILS)

    with handler_client(handler):
        result = weather.lookup_postal_code("1000001")
    assert result["city"] == "千代田区" and result["lat"] == 35.6852 and result["lon"] == 139.7528


def test_lookup_postal_code_invalid_or_missing():
    with handler_client(lambda r: httpx.Response(200, json={"response": {"location": []}, "results": None})):
        assert weather.lookup_postal_code("0000000") is None
    assert weather.lookup_postal_code("12") is None  # 通信せずに None


def test_fetch_weather_parses_and_caches():
    calls = []

    def handler(request):
        calls.append(request.url)
        return httpx.Response(200, json=OPEN_METEO)

    with handler_client(handler):
        first = weather.fetch_weather(35.6852, 139.7528)
        second = weather.fetch_weather(35.6852, 139.7528)
    assert first is second and len(calls) == 1
    assert (first.temperature, first.humidity, first.weather_name) == (21.5, 55, "晴れ")
    assert (first.temp_max, first.temp_min, first.pop, first.apparent_temperature) == (24.0, 15.5, 10, 20.8)
    assert calls[0].params["timezone"] == "Asia/Tokyo"


def test_fetch_weather_ttl_expiry_refetches():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(200, json=OPEN_METEO)

    with handler_client(handler), patch.object(weather.time, "monotonic") as clock:
        clock.return_value = 1000.0
        weather.fetch_weather(35.0, 139.0)
        clock.return_value = 1000.0 + weather.WEATHER_TTL_SECONDS - 1
        weather.fetch_weather(35.0, 139.0)
        clock.return_value = 1000.0 + weather.WEATHER_TTL_SECONDS + 1
        weather.fetch_weather(35.0, 139.0)
    assert len(calls) == 2


def test_fetch_weather_failure_returns_none_and_backs_off():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(503)

    with handler_client(handler):
        assert weather.fetch_weather(35.0, 139.0) is None
        assert weather.fetch_weather(35.0, 139.0) is None
    assert len(calls) == 1


def test_fetch_weather_keeps_last_value_on_transient_failure():
    responses = [httpx.Response(200, json=OPEN_METEO), httpx.Response(503)]

    with handler_client(lambda r: responses.pop(0)), patch.object(weather.time, "monotonic") as clock:
        clock.return_value = 0.0
        assert weather.fetch_weather(35.0, 139.0).temperature == 21.5
        clock.return_value = weather.WEATHER_TTL_SECONDS + 1
        assert weather.fetch_weather(35.0, 139.0).temperature == 21.5


def test_fetch_weather_rejects_bad_input_and_data():
    assert weather.fetch_weather(None, 139.0) is None
    assert weather.fetch_weather(float("nan"), 139.0) is None
    assert weather.fetch_weather(100.0, 139.0) is None
    bad = {"current": {"temperature_2m": 20, "relative_humidity_2m": 150}}
    with handler_client(lambda r: httpx.Response(200, json=bad)):
        assert weather.fetch_weather(35.0, 139.0) is None


def test_layout_location_is_backward_compatible():
    layout = FloorMapLayout.model_validate({"rooms": [], "devices": []})
    assert layout.location.latitude is None and layout.location.postal_code == ""
    layout = FloorMapLayout.model_validate({"location": {"postal_code": "1000001", "city": "千代田区",
                                                         "prefecture": "東京都", "latitude": 35.6, "longitude": 139.7}})
    assert layout.location.city == "千代田区"


# ---- aggregator / AI / web 連携 ----
from pathlib import Path  # noqa: E402
from unittest.mock import Mock  # noqa: E402

from src.adapters.echonet.client import EchonetClient  # noqa: E402
from src.adapters.switchbot.client import SwitchBotClient  # noqa: E402
from src.core import aggregator as aggregator_module  # noqa: E402
from src.core.ai_engine import GeminiDecisionEngine  # noqa: E402
from src.domain.climate import OutdoorWeather  # noqa: E402


def make_aggregator(with_location):
    layout = FloorMapLayout.model_validate_json(
        (Path(__file__).parents[1] / "data/layout.example.json").read_text(encoding="utf-8"))
    if with_location:
        layout.location = layout.location.model_copy(update={
            "postal_code": "1000001", "city": "千代田区", "prefecture": "東京都",
            "latitude": 35.6852, "longitude": 139.7528})
    return aggregator_module.ClimateAggregator(layout, EchonetClient(mock_mode=True), SwitchBotClient(mock_mode=True))


async def test_aggregator_attaches_outdoor_weather(monkeypatch):
    sample = OutdoorWeather(temperature=21.5, humidity=55, weather_name="晴れ", weather_code=1, pop=10)
    fetch = Mock(return_value=sample)
    monkeypatch.setattr(aggregator_module, "fetch_weather", fetch)
    snapshot = await make_aggregator(True).collect_snapshot()
    fetch.assert_called_with(35.6852, 139.7528)
    assert snapshot.outdoor_weather.location_name == "東京都千代田区"
    assert snapshot.outdoor_weather.temperature == 21.5 and snapshot.outdoor_humidity == 55


async def test_aggregator_without_location_skips_weather(monkeypatch):
    fetch = Mock()
    monkeypatch.setattr(aggregator_module, "fetch_weather", fetch)
    snapshot = await make_aggregator(False).collect_snapshot()
    fetch.assert_not_called()
    assert snapshot.outdoor_weather is None


async def test_aggregator_survives_weather_failure(monkeypatch):
    monkeypatch.setattr(aggregator_module, "fetch_weather", Mock(side_effect=RuntimeError("boom")))
    snapshot = await make_aggregator(True).collect_snapshot()
    assert snapshot.outdoor_weather is None


async def test_fallback_reasoning_mentions_outdoor_weather(monkeypatch):
    sample = OutdoorWeather(temperature=33.0, humidity=70, weather_name="雨", pop=80)
    monkeypatch.setattr(aggregator_module, "fetch_weather", Mock(return_value=sample))
    snapshot = await make_aggregator(True).collect_snapshot()
    decision = await GeminiDecisionEngine(api_key="", mock_mode=True).evaluate_climate(snapshot)
    assert "外気33.0℃" in decision.reasoning and "降水確率80%" in decision.reasoning


def test_prompt_mentions_outdoor_weather():
    from src.core.ai_engine import SYSTEM_PROMPT
    assert "outdoor_weather" in SYSTEM_PROMPT and "先回り" in SYSTEM_PROMPT


def test_web_location_and_weather_api(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from src.config import settings
    from src.core.interface_service import build_interface_controller
    from src.web import app as app_module
    monkeypatch.setattr(settings, "layout_file_path", tmp_path / "layout.json")
    found = {"postal": "1000001", "prefecture": "東京都", "city": "千代田区", "town": "千代田",
             "lat": 35.6852, "lon": 139.7528}
    monkeypatch.setattr(app_module, "lookup_postal_code", lambda postal: found if postal.endswith("0001") else None)
    monkeypatch.setattr(app_module, "fetch_weather",
                        lambda lat, lon: OutdoorWeather(temperature=21.5, humidity=55, weather_name="晴れ"))
    controller = build_interface_controller(mock_mode=True)
    with TestClient(app_module.create_app(controller)) as client:
        assert client.get("/api/location/lookup", params={"postal": "100-0001"}).json() == found
        assert client.get("/api/location/lookup", params={"postal": "999-9999"}).status_code == 404
        assert client.get("/api/location/lookup", params={"postal": "12"}).status_code == 422
        assert client.get("/api/weather").json()["configured"] is False
        layout = client.get("/api/layout").json()
        layout["location"] = {"postal_code": "1000001", "city": "千代田区", "prefecture": "東京都",
                              "latitude": 35.6852, "longitude": 139.7528}
        assert client.post("/api/layout", json=layout).status_code == 200
        assert client.get("/api/layout").json()["location"]["city"] == "千代田区"
        body = client.get("/api/weather").json()
        assert body["configured"] and body["weather"]["temperature"] == 21.5
        assert body["weather"]["location_name"] == "東京都千代田区"
        layout["location"]["latitude"] = 95.0
        assert client.post("/api/layout", json=layout).status_code == 422
