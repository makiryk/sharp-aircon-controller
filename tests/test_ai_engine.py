from datetime import datetime, timezone
from unittest.mock import AsyncMock
import httpx
import pytest
from src.core.ai_engine import GeminiDecisionEngine
from src.domain.climate import (AirconState, AirPurifierState, ClimateSpatialSnapshot,
                                SensorMetric, calculate_discomfort_index)


def snapshot(temp=25, humidity=40, si=0):
    sensor = SensorMetric("human", "sofa", temp, humidity,
        calculate_discomfort_index(temp, humidity), 1, 1, .8, "seating", True, False)
    return ClimateSpatialSnapshot(datetime.now(timezone.utc), [sensor],
        AirconState(True, "cool", 26, "auto", "auto", 30, ip_address="127.0.0.1"),
        AirPurifierState(True, "auto", ip_address="127.0.0.2"),
        vertical_temp_diff=si, human_zone_temp=temp, human_zone_humidity=humidity,
        human_zone_di=sensor.heat_index)


@pytest.mark.parametrize("temp,humidity,si,field,value", [
    (23, 50, 0, "target_temperature", 27),
    (25, 70, 0, "mode", "dry"),
    (25, 40, 3, "air_purifier_airflow", "med"),
    (29, 60, 0, "target_temperature", 25),
])
async def test_rules(temp, humidity, si, field, value):
    result = await GeminiDecisionEngine(mock_mode=True).evaluate_climate(snapshot(temp, humidity, si))
    assert result.should_change
    assert getattr(result.commands, field) == value


@pytest.mark.parametrize("temp,humidity,expected", [
    (29, 60, {"mode": "cool", "target_temperature": 27, "air_direction": None}),  # hot: leave auto for cool 27
    (23, 50, {"target_temperature": None, "air_volume": "low", "air_direction": None}),  # cold: no reference
])
async def test_rules_in_auto_mode_without_setting(temp, humidity, expected):
    s = snapshot(temp, humidity)
    s.aircon.operation_mode, s.aircon.target_temperature, s.aircon.air_direction = "auto", None, None
    result = await GeminiDecisionEngine(mock_mode=True).evaluate_climate(s)
    assert {k: getattr(result.commands, k) for k in expected} == expected


async def test_stable():
    result = await GeminiDecisionEngine(api_key="").evaluate_climate(snapshot())
    assert not result.should_change
    assert "現状維持" in result.reasoning


async def test_ceiling_trap():
    result = await GeminiDecisionEngine(mock_mode=True).evaluate_climate(snapshot(25, 50, 4))
    assert result.commands.target_temperature is None
    assert result.commands.air_direction == "horizontal"


@pytest.mark.parametrize("error", [httpx.ReadTimeout("offline"), ValueError("invalid JSON")])
async def test_failure_fallback(error):
    engine = GeminiDecisionEngine(api_key="test")
    engine._request = AsyncMock(side_effect=error)
    assert (await engine.evaluate_climate(snapshot(23))).commands.target_temperature == 27


async def test_json_api(monkeypatch):
    async def respond(request):
        assert request.headers["x-goog-api-key"] == "test"
        import json
        body = json.loads(request.content)
        assert body["generationConfig"]["responseMimeType"] == "application/json"
        assert "comfort" in body["contents"][0]["parts"][0]["text"]
        result = {"should_change": False, "commands": {"power": "keep", "mode": "keep",
            "target_temperature": 26, "air_volume": "keep", "air_direction": "keep"},
            "reasoning": "安定", "user_message_ja": "現状維持"}
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(result)}]}}]})
    factory = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: factory(**kw, transport=httpx.MockTransport(respond)))
    result = await GeminiDecisionEngine(api_key="test").evaluate_climate(snapshot(), {"priority": "comfort"})
    assert result.reasoning == "安定"
