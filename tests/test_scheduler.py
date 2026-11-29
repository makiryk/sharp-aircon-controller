import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from src.config import settings
from src.core import ai_engine, scheduler
from tests.test_controller import controller


@pytest.mark.parametrize("start,end,hour,expected", [
    (23, 6, 22, False), (23, 6, 23, True), (23, 6, 0, True),
    (23, 6, 5, True), (23, 6, 6, False), (23, 6, 12, False),
    (10, 15, 9, False), (10, 15, 10, True), (10, 15, 14, True),
    (10, 15, 15, False), (6, 6, 6, False),
])
def test_sleep_time_and_context(monkeypatch, start, end, hour, expected):
    monkeypatch.setattr(settings, "sleep_start_hour", start)
    monkeypatch.setattr(settings, "sleep_end_hour", end)
    now = datetime(2026, 11, 5, hour, tzinfo=ai_engine.JST)
    monkeypatch.setattr(ai_engine, "current_time_jst", lambda: now)
    assert ai_engine.is_sleep_time() is expected
    assert ai_engine.is_sleep_time(now.replace(tzinfo=None)) is expected
    assert ai_engine.is_sleep_time(now.astimezone(timezone.utc)) is expected
    assert (ai_engine.time_context()["time_phase"] == "sleep") is expected


@pytest.mark.parametrize("hour,elapsed,expected", [
    (12, 1799, True), (12, 1800, False), (12, 2400, False),
    (23, 2400, True), (0, 3599, True), (0, 3600, False),
])
def test_change_interval(monkeypatch, hour, elapsed, expected):
    now = datetime(2026, 11, 5, hour, tzinfo=ai_engine.JST)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(scheduler, "datetime", Clock)
    monkeypatch.setattr(settings, "sleep_min_change_interval_seconds", 3600)
    ctl = controller()
    ctl.safety_guard.min_change_interval_seconds = 1800
    for key in ("aircon", "purifier:example"):
        assert not ctl._recently_changed(key)
        ctl.last_change_times[key] = now - timedelta(seconds=elapsed)
        assert ctl._recently_changed(key) is expected
    monkeypatch.setattr(settings, "sleep_min_change_interval_seconds", 1200)
    assert ctl._recently_changed("aircon") is (expected if hour == 12 else False)


@pytest.mark.parametrize("explicit", [None, 7])
async def test_loop_selects_interval_each_cycle(monkeypatch, explicit):
    ctl = controller()
    ctl.run_all = AsyncMock()
    stop = asyncio.Event()
    now = datetime(2026, 11, 5, 22, tzinfo=ai_engine.JST)
    monkeypatch.setattr(ai_engine, "current_time_jst", lambda: now)
    monkeypatch.setattr(settings, "auto_tune_interval_minutes", 20)
    monkeypatch.setattr(settings, "sleep_auto_tune_interval_minutes", 60)
    waits = []

    async def wait_for(awaitable, timeout):
        nonlocal now
        awaitable.close()
        waits.append(timeout)
        if len(waits) == 1:
            now = now.replace(hour=23)
        elif len(waits) == 2:
            monkeypatch.setattr(settings, "sleep_auto_tune_interval_minutes", 45)
        else:
            stop.set()

    monkeypatch.setattr(scheduler.asyncio, "wait_for", wait_for)
    await ctl.start_loop(explicit, stop)
    assert waits == [1200 if explicit is None else 420, 3600, 2700]
    assert ctl.run_all.await_count == 3


async def test_loop_pause_and_resume(monkeypatch, caplog):
    ctl = controller()
    assert ctl.auto_control_enabled is True
    assert ctl.set_auto_control(False) is False
    ctl.run_all = AsyncMock()
    stop = asyncio.Event()
    waits = []

    async def wait_for(awaitable, timeout):
        awaitable.close()
        waits.append(timeout)
        if len(waits) == 1:
            ctl.run_all.assert_not_awaited()
            assert ctl.set_auto_control(True) is True
        elif len(waits) == 2:
            ctl.run_all.assert_awaited_once_with(automatic=True)
            ctl.set_auto_control(False)
        else:
            stop.set()

    monkeypatch.setattr(scheduler.asyncio, "wait_for", wait_for)
    with caplog.at_level("INFO", logger=scheduler.__name__):
        await ctl.start_loop(1, stop)
    assert len(waits) == 3
    ctl.run_all.assert_awaited_once_with(automatic=True)
    assert sum("リアルタイムAI制御は停止中です" in r.message for r in caplog.records) == 2


@pytest.mark.parametrize("room,index", [("リビング", 0), ("居間", 0), ("ＬＩＶＩＮＧ", 0),
    ("寝室", 1), ("bedroom", 1), ("ac_b", 1), ("寝室の窓側", 1)])
async def test_room_feedback_only_controls_selected_unit(room, index):
    from tests.test_multi_aircon import two_unit_controller
    from tests.test_safety_guard import decision
    from src.domain.aircon import UserFeedback
    ctl = two_unit_controller()
    snapshots = ctl.aggregator.collect_snapshots.return_value
    snapshots[0].zone = "living"
    snapshots[1].zone = "bedroom"
    snapshots[1].aircon.name = "寝室の窓側エアコン"
    ctl.ai_engine.evaluate_climate = AsyncMock(side_effect=lambda *a, **kw: decision(air_volume="low"))
    feedback = UserFeedback(feeling="cold", room=room)
    results = await ctl.run_all(force=True, user_feedback=feedback)
    assert [s.aircon.device_id for s, _ in results] == [snapshots[index].aircon.device_id]
    ctl.ai_engine.evaluate_climate.assert_awaited_once_with(snapshots[index], user_preference=feedback)
    assert ctl.echonet_client.set_aircon_state.call_args.args[0] == snapshots[index].aircon.ip_address
    assert ctl.echonet_client.set_aircon_state.call_count == 1


async def test_unknown_room_never_evaluates_or_writes():
    from tests.test_multi_aircon import two_unit_controller
    ctl = two_unit_controller()
    with pytest.raises(ValueError, match="見つかりません"):
        await ctl.run_all(force=True, user_feedback={"room": "存在しない部屋"})
    ctl.ai_engine.evaluate_climate.assert_not_awaited()
    ctl.echonet_client.set_aircon_state.assert_not_called()


async def test_scoped_feedback_drops_purifier_outside_target_zone():
    from tests.test_multi_aircon import two_unit_controller
    from tests.test_safety_guard import decision
    from src.domain.climate import AirPurifierState
    ctl = two_unit_controller()
    snapshot = ctl.aggregator.collect_snapshots.return_value[0]
    snapshot.air_purifier = AirPurifierState(is_on=True, air_volume="auto", temperature=25, humidity=50)
    ctl.ai_engine.evaluate_climate = AsyncMock(return_value=decision(purifier_humidification="on"))
    result = await ctl.run_all(force=True, user_feedback={"room": "ac_a"})
    assert not result[0][1].should_change
    ctl.echonet_client.set_air_purifier_state.assert_not_called()


async def test_exact_device_in_shared_room_only_controls_that_device():
    from tests.test_multi_aircon import two_unit_controller
    from tests.test_safety_guard import decision
    ctl = two_unit_controller()
    snapshots = ctl.aggregator.collect_snapshots.return_value
    for snapshot in snapshots:
        snapshot.zone = "living"
    snapshots[0].aircon.device_id = "living"
    snapshots[1].aircon.device_id = "living_window"
    ctl.ai_engine.evaluate_climate = AsyncMock(return_value=decision(air_volume="low"))
    result = await ctl.run_all(force=True, user_feedback={"room": "living", "feeling": "cold"})
    assert len(result) == 1
    assert result[0][0] is snapshots[0]
    ctl.echonet_client.set_aircon_state.assert_called_once()


def test_mode_change_buffer(monkeypatch):
    now = datetime(2026, 11, 5, 12, tzinfo=ai_engine.JST)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(scheduler, "datetime", Clock)
    ctl = controller()
    assert ctl.safety_guard.min_mode_change_interval_seconds == 3600
    assert not ctl._mode_recently_changed("aircon")
    ctl.last_mode_change_times["aircon"] = now - timedelta(seconds=3599)
    assert ctl._mode_recently_changed("aircon")
    ctl.last_mode_change_times["aircon"] = now - timedelta(seconds=3600)
    assert not ctl._mode_recently_changed("aircon")
