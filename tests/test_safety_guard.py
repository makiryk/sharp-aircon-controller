from datetime import datetime, timedelta, timezone
import pytest
from src.core.safety_guard import SafetyGuard
from src.domain.aircon import AIControlDecision, AirconControlCommand
from tests.test_ai_engine import snapshot


def decision(**kwargs):
    return AIControlDecision(should_change=True, commands=AirconControlCommand(**kwargs),
                             reasoning="test", user_message_ja="test")


@pytest.mark.parametrize("aware", [False, True])
def test_interval_and_force(aware):
    now = datetime.now(timezone.utc) if aware else datetime.now()
    guard = SafetyGuard()
    original = decision(target_temperature=27)
    result = guard.filter_decision(original, snapshot().aircon, now)
    assert not result.should_change
    assert "チャタリング防止インターバル待機中" in result.reasoning
    assert original.should_change
    assert guard.filter_decision(original, snapshot().aircon, now, force=True).should_change
    assert guard.filter_decision(original, snapshot().aircon, now - timedelta(seconds=2401)).should_change


def test_mode_change_buffer():
    guard = SafetyGuard()
    assert guard.min_mode_change_interval_seconds == 3600 and guard.deadband_temp == 0.6
    now = datetime.now(timezone.utc)
    result = guard.filter_decision(decision(mode="heat", power="on"), snapshot().aircon, None,
                                   last_mode_change_time=now - timedelta(seconds=3000))
    assert result.commands.mode is None and result.commands.power is None
    assert "安定化バッファ" in result.reasoning
    assert guard.filter_decision(decision(mode="heat"), snapshot().aircon, None,
                                 last_mode_change_time=now - timedelta(seconds=3601)).commands.mode == "heat"


@pytest.mark.parametrize("mode,current,target,expected", [
    ("cool", 25, 18, 24), ("cool", 28, 30, 28.5),
    ("heat", 20, 10, 19), ("heat", 23, 30, 24),
    ("cool", 26, 30, 27), ("cool", 27, 20, 26),
])
def test_limits(mode, current, target, expected):
    state = snapshot().aircon
    state.operation_mode, state.target_temperature = mode, current
    assert SafetyGuard().filter_decision(decision(target_temperature=target), state, None,
        force=True).commands.target_temperature == expected


def test_deadband_and_other_changes():
    guard = SafetyGuard()
    assert not guard.filter_decision(decision(target_temperature=26.2), snapshot().aircon, None).should_change
    assert not guard.filter_decision(decision(target_temperature=26.5), snapshot().aircon, None).should_change
    assert guard.filter_decision(decision(target_temperature=26.2, mode="dry"), snapshot().aircon, None).should_change


def auto_mode_unit():
    # SHARP unit in auto mode: B3 undefined, A4 unsupported (captured 2026-10-31).
    state = snapshot().aircon
    state.operation_mode, state.target_temperature, state.air_direction = "auto", None, None
    return state


def test_unknown_setting_drops_relative_temperature():
    result = SafetyGuard().filter_decision(decision(target_temperature=25), auto_mode_unit(), None)
    assert result.commands.target_temperature is None
    assert not result.should_change
    assert "設定温度が不明" in result.reasoning


@pytest.mark.parametrize("mode,target,expected", [("cool", 20, 24), ("cool", 27, 27), ("heat", 30, 24)])
def test_unknown_setting_allows_explicit_mode_switch(mode, target, expected):
    result = SafetyGuard().filter_decision(decision(mode=mode, target_temperature=target), auto_mode_unit(), None)
    assert (result.commands.mode, result.commands.target_temperature) == (mode, expected)
    assert result.should_change


def test_direction_dropped_for_unit_without_a4():
    result = SafetyGuard().filter_decision(decision(air_direction="lower", air_volume="low"), auto_mode_unit(), None)
    assert result.commands.air_direction is None
    assert result.commands.air_volume == "low"


@pytest.mark.parametrize("kwargs", [{"target_temperature": float("nan")}, {"mode": "bad"}])
def test_invalid(kwargs):
    assert not SafetyGuard().filter_decision(decision(**kwargs), snapshot().aircon, None).should_change
