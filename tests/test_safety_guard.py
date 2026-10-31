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
    assert guard.filter_decision(original, snapshot().aircon, now - timedelta(seconds=901)).should_change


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
    assert guard.filter_decision(decision(target_temperature=26.2, mode="dry"), snapshot().aircon, None).should_change


@pytest.mark.parametrize("kwargs", [{"target_temperature": float("nan")}, {"mode": "bad"}])
def test_invalid(kwargs):
    assert not SafetyGuard().filter_decision(decision(**kwargs), snapshot().aircon, None).should_change
