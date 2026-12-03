"""Winter must never start cooling, and a unit left cooling in winter is brought back to heating."""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from src.config import settings
from src.core import ai_engine
from src.core.season import is_cold_season
from src.domain.climate import OutdoorWeather
from tests.test_ai_engine import snapshot
from tests.test_controller import controller
from tests.test_safety_guard import decision


def winter(temp=22.7, humidity=51, mode="cool", target=24, temp_max=18.0):
    s = snapshot(temp, humidity)
    s.aircon.operation_mode, s.aircon.target_temperature, s.aircon.air_volume = mode, target, "silent"
    s.outdoor_weather = OutdoorWeather(temperature=11.3, humidity=64, weather_name="快晴", temp_max=temp_max, temp_min=7.8)
    return s


def run_with(s, engine_decision=None):
    ctl = controller()
    ctl.aggregator.collect_snapshots = AsyncMock(return_value=[s])
    if engine_decision is not None:
        ctl.ai_engine.evaluate_climate = AsyncMock(return_value=engine_decision)
    return ctl


@pytest.mark.parametrize("weather,outdoor,month,expected", [
    (dict(temperature=25, temp_max=18), None, 7, True),      # forecast high decides first
    (dict(temperature=10, temp_max=24), None, 1, False),
    (dict(temperature=10), None, 7, True),                   # no high: current outdoor temperature
    (dict(temperature=19), None, 1, False),
    (None, 30, 1, False),                                    # no forecast: the unit's outdoor sensor
    (None, None, 12, True), (None, None, 11, False),         # nothing measured: calendar
])
def test_is_cold_season(monkeypatch, weather, outdoor, month, expected):
    monkeypatch.setattr(ai_engine, "current_time_jst", lambda: datetime(2026, month, 5, 12, tzinfo=ai_engine.JST))
    s = snapshot()
    s.outdoor_weather = OutdoorWeather(humidity=50, weather_name="晴れ", **weather) if weather else None
    s.outdoor_temperature = outdoor
    assert is_cold_season(s) is expected


async def test_winter_cooling_unit_switches_to_heat():
    """The 2026-11-19 case: outdoor 11℃ (high 18℃), room 22.7℃, bedroom left on cool 24℃."""
    ctl = run_with(winter())
    _, result = await ctl.run_once()
    kwargs = ctl.echonet_client.set_aircon_state.call_args.kwargs
    assert (kwargs["mode"], kwargs["temp"]) == ("heat", settings.winter_heat_target_temp)  # not step-limited to 23
    assert f"暖房{settings.winter_heat_target_temp}℃へ切り替えます" in result.reasoning


async def test_winter_cold_feedback_heats_a_little_warmer():
    ctl = run_with(winter(temp=23.5))
    await ctl.run_once(user_feedback={"feeling": "cold"})
    kwargs = ctl.echonet_client.set_aircon_state.call_args.kwargs
    assert (kwargs["mode"], kwargs["temp"]) == ("heat", settings.winter_heat_target_temp + 1)


@pytest.mark.parametrize("mode,target", [("auto", None), ("other", None), ("fan", 24), ("heat", 22)])
async def test_winter_never_switches_to_cooling(mode, target):
    ctl = run_with(winter(temp=29, humidity=65, mode=mode, target=target))  # overheated room
    _, result = await ctl.run_once()
    for call in ctl.echonet_client.set_aircon_state.call_args_list:
        assert call.kwargs.get("mode") not in ("cool", "dry")
    assert result.commands.mode not in ("cool", "dry")


async def test_winter_rejects_gemini_cooling_with_its_setting():
    ctl = run_with(winter(temp=24, mode="heat", target=22), decision(mode="cool", target_temperature=26))
    _, result = await ctl.run_once()
    ctl.echonet_client.set_aircon_state.assert_not_called()
    assert not result.should_change
    assert "冷房・除湿への切り替えは行いません" in result.reasoning


async def test_winter_heat_switch_waits_for_mode_buffer():
    ctl = run_with(winter())
    ctl.last_mode_change_times["aircon"] = datetime.now(timezone.utc) - timedelta(minutes=10)
    ctl.last_mode_change_times["127.0.0.1"] = datetime.now(timezone.utc) - timedelta(minutes=10)
    _, result = await ctl.run_once()
    assert result.commands.mode is None


async def test_warm_season_still_cools():
    s = winter(temp=29, humidity=65, mode="auto", target=None, temp_max=31)
    ctl = run_with(s)
    await ctl.run_once()
    assert ctl.echonet_client.set_aircon_state.call_args.kwargs["mode"] == "cool"


def test_season_context_reaches_gemini():
    assert ai_engine.season_context(winter())["season"] == "cold"
    assert "season" in ai_engine.SYSTEM_PROMPT and "暖房" in ai_engine.TIME_GUIDELINES["sleep"]


async def test_decision_log(monkeypatch, tmp_path):
    path = tmp_path / "decisions.jsonl"
    monkeypatch.setattr(settings, "decision_log_path", str(path))
    ctl = run_with(winter())
    await ctl.run_once()
    await ctl.run_once(dry_run=True)
    first, second = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert first["season"] == "cold" and first["source"] == "rule" and first["written"] is True
    assert first["state"]["mode"] == "cool" and first["commands"]["mode"] == "heat"
    assert first["outdoor"]["max"] == 18.0
    assert second["dry_run"] is True and second["written"] is False


async def test_decision_log_disabled_by_default(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(settings, "decision_log_path", "")
    await run_with(winter()).run_once()
    assert list(tmp_path.iterdir()) == []


async def test_winter_keep_answer_still_returns_to_heat():
    """Gemini must fill every field and may answer mode="keep"."""
    ctl = run_with(winter(), decision(mode="keep", power="keep", target_temperature=25, air_volume="keep"))
    await ctl.run_once()
    kwargs = ctl.echonet_client.set_aircon_state.call_args.kwargs
    assert (kwargs["mode"], kwargs["temp"]) == ("heat", settings.winter_heat_target_temp)


@pytest.mark.parametrize("mode", ["cool", None, "keep"])
async def test_winter_never_starts_a_stopped_unit_in_cooling(mode):
    s = winter()
    s.aircon.is_on = False
    ctl = run_with(s, decision(power="on", mode=mode))
    _, result = await ctl.run_once()
    ctl.echonet_client.set_aircon_state.assert_not_called()
    assert result.commands.power is None


async def test_winter_rejected_cooling_drops_its_airflow():
    s = winter(temp=24, mode="heat", target=22)
    s.aircon.air_direction = "lower"
    ctl = run_with(s, decision(mode="cool", target_temperature=26, air_volume="low", air_direction="horizontal"))
    _, result = await ctl.run_once()
    ctl.echonet_client.set_aircon_state.assert_not_called()
    assert "冷房・除湿には切り替えず" in result.user_message_ja


@pytest.mark.parametrize("baby,expected", [(False, "lower"), (True, "horizontal")])
async def test_winter_heat_switch_sets_direction_and_message(baby, expected):
    from src.domain.layout import HouseholdProfile
    s = winter()
    s.aircon.air_direction = "horizontal" if expected == "lower" else "auto"
    s.household = HouseholdProfile(has_baby=baby)
    ctl = run_with(s)
    _, result = await ctl.run_once()
    assert ctl.echonet_client.set_aircon_state.call_args.kwargs["direction"] == expected
    assert "暖房" in result.user_message_ja


async def test_mode_switch_setting_close_to_old_setting_is_kept():
    """cool 22 → heat 22 (feels cold) must send 22, not leave the unit's remembered heat setting."""
    ctl = run_with(winter(temp=23.5, target=22))
    await ctl.run_once(user_feedback={"feeling": "cold"})
    kwargs = ctl.echonet_client.set_aircon_state.call_args.kwargs
    assert (kwargs["mode"], kwargs["temp"]) == ("heat", 22)


async def test_mode_buffer_drops_the_setting_of_the_held_mode():
    s = winter(temp=29, mode="heat", target=20, temp_max=31)  # warm season: heat → cool 27 is proposed
    ctl = run_with(s, decision(mode="cool", target_temperature=27))
    ctl.last_mode_change_times["127.0.0.1"] = datetime.now(timezone.utc) - timedelta(minutes=10)
    _, result = await ctl.run_once()
    ctl.echonet_client.set_aircon_state.assert_not_called()  # no heat 24 jump from a cooling setting
    assert result.commands.target_temperature is None


def test_safety_guard_mode_buffer_drops_setting():
    from src.core.safety_guard import SafetyGuard
    s = winter(mode="heat", target=20)
    result = SafetyGuard().filter_decision(decision(mode="cool", target_temperature=27), s.aircon, None,
                                           last_mode_change_time=datetime.now(timezone.utc))
    assert result.commands.mode is None and result.commands.target_temperature is None


@pytest.mark.parametrize("comment,expected", [("寒い", "heat"), ("寒くない", None), ("寒暖差", None)])
async def test_winter_comment_feedback(comment, expected):
    ctl = run_with(winter(temp=24))  # not cold by temperature alone
    _, result = await ctl.run_once(user_feedback={"comment": comment})
    assert result.commands.mode == expected


async def test_decision_log_survives_nan(monkeypatch, tmp_path):
    path = tmp_path / "decisions.jsonl"
    monkeypatch.setattr(settings, "decision_log_path", str(path))
    s = winter()
    s.human_zone_di = float("nan")
    await run_with(s).run_once()
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["room"]["di"] is None


async def test_winter_no_change_answer_is_not_written():
    """Gemini fills required fields even when should_change is false; winter must not flip it to a write."""
    s = winter(temp=24, mode="heat", target=22)
    no_change = decision(mode="keep", target_temperature=25, air_volume="low")
    no_change.should_change = False
    ctl = run_with(s, no_change)
    _, result = await ctl.run_once()
    ctl.echonet_client.set_aircon_state.assert_not_called()
    assert not result.should_change


async def test_winter_rejected_start_sends_nothing():
    s = winter()
    s.aircon.is_on = False
    ctl = run_with(s, decision(power="on", mode="keep", target_temperature=25, air_volume="low"))
    _, result = await ctl.run_once()
    ctl.echonet_client.set_aircon_state.assert_not_called()
    assert "起動しません" in result.user_message_ja


@pytest.mark.parametrize("feedback", [{"feeling": "hot"}, {"comment": "暑い"}])
async def test_winter_hot_feedback_never_switches_to_heat(feedback):
    ctl = run_with(winter())
    _, result = await ctl.run_once(user_feedback=feedback)
    assert result.commands.mode != "heat"


async def test_winter_never_lowers_cooling_setting():
    ctl = run_with(winter(temp=24, target=26), decision(mode="cool", target_temperature=25))
    _, result = await ctl.run_once()
    ctl.echonet_client.set_aircon_state.assert_not_called()
    assert "設定温度は下げません" in result.reasoning


async def test_winter_heat_switch_waits_for_change_interval():
    ctl = run_with(winter())
    ctl.last_change_times["127.0.0.1"] = datetime.now(timezone.utc) - timedelta(minutes=5)
    _, result = await ctl.run_once()
    assert result.commands.mode is None and "暖房" not in result.user_message_ja


def test_switch_to_fan_keeps_deadband():
    from src.core.safety_guard import SafetyGuard
    s = winter(mode="cool", target=26)
    result = SafetyGuard().filter_decision(decision(mode="fan", target_temperature=26), s.aircon, None)
    assert result.commands.mode == "fan" and result.commands.target_temperature is None


async def test_decision_log_failure_does_not_stop_control(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "decision_log_path", str(tmp_path))  # a directory: open() fails
    ctl = run_with(winter())
    _, result = await ctl.run_once()
    assert result.commands.mode == "heat"


# ---------------- no heating in a warm room (2026-11-30〜12-02: "heat 21 to get ahead of the chill" at 24.5) ----------------

def stopped_fan(temp=24.5):
    s = winter(temp=temp, humidity=45, mode="fan", target=21)
    s.aircon.is_on = False
    return s


async def test_winter_warm_room_is_not_started_in_heating():
    ctl = run_with(stopped_fan(), decision(power="on", mode="heat", target_temperature=21, air_volume="low"))
    _, result = await ctl.run_once()
    ctl.echonet_client.set_aircon_state.assert_not_called()
    assert not result.should_change and "暖房は入れません" in result.user_message_ja


async def test_winter_running_unit_in_a_warm_room_does_not_switch_to_heating():
    s = winter(temp=24.0, humidity=45, mode="fan", target=None)
    ctl = run_with(s, decision(mode="heat", target_temperature=21))
    _, result = await ctl.run_once()
    ctl.echonet_client.set_aircon_state.assert_not_called()
    assert not result.should_change


@pytest.mark.parametrize("temp,feedback", [(21.0, None), (24.5, {"feeling": "cold"}), (24.5, {"comment": "寒い"})])
async def test_winter_heating_still_starts_when_cold(temp, feedback):
    ctl = run_with(stopped_fan(temp), decision(power="on", mode="heat", target_temperature=21, air_volume="low"))
    await ctl.run_once(user_feedback=feedback)
    assert ctl.echonet_client.set_aircon_state.call_args.kwargs["mode"] == "heat"


async def test_settings_are_not_sent_to_a_stopped_unit():
    ctl = run_with(stopped_fan(), decision(air_volume="low", target_temperature=24))
    _, result = await ctl.run_once()
    ctl.echonet_client.set_aircon_state.assert_not_called()
    assert not result.should_change and "停止中のエアコンの設定は変えません" in result.reasoning


# ---------------- cross-review (agy) follow-ups ----------------

def add_sensor(s, temp, level):
    from src.domain.climate import SensorMetric
    from src.domain.climate import calculate_discomfort_index
    s.sensors.append(SensorMetric(level, level, temp, 45, calculate_discomfort_index(temp, 45), 2, 2,
                                  0.1 if level == "floor" else 2.4, level, False, False))
    return s


async def test_warm_room_rule_also_holds_for_forced_tuning():
    ctl = run_with(stopped_fan(), decision(power="on", mode="heat", target_temperature=21))
    await ctl.run_once(force=True)
    ctl.echonet_client.set_aircon_state.assert_not_called()


@pytest.mark.parametrize("temp", [21.0, 24.5])
async def test_hot_feedback_never_starts_heating(temp):
    ctl = run_with(stopped_fan(temp), decision(power="on", mode="heat", target_temperature=21))
    await ctl.run_once(force=True, user_feedback={"feeling": "hot"})
    ctl.echonet_client.set_aircon_state.assert_not_called()


async def test_start_in_the_last_mode_heat_is_a_heat_start():
    s = stopped_fan()
    s.aircon.operation_mode = "heat"
    ctl = run_with(s, decision(power="on", mode="keep", target_temperature=22))
    await ctl.run_once()
    ctl.echonet_client.set_aircon_state.assert_not_called()


@pytest.mark.parametrize("temp,blocked", [(23.0, True), (22.9, False)])
async def test_warm_room_boundary(temp, blocked):
    ctl = run_with(stopped_fan(temp), decision(power="on", mode="heat", target_temperature=21))
    await ctl.run_once()
    assert ctl.echonet_client.set_aircon_state.called is not blocked


async def test_a_cold_floor_lets_heating_start():
    s = add_sensor(stopped_fan(24.0), 20.5, "floor")  # e.g. a baby on the floor
    ctl = run_with(s, decision(power="on", mode="heat", target_temperature=21))
    await ctl.run_once()
    assert ctl.echonet_client.set_aircon_state.call_args.kwargs["mode"] == "heat"


async def test_only_ceiling_readings_never_prove_a_room_warm():
    s = stopped_fan(26.0)
    s.sensors[0].height_level = "ceiling"
    ctl = run_with(s, decision(power="on", mode="heat", target_temperature=21))
    await ctl.run_once()
    assert ctl.echonet_client.set_aircon_state.call_args.kwargs["mode"] == "heat"


async def test_heating_unit_in_a_warm_room_can_still_be_adjusted_or_stopped():
    s = winter(temp=24.0, humidity=45, mode="heat", target=23)
    ctl = run_with(s, decision(mode="heat", target_temperature=22))
    await ctl.run_once()
    assert ctl.echonet_client.set_aircon_state.call_args.kwargs["temp"] == 22
    ctl = run_with(winter(temp=24.5, humidity=45, mode="fan", target=None), decision(power="off", mode="heat"))
    await ctl.run_once()
    assert ctl.echonet_client.set_aircon_state.call_args.kwargs["power"] == "off"


async def test_a_stopped_unit_may_still_be_started_in_fan_mode():
    ctl = run_with(stopped_fan(), decision(power="on", mode="fan"))
    await ctl.run_once()
    assert ctl.echonet_client.set_aircon_state.call_args.kwargs["power"] == "on"


async def test_purifier_change_survives_while_the_stopped_aircon_gets_nothing():
    ctl = run_with(stopped_fan(), decision(air_volume="low", air_purifier_airflow="high"))
    await ctl.run_once()
    ctl.echonet_client.set_aircon_state.assert_not_called()
    ctl.echonet_client.set_air_purifier_state.assert_called()


async def test_a_no_change_answer_for_a_stopped_unit_gets_no_note():
    answer = decision(power="keep", mode="keep", target_temperature=21, air_volume="keep", air_direction="keep")
    answer.should_change = False
    ctl = run_with(stopped_fan(), answer)
    _, result = await ctl.run_once()
    assert "停止中のエアコンの設定は変えません" not in result.reasoning
    assert "暖房は入れません" not in result.reasoning


async def test_a_held_start_leaves_no_settings_on_the_stopped_unit():
    s = stopped_fan(21.0)
    s.aircon.operation_mode = "heat"
    ctl = run_with(s, decision(power="on", mode="heat", target_temperature=22, air_volume="low"))
    ctl.last_mode_change_times["127.0.0.1"] = datetime.now(timezone.utc)
    await ctl.run_once()
    ctl.echonet_client.set_aircon_state.assert_not_called()


# ---------------- second review follow-ups ----------------

async def test_warm_room_and_switch_back_to_heat_read_the_room_alike():
    s = winter(temp=24.0, mode="cool", target=26)
    s.human_zone_temp = 22.0  # e.g. a ceiling reading pulled the zone average down
    ctl = run_with(s, decision(mode="heat", target_temperature=21))
    await ctl.run_once()
    call = ctl.echonet_client.set_aircon_state.call_args
    assert call is None or call.kwargs.get("mode") != "heat"


async def test_hot_comment_wins_over_cold_words_in_the_same_comment():
    ctl = run_with(winter(temp=21.0, mode="cool", target=26), decision(mode="keep"))
    await ctl.run_once(force=True, user_feedback={"comment": "外は寒いけど部屋は暑い"})
    call = ctl.echonet_client.set_aircon_state.call_args
    assert call is None or call.kwargs.get("mode") != "heat"


async def test_a_kept_purifier_does_not_turn_the_held_heat_into_a_mixed_message():
    answer = decision(power="on", mode="heat", target_temperature=21, air_purifier_airflow="keep")
    answer.user_message_ja = "暖房21℃で起動します"
    ctl = run_with(stopped_fan(), answer)
    _, result = await ctl.run_once()
    assert result.user_message_ja == "部屋が十分暖かいため、暖房は入れません"


async def test_hot_feedback_gets_its_own_message():
    ctl = run_with(stopped_fan(21.0), decision(power="on", mode="heat", target_temperature=21))
    _, result = await ctl.run_once(force=True, user_feedback={"feeling": "hot"})
    assert result.user_message_ja == "暑いとのことなので、暖房は入れません"
    assert "暑いとの申告があるため" in result.reasoning


@pytest.mark.parametrize("mode", ["heat", "fan", "cool"])
async def test_power_off_sends_nothing_but_off(mode):
    s = winter(temp=24.0, mode=mode, target=26)
    ctl = run_with(s, decision(power="off", mode="heat", target_temperature=21, air_volume="low", air_direction="lower"))
    await ctl.run_once()
    kwargs = ctl.echonet_client.set_aircon_state.call_args.kwargs
    assert kwargs["power"] == "off"
    assert all(kwargs.get(k) is None for k in ("mode", "temp", "volume", "direction"))


async def test_power_off_in_the_mode_buffer_sends_no_lone_settings():
    s = winter(temp=24.0, mode="cool", target=26)
    ctl = run_with(s, decision(power="off", mode="heat", target_temperature=21, air_volume="low"))
    ctl.last_mode_change_times["127.0.0.1"] = datetime.now(timezone.utc) - timedelta(minutes=50)
    await ctl.run_once()
    call = ctl.echonet_client.set_aircon_state.call_args
    assert call is None or all(call.kwargs.get(k) is None for k in ("temp", "volume", "direction"))


async def test_plasmacluster_is_not_sent_to_a_stopped_unit():
    ctl = run_with(stopped_fan(), decision(power="on", mode="heat", target_temperature=21, plasmacluster="on"))
    _, result = await ctl.run_once()
    ctl.echonet_client.set_aircon_state.assert_not_called()
    assert result.user_message_ja == "部屋が十分暖かいため、暖房は入れません"
    ctl = run_with(stopped_fan(), decision(plasmacluster="on"))
    await ctl.run_once()
    ctl.echonet_client.set_aircon_state.assert_not_called()
