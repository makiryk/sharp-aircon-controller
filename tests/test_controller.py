import asyncio
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock
import pytest
from src.core.write_result import WriteResult
from src.adapters.echonet.client import EchonetClient
from src.adapters.switchbot.client import SwitchBotClient
from src.core.aggregator import ClimateAggregator
from src.core.ai_engine import GeminiDecisionEngine
from src.core.scheduler import AutoAirconController
from src.core.safety_guard import SafetyGuard
from src.domain.layout import FloorMapLayout
from tests.test_ai_engine import snapshot
from tests.test_safety_guard import decision


@pytest.fixture(autouse=True)
def daytime_clock(monkeypatch):
    from src.core import ai_engine
    monkeypatch.setattr(ai_engine, "current_time_jst",
        lambda: datetime(2026, 11, 5, 12, tzinfo=ai_engine.JST))
    monkeypatch.setattr("src.core.scheduler.is_sleep_time", lambda dt=None: False)


def controller():
    client = Mock(spec=EchonetClient)
    mock = EchonetClient(mock_mode=True)
    client.set_aircon_state = Mock(wraps=mock.set_aircon_state)
    client.set_air_purifier_state = Mock(wraps=mock.set_air_purifier_state)
    return AutoAirconController(AsyncMock(collect_snapshots=AsyncMock(return_value=[snapshot(23)])),
        GeminiDecisionEngine(mock_mode=True), SafetyGuard(), client)


async def test_dry_run_integration():
    layout = FloorMapLayout.model_validate_json((Path(__file__).parents[1] / "data/layout.example.json").read_text(encoding="utf-8"))
    client = EchonetClient(mock_mode=True)
    client.set_aircon_state = Mock()
    ctl = AutoAirconController(ClimateAggregator(layout, client, SwitchBotClient(mock_mode=True)),
        GeminiDecisionEngine(mock_mode=True), SafetyGuard(), client)
    snap, result = await ctl.run_once(dry_run=True)
    assert len(snap.sensors) == 3
    assert result.reasoning
    client.set_aircon_state.assert_not_called()
    assert ctl.last_change_time is None
    assert ctl.last_snapshot is snap
    assert ctl._last_control_snapshots == {}


async def test_write_interval_force():
    ctl = controller()
    await ctl.run_once()
    assert ctl.last_change_time is not None
    assert not (await ctl.run_once())[1].should_change
    await ctl.run_once(force=True)
    assert ctl.echonet_client.set_aircon_state.call_count == 2


async def test_rejection_does_not_record_change():
    ctl = controller()
    ctl.echonet_client.set_aircon_state.return_value = WriteResult(failed=["power"])
    with pytest.raises(RuntimeError):
        await ctl.run_once()
    assert ctl.last_change_time is None


async def test_purifier_only():
    ctl = controller()
    ctl.ai_engine.evaluate_climate = AsyncMock(return_value=decision(air_purifier_airflow="med"))
    await ctl.run_once()
    ctl.echonet_client.set_aircon_state.assert_not_called()
    ctl.echonet_client.set_air_purifier_state.assert_called_once_with("127.0.0.2", volume="med")


async def test_loop_stops_and_recovers():
    ctl = controller()
    stop = asyncio.Event()
    calls = 0
    async def once(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("offline")
        stop.set()
    ctl.run_all = once
    await asyncio.wait_for(ctl.start_loop(.0001, stop), timeout=1)
    assert calls == 2


async def test_upper_and_fractional_temperature():
    ctl = controller()
    ctl.ai_engine.evaluate_climate = AsyncMock(return_value=decision(target_temperature=26.5, air_direction="upper"))
    await ctl.run_once()
    kwargs = ctl.echonet_client.set_aircon_state.call_args.kwargs
    assert kwargs["direction"] == "horizontal"
    assert kwargs["temp"] is None  # Rounded toward existing 26: no temperature change.


async def test_spatial_deadband():
    ctl = controller()
    ctl.safety_guard = SafetyGuard(min_change_interval_seconds=0)
    ctl.ai_engine.evaluate_climate = AsyncMock(side_effect=lambda _: decision(target_temperature=27))
    await ctl.run_once()
    _, result = await ctl.run_once()
    assert not result.should_change
    assert "温度・DI変化がデッドバンド内" in result.reasoning
    assert ctl.echonet_client.set_aircon_state.call_count == 1


async def test_partial_failure_keeps_interval():
    ctl = controller()
    ctl.ai_engine.evaluate_climate = AsyncMock(return_value=decision(target_temperature=27, air_purifier_airflow="med"))
    ctl.echonet_client.set_air_purifier_state.return_value = WriteResult(failed=["volume"])
    with pytest.raises(RuntimeError):
        await ctl.run_once()
    assert ctl.last_change_time is not None


def test_purifier_protocol():
    from src.adapters.echonet.client import AIR_PURIFIER
    client = EchonetClient()
    client._request = Mock(return_value={0xA0: b""})
    assert client.set_air_purifier_state("127.0.0.2", volume="med").applied
    client._request.assert_called_once_with("127.0.0.2", AIR_PURIFIER, 0x61, {0xA0: b"\x33"})


@pytest.mark.parametrize("target,expected", [(20, 25), (25, 25), (27, 27), (30, 27)])
async def test_echonet_integer_step(target, expected, monkeypatch):
    monkeypatch.setattr("src.core.scheduler.is_cold_season", lambda snapshot: False)
    ctl = controller()
    ctl.ai_engine.evaluate_climate = AsyncMock(return_value=decision(target_temperature=target))
    await ctl.run_once(force=True)
    assert ctl.echonet_client.set_aircon_state.call_args.kwargs["temp"] == expected
