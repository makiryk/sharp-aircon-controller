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


@pytest.mark.parametrize("elapsed,kept", [(60 * 60 + 5, True), (75 * 60, False)])
def test_weather_stale_limit_covers_a_sleep_cycle(elapsed, kept):
    responses = [httpx.Response(200, json=OPEN_METEO), httpx.Response(503)]
    with handler_client(lambda r: responses.pop(0)), patch.object(weather.time, "monotonic") as clock:
        clock.return_value = 0.0
        weather.fetch_weather(35.0, 139.0)
        clock.return_value = elapsed
        assert (weather.fetch_weather(35.0, 139.0) is not None) is kept


def test_weather_after_midnight_drops_yesterdays_daily_values(monkeypatch):
    """A value fetched at 23:50 may be reused at 00:20, but its forecast high belongs to yesterday."""
    day = {"now": datetime(2026, 11, 18, 23, 50, tzinfo=ai_engine.JST)}
    monkeypatch.setattr(ai_engine, "current_time_jst", lambda: day["now"])
    responses = [httpx.Response(200, json=OPEN_METEO), httpx.Response(503)]
    with handler_client(lambda r: responses.pop(0)), patch.object(weather.time, "monotonic") as clock:
        clock.return_value = 0.0
        weather.fetch_weather(35.0, 139.0)
        day["now"], clock.return_value = datetime(2026, 11, 19, 0, 20, tzinfo=ai_engine.JST), 30 * 60
        stale = weather.fetch_weather(35.0, 139.0)
    assert stale.temperature == 21.5 and stale.temp_max is None
    assert weather.today_high() is None  # 11/18's high is not used on 11/19


def test_weather_uses_the_forecast_date_for_the_high(monkeypatch):
    monkeypatch.setattr(ai_engine, "current_time_jst", lambda: datetime(2026, 11, 19, 0, 0, 5, tzinfo=ai_engine.JST))
    data = {**OPEN_METEO, "daily": {**OPEN_METEO["daily"], "time": ["2026-11-18"]}}  # request reached it before midnight
    with handler_client(lambda r: httpx.Response(200, json=data)):
        assert weather.fetch_weather(35.0, 139.0).temp_max is None
    assert weather.today_high() is None


def test_weather_backoff_across_midnight_drops_yesterdays_daily_values(monkeypatch):
    """23:40 success, 23:59:30 failure (60 s back-off), 00:00:10 call inside the back-off."""
    day = {"now": datetime(2026, 11, 18, 23, 40, tzinfo=ai_engine.JST)}
    monkeypatch.setattr(ai_engine, "current_time_jst", lambda: day["now"])
    responses = [httpx.Response(200, json=OPEN_METEO), httpx.Response(503)]
    with handler_client(lambda r: responses.pop(0)), patch.object(weather.time, "monotonic") as clock:
        clock.return_value = 0.0
        weather.fetch_weather(35.0, 139.0)
        day["now"], clock.return_value = datetime(2026, 11, 18, 23, 59, 30, tzinfo=ai_engine.JST), 19 * 60 + 30
        assert weather.fetch_weather(35.0, 139.0).temp_max == 24.0
        day["now"], clock.return_value = datetime(2026, 11, 19, 0, 0, 10, tzinfo=ai_engine.JST), 20 * 60 + 10
        assert weather.fetch_weather(35.0, 139.0).temp_max is None


def test_failure_logs_never_include_the_request_url(caplog):
    def timeout(request):
        raise httpx.ConnectTimeout(f"timed out: {request.url}")

    with handler_client(timeout):
        weather.fetch_weather(35.123, 139.456)
    assert "35.123" not in caplog.text and "ConnectTimeout" in caplog.text


def test_success_remembers_todays_high(monkeypatch):
    monkeypatch.setattr(ai_engine, "current_time_jst", lambda: datetime(2026, 11, 19, 12, tzinfo=ai_engine.JST))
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


@pytest.mark.parametrize("error", [status_error(503), status_error(500), httpx.ConnectError("refused"),
                                   httpx.ConnectTimeout("timed out")])
async def test_gemini_retries_transient_errors_once(no_delay, error):
    engine = GeminiDecisionEngine(api_key="test")
    engine._request = AsyncMock(side_effect=[error, decision(mode="heat")])
    result = await engine.evaluate_climate(snapshot())
    assert result.commands.mode == "heat" and engine._request.await_count == 2


@pytest.mark.parametrize("error", [status_error(429), status_error(400), ValueError("bad json"),
                                   httpx.ReadTimeout("timed out")])  # a 30 s wait is not repeated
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
