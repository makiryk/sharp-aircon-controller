from datetime import datetime, timezone
from unittest.mock import AsyncMock
import httpx
import pytest
from src.core.ai_engine import GeminiDecisionEngine
from src.domain.climate import (AirconState, AirPurifierState, ClimateSpatialSnapshot,
                                SensorMetric, calculate_discomfort_index)


@pytest.fixture(autouse=True)
def daytime_clock(monkeypatch):
    from src.core import ai_engine
    monkeypatch.setattr(ai_engine, "current_time_jst",
        lambda: datetime(2026, 11, 5, 12, tzinfo=ai_engine.JST))


@pytest.mark.parametrize("hour,phase", [(0, "sleep"), (5, "sleep"), (6, "morning"),
    (8, "morning"), (9, "daytime"), (17, "daytime"), (18, "evening"),
    (22, "evening"), (23, "sleep")])
def test_time_phases(monkeypatch, hour, phase):
    from src.core import ai_engine
    monkeypatch.setattr(ai_engine, "current_time_jst",
        lambda: datetime(2026, 11, 5, hour, tzinfo=ai_engine.JST))
    context = ai_engine.time_context()
    assert context["time_phase"] == phase
    assert context["current_time_jst"] == f"2026-11-05 {hour:02}:00:00 JST"
    assert context["time_guideline"]


@pytest.mark.parametrize("direction", ["auto", None])
async def test_sleep_quiet_cooling_and_stability(monkeypatch, direction):
    from src.core import ai_engine
    monkeypatch.setattr(ai_engine, "current_time_jst",
        lambda: datetime(2026, 11, 5, 0, tzinfo=ai_engine.JST))
    s = snapshot(29, 60)
    s.aircon.air_direction = direction
    engine = GeminiDecisionEngine(mock_mode=True)
    result = await engine.evaluate_climate(s)
    assert result.commands.air_volume == "silent"
    assert result.commands.air_direction == ("horizontal" if direction else None)
    assert result.commands.target_temperature == 25
    s = snapshot()
    s.aircon.air_volume, s.aircon.air_direction = "silent", "horizontal"
    assert not (await engine.evaluate_climate(s)).should_change


def snapshot(temp=25, humidity=40, si=0):
    sensor = SensorMetric("human", "sofa", temp, humidity,
        calculate_discomfort_index(temp, humidity), 1, 1, .8, "seating", True, False)
    return ClimateSpatialSnapshot(datetime.now(timezone.utc), [sensor],
        AirconState(True, "cool", 26, "auto", "auto", 30, ip_address="127.0.0.1"),
        AirPurifierState(True, "auto", ip_address="127.0.0.2"),
        vertical_temp_diff=si, human_zone_temp=temp, human_zone_humidity=humidity,
        human_zone_di=sensor.heat_index)


@pytest.mark.parametrize("feeling,field,value", [
    ("cold", "target_temperature", 27), ("hot", "target_temperature", 25),
    ("hot", "air_volume", "med"), ("humid", "mode", "dry"),
    ("breeze_annoying", "air_direction", "horizontal"),
    ("too_loud", "air_volume", "silent"),
])
async def test_user_feedback(feeling, field, value):
    from src.domain.aircon import UserFeedback
    result = await GeminiDecisionEngine(mock_mode=True).evaluate_climate(
        snapshot(), UserFeedback(feeling=feeling))
    assert result.should_change
    assert getattr(result.commands, field) == value
    assert "ユーザーフィードバック" in result.reasoning
    assert "ユーザーフィードバック" in result.user_message_ja


@pytest.mark.parametrize("mode,current,feeling,expected", [
    ("cool", 30, "cold", None), ("cool", 18, "hot", None),
    ("heat", 25, "cold", 26), ("auto", None, "cold", None),
])
async def test_feedback_bounds_and_unknown_setting(mode, current, feeling, expected):
    s = snapshot()
    s.aircon.operation_mode, s.aircon.target_temperature = mode, current
    result = await GeminiDecisionEngine(mock_mode=True).evaluate_climate(s, {"feeling": feeling})
    assert result.commands.target_temperature == expected
    if mode == "heat":
        assert result.commands.air_direction == "lower"


async def test_feedback_after_gemini_failure_and_comment():
    engine = GeminiDecisionEngine(api_key="test")
    engine._request = AsyncMock(side_effect=ValueError("invalid response"))
    result = await engine.evaluate_climate(snapshot(), {"comment": "寒い"})
    assert result.commands.target_temperature == 27


async def test_feedback_does_not_start_stopped_unit():
    s = snapshot()
    s.aircon.is_on = False
    result = await GeminiDecisionEngine(mock_mode=True).evaluate_climate(s, {"feeling": "hot"})
    assert not result.should_change


async def test_feedback_model_sent_to_gemini(monkeypatch):
    import json
    from src.domain.aircon import UserFeedback
    def respond(request):
        payload = json.loads(request.content)
        content = json.loads(payload["contents"][0]["parts"][0]["text"])
        assert content["user_preference"] == {"feeling": "cold", "comment": "寒い", "room": "寝室"}
        assert "最優先" in payload["systemInstruction"]["parts"][0]["text"]
        decision = {"should_change": False, "commands": {}, "reasoning": "ok", "user_message_ja": "ok"}
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(decision)}]}}]})
    factory = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: factory(**kw, transport=httpx.MockTransport(respond)))
    result = await GeminiDecisionEngine(api_key="test").evaluate_climate(
        snapshot(), UserFeedback(feeling="cold", comment="寒い", room="寝室"))
    assert result.reasoning == "ok"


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
        context = json.loads(body["contents"][0]["parts"][0]["text"])
        assert context["current_time_jst"] == "2026-11-05 12:00:00 JST"
        assert context["time_phase"] == "daytime"
        assert context["time_guideline"]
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


@pytest.mark.parametrize("feeling,current,expected", [
    ("cold", 29, 30), ("cold", 30, None), ("cold", 31, 30),
    ("hot", 19, 18), ("hot", 18, None), ("hot", 17, 18),
])
async def test_feedback_temperature_guard_formula(feeling, current, expected):
    s = snapshot()
    s.aircon.target_temperature = current
    result = await GeminiDecisionEngine(mock_mode=True).evaluate_climate(s, {"feeling": feeling})
    assert result.commands.target_temperature == expected


async def test_feedback_message_preserves_control_reasons():
    engine = GeminiDecisionEngine(mock_mode=True)
    baseline = await engine.evaluate_climate(snapshot(25, 70, 3))
    result = await engine.evaluate_climate(snapshot(25, 70, 3), {"feeling": "too_loud", "comment": "quiet"})
    for reason in baseline.reasoning.split("\u3002"):
        assert reason in result.user_message_ja
    assert result.user_message_ja == result.reasoning


@pytest.mark.parametrize("mode", ["cool", "heat", "dry", "auto"])
@pytest.mark.parametrize("direction", ["auto", None])
async def test_baby_floor_protection_overrides_hot_feedback(mode, direction):
    from src.domain.layout import HouseholdProfile
    s = snapshot(29, 60, 4)
    s.household = HouseholdProfile(has_baby=True)
    s.aircon.operation_mode, s.aircon.air_direction = mode, direction
    s.sensors.append(SensorMetric("floor", "floor", 22, 50, 68, 0, 0, .2, "floor", False, False))
    result = await GeminiDecisionEngine(mock_mode=True).evaluate_climate(s, {"feeling": "hot"})
    assert result.commands.target_temperature == 27
    assert result.commands.mode is None
    assert result.commands.air_direction == ("horizontal" if direction else None)
    assert result.commands.air_volume in ("low", "silent")
    assert "????????" in result.reasoning
    assert "23???" in result.user_message_ja


async def test_baby_unknown_setting_and_purifier_floor_temperature():
    from src.domain.layout import HouseholdProfile
    s = snapshot(29, 60)
    s.household = HouseholdProfile(has_baby=True)
    s.aircon.target_temperature = None
    s.air_purifier.temperature = 22
    result = await GeminiDecisionEngine(mock_mode=True).evaluate_climate(s)
    assert result.commands.mode == "fan"
    assert result.commands.target_temperature is None


@pytest.mark.parametrize("on,volume,expected", [(False, "low", "low"), (True, "auto", "low"),
    (True, "silent", "low"), (True, "high", None)])
async def test_pets_purifier_circulation(on, volume, expected):
    from src.domain.layout import HouseholdProfile
    s = snapshot()
    s.household = HouseholdProfile(has_pets=True)
    s.aircon.is_on = False
    s.air_purifier.is_on, s.air_purifier.air_volume = on, volume
    result = await GeminiDecisionEngine(mock_mode=True).evaluate_climate(s)
    assert result.commands.air_purifier_airflow == expected
    assert "???????" in result.reasoning


async def test_household_stability_and_elderly():
    from src.domain.layout import HouseholdProfile
    s = snapshot()
    s.household = HouseholdProfile(has_baby=True, has_elderly=True)
    s.aircon.air_volume, s.aircon.air_direction = "low", "horizontal"
    result = await GeminiDecisionEngine(mock_mode=True).evaluate_climate(s)
    assert not result.should_change
    assert "???????" in result.user_message_ja


async def test_household_sent_as_structured_gemini_context(monkeypatch):
    import json
    from src.domain.layout import HouseholdProfile
    s = snapshot()
    s.household = HouseholdProfile(has_baby=True, has_pets=True, has_elderly=True, notes="????")
    def respond(request):
        payload = json.loads(request.content)
        context = json.loads(payload["contents"][0]["parts"][0]["text"])
        assert context["snapshot"]["household"] == s.household.model_dump()
        prompt = payload["systemInstruction"]["parts"][0]["text"]
        for flag in ("has_baby", "has_pets", "has_elderly"):
            assert flag in prompt
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(
            {"should_change": False, "commands": {}, "reasoning": "?????", "user_message_ja": "??"})}]}}]})
    factory = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: factory(**kw, transport=httpx.MockTransport(respond)))
    result = await GeminiDecisionEngine(api_key="test").evaluate_climate(s)
    assert result.reasoning == "?????"
