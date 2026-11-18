"""Transient failures seen in the 2026-11-07..19 logs: Open-Meteo TLS timeouts and Gemini 503."""
from datetime import date, datetime
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from src.adapters.weather import client as weather
from src.core import ai_engine
from src.core.ai_engine import GeminiDecisionEngine
from src.core.season import is_cold_season
from tests.test_ai_engine import snapshot
from tests.test_safety_guard import decision
from tests.test_weather import OPEN_METEO, handler_client


def test_weather_retries_a_tls_timeout_once():
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectTimeout("_ssl.c:989: The handshake operation timed out")
        return httpx.Response(200, json=OPEN_METEO)

    with handler_client(handler):
        assert weather.fetch_weather(35.0, 139.0).temperature == 21.5
    assert len(calls) == 2


def test_weather_gives_up_after_two_transport_errors_and_does_not_retry_http_errors():
    calls = []

    def timeout(request):
        calls.append(1)
        raise httpx.ConnectTimeout("timed out")

    with handler_client(timeout):
        assert weather.fetch_weather(35.0, 139.0) is None
    assert len(calls) == 2
    weather.clear_cache()
    calls.clear()

    def unavailable(request):
        calls.append(1)
        return httpx.Response(503)

    with handler_client(unavailable):
        assert weather.fetch_weather(35.0, 139.0) is None
    assert len(calls) == 1


def test_weather_keeps_last_value_across_one_missed_cycle():
    """A 30-minute cycle used to find the previous value just past a 30-minute stale limit."""
    responses = [httpx.Response(200, json=OPEN_METEO), httpx.Response(503)]
    with handler_client(lambda r: responses.pop(0)), patch.object(weather.time, "monotonic") as clock:
        clock.return_value = 0.0
        weather.fetch_weather(35.0, 139.0)
        clock.return_value = 30 * 60 + 5  # next auto-tune cycle, a few seconds late
        assert weather.fetch_weather(35.0, 139.0) is not None


def test_success_remembers_todays_high():
    with handler_client(lambda r: httpx.Response(200, json=OPEN_METEO)):
        weather.fetch_weather(35.0, 139.0)
    assert weather.today_high() == 24.0
    assert weather.today_high(date(2000, 1, 1)) is None


@pytest.mark.parametrize("remembered,outdoor,expected", [
    (18.0, 19.0, True),    # API down at noon: today's high 18℃ keeps "cold" though the unit reads 19℃
    (24.0, 10.0, False),
    (None, 19.0, False),   # nothing remembered today: the unit's outdoor sensor as before
])
def test_season_uses_todays_remembered_high(monkeypatch, remembered, outdoor, expected):
    now = datetime(2026, 11, 19, 12, tzinfo=ai_engine.JST)
    monkeypatch.setattr(ai_engine, "current_time_jst", lambda: now)
    if remembered is not None:
        weather.remember_today_high(remembered, now.date())
    s = snapshot()
    s.outdoor_weather, s.outdoor_temperature = None, outdoor
    assert is_cold_season(s) is expected


def test_season_ignores_yesterdays_high(monkeypatch):
    monkeypatch.setattr(ai_engine, "current_time_jst", lambda: datetime(2026, 11, 19, 7, tzinfo=ai_engine.JST))
    weather.remember_today_high(10.0, date(2026, 11, 18))
    s = snapshot()
    s.outdoor_weather, s.outdoor_temperature = None, 25.0
    assert is_cold_season(s) is False


def status_error(code):
    request = httpx.Request("POST", "https://example.invalid")
    return httpx.HTTPStatusError(str(code), request=request, response=httpx.Response(code, request=request))


@pytest.fixture
def no_delay(monkeypatch):
    monkeypatch.setattr(ai_engine, "GEMINI_RETRY_DELAY_SECONDS", 0)


@pytest.mark.parametrize("error", [status_error(503), status_error(500), httpx.ReadTimeout("timed out")])
async def test_gemini_retries_transient_errors_once(no_delay, error):
    engine = GeminiDecisionEngine(api_key="test")
    engine._request = AsyncMock(side_effect=[error, decision(mode="heat")])
    result = await engine.evaluate_climate(snapshot())
    assert result.commands.mode == "heat" and engine._request.await_count == 2


@pytest.mark.parametrize("error", [status_error(429), status_error(400), ValueError("bad json")])
async def test_gemini_does_not_retry_quota_or_bad_answers(no_delay, error):
    engine = GeminiDecisionEngine(api_key="test")
    engine._request = AsyncMock(side_effect=error)
    result = await engine.evaluate_climate(snapshot())
    assert result.source == "rule" and engine._request.await_count == 1


async def test_gemini_falls_back_after_second_failure(no_delay):
    engine = GeminiDecisionEngine(api_key="test")
    engine._request = AsyncMock(side_effect=[status_error(503), status_error(503)])
    result = await engine.evaluate_climate(snapshot())
    assert result.source == "rule" and engine._request.await_count == 2
