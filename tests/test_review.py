"""Automatic cycles: the first stage only proposes, a review decides (docs/ai_decision_spec.md 5)."""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from src.config import settings
from src.core import review_engine as review_module
from src.core.review_engine import GeminiReviewEngine, ReviewBudget, ReviewOutcome
from src.domain.aircon import AirconControlCommand
from src.domain.climate import OutdoorWeather
from tests.test_ai_engine import snapshot
from tests.test_controller import controller
from tests.test_safety_guard import decision
from tests.test_season import winter


@pytest.fixture(autouse=True)
def review_on(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "review_enabled", True)
    monkeypatch.setattr(settings, "decision_log_path", str(tmp_path / "decisions.jsonl"))
    return tmp_path


def warm(temp=23, humidity=40):
    s = snapshot(temp, humidity)
    s.outdoor_weather = OutdoorWeather(temperature=27, humidity=60, weather_name="晴れ", temp_max=29, temp_min=22)
    return s


def fake_review(outcome=None):
    engine = Mock(spec=GeminiReviewEngine)
    engine.configured, engine.model = True, "review-model"
    engine.budget = ReviewBudget(48)
    engine.review = AsyncMock(return_value=outcome or ReviewOutcome(status="ok", verdict="approve", model="review-model",
                                                                    reasoning="妥当", user_message_ja="提案どおり"))
    return engine


def setup(s, proposal=None, review=None):
    ctl = controller()
    ctl.aggregator.collect_snapshots = AsyncMock(return_value=[s])
    if proposal is not None:
        ctl.ai_engine.evaluate_climate = AsyncMock(return_value=proposal)
    ctl.review_engine = review if review is not None else fake_review()
    return ctl


def records(tmp_path):
    return [json.loads(line) for line in (tmp_path / "decisions.jsonl").read_text(encoding="utf-8").splitlines()]


def no_change(**kwargs):
    d = decision(**kwargs)
    d.should_change = False
    return d


async def test_approve_writes_the_proposal(review_on):
    ctl = setup(warm(), decision(target_temperature=27))
    await ctl.run_once()
    ctl.review_engine.review.assert_awaited_once()
    assert ctl.echonet_client.set_aircon_state.call_args.kwargs["temp"] == 27
    record = records(review_on)[-1]
    assert record["written"] and record["review"]["status"] == "ok" and record["review"]["verdict"] == "approve"
    assert record["proposal"]["commands"] == {"target_temperature": 27}
    assert record["message_ja"] == "提案どおり"


async def test_modify_writes_the_review_commands_after_the_safety_checks():
    review = fake_review(ReviewOutcome(status="ok", verdict="modify", model="m", reasoning="r", user_message_ja="u",
                                       commands=AirconControlCommand(target_temperature=40)))
    ctl = setup(warm(), decision(target_temperature=27), review)
    await ctl.run_once()
    sent = ctl.echonet_client.set_aircon_state.call_args.kwargs["temp"]
    assert sent == 27  # SafetyGuard limits the step from the present 26℃; 40 is never sent


async def test_reject_writes_nothing(review_on):
    review = fake_review(ReviewOutcome(status="ok", verdict="reject", model="m", reasoning="様子見", user_message_ja="見送り"))
    ctl = setup(warm(), decision(target_temperature=27), review)
    _, result = await ctl.run_once()
    ctl.echonet_client.set_aircon_state.assert_not_called()
    assert not result.should_change
    assert records(review_on)[-1]["review"]["verdict"] == "reject" and not records(review_on)[-1]["written"]


@pytest.mark.parametrize("status", ["failed", "limit", "no_key"])
async def test_review_failure_never_falls_back_to_the_proposal(review_on, status):
    ctl = setup(warm(), decision(target_temperature=27), fake_review(ReviewOutcome(status=status, error="HTTP 429")))
    _, result = await ctl.run_once()
    ctl.echonet_client.set_aircon_state.assert_not_called()
    record = records(review_on)[-1]
    assert record["review"]["status"] == status and not record["written"]
    assert record["message_ja"]


async def test_calm_no_change_skips_the_review(review_on):
    ctl = setup(warm(), no_change())
    await ctl.run_once()
    ctl.review_engine.review.assert_not_awaited()
    record = records(review_on)[-1]
    assert record["review"] == {"status": "skipped", "skip_reason": "no_need"}
    assert "レビューしませんでした" in record["message_ja"]


async def test_uncertain_or_out_of_comfort_is_reviewed_even_without_a_change():
    proposal = no_change()
    proposal.uncertain = True
    ctl = setup(warm(), proposal)
    await ctl.run_once()
    ctl.review_engine.review.assert_awaited_once()
    ctl = setup(warm(31, 70), no_change())  # DI far above 75
    await ctl.run_once()
    context = ctl.review_engine.review.await_args.args[0]
    assert any("不快指数" in t for t in context["triggers"])
    assert context["limits"]["cool_target_range"] == list(ctl.safety_guard.cool_temp_range)


async def test_waiting_interval_or_stale_state_skips_the_review():
    ctl = setup(warm(), decision(target_temperature=27))
    ctl.record_change("127.0.0.1")
    await ctl.run_once()
    ctl.review_engine.review.assert_not_awaited()
    ctl.echonet_client.set_aircon_state.assert_not_called()
    s = warm()
    s.aircon.stale = True
    ctl = setup(s, decision(target_temperature=27))
    await ctl.run_once()
    ctl.review_engine.review.assert_not_awaited()


async def test_missing_review_engine_means_no_write(review_on):
    ctl = setup(warm(), decision(target_temperature=27))
    ctl.review_engine.configured = False
    await ctl.run_once()
    ctl.echonet_client.set_aircon_state.assert_not_called()
    assert records(review_on)[-1]["review"]["skip_reason"] == "no_key"


async def test_season_guard_heats_without_waiting_for_review(review_on):
    ctl = setup(winter(), no_change(air_purifier_airflow="high"))
    await ctl.run_once()
    ctl.review_engine.review.assert_not_awaited()
    kwargs = ctl.echonet_client.set_aircon_state.call_args.kwargs
    assert kwargs["mode"] == "heat"
    ctl.echonet_client.set_air_purifier_state.assert_not_called()  # only the heating switch skips review
    assert records(review_on)[-1]["review"]["skip_reason"] == "season_forced"


async def test_review_cannot_start_cooling_in_the_cold_season():
    s = winter(temp=24, mode="heat", target=21)
    review = fake_review(ReviewOutcome(status="ok", verdict="modify", model="m", reasoning="r", user_message_ja="u",
                                       commands=AirconControlCommand(mode="cool", target_temperature=26)))
    ctl = setup(s, decision(target_temperature=22), review)
    await ctl.run_once()
    for call in ctl.echonet_client.set_aircon_state.call_args_list:
        assert call.kwargs.get("mode") != "cool"


async def test_manual_control_during_review_wins(review_on):
    ctl = setup(warm(), decision(target_temperature=27))

    async def manual_meanwhile(context):
        ctl.record_change("127.0.0.1")
        return ReviewOutcome(status="ok", verdict="approve", model="m", reasoning="r", user_message_ja="u")
    ctl.review_engine.review = AsyncMock(side_effect=manual_meanwhile)
    await ctl.run_once()
    ctl.echonet_client.set_aircon_state.assert_not_called()
    assert records(review_on)[-1]["review"]["status"] == "stale_state"


async def test_review_waits_outside_the_controller_lock():
    ctl = setup(warm(), decision(target_temperature=27))
    seen = []

    async def check_lock(context):
        seen.append(ctl._lock.locked())
        return ReviewOutcome(status="ok", verdict="reject", model="m", reasoning="r", user_message_ja="u")
    ctl.review_engine.review = AsyncMock(side_effect=check_lock)
    await ctl.run_once()
    assert seen == [False]


@pytest.mark.parametrize("kwargs", [dict(force=True), dict(user_feedback={"feeling": "cold"})])
async def test_user_requests_are_applied_without_review(kwargs):
    ctl = setup(warm(), decision(target_temperature=27))
    await ctl.run_once(**kwargs)
    ctl.review_engine.review.assert_not_awaited()
    ctl.echonet_client.set_aircon_state.assert_called_once()


async def test_review_disabled_keeps_the_old_behaviour(monkeypatch):
    monkeypatch.setattr(settings, "review_enabled", False)
    ctl = setup(warm(), decision(target_temperature=27))
    await ctl.run_once()
    ctl.review_engine.review.assert_not_awaited()
    ctl.echonet_client.set_aircon_state.assert_called_once()


async def test_review_context_has_history_and_trend(review_on):
    now = datetime.now(review_module.JST)
    lines = [{"ts": (now - timedelta(hours=h)).isoformat(timespec="seconds"), "device": "127.0.0.1",
              "room": {"temp": 21.0, "humidity": 40, "di": 66.0}, "written": False} for h in (4, 2, 1)]
    (review_on / "decisions.jsonl").write_text("".join(json.dumps(r) + "\n" for r in lines), encoding="utf-8")
    s = warm()
    s.household = None
    ctl = setup(s, decision(target_temperature=27))
    await ctl.run_once()
    context = ctl.review_engine.review.await_args.args[0]
    assert len(context["history"]) == 3
    assert context["trend_3h"]["temp_change"] == 2.0  # 23 now vs 21 two hours ago (the 4 h one is too old)
    assert context["proposal"]["commands"] == {"target_temperature": 27}


# ---------------- the review engine itself ----------------

def gemini_reply(body):
    return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(body)}]}}]})


OK_BODY = {"verdict": "modify", "commands": {"power": "keep", "mode": "keep", "target_temperature": 25,
                                             "air_volume": "keep", "air_direction": "keep"},
           "reasoning": "根拠", "user_message_ja": "25℃にします"}


def transport(monkeypatch, respond):
    factory = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: factory(**kw, transport=httpx.MockTransport(respond)))


async def test_engine_uses_the_review_key_and_parses(monkeypatch, tmp_path):
    seen = []

    def respond(request):
        seen.append((request.url.path, request.headers["x-goog-api-key"]))
        return gemini_reply(OK_BODY)
    transport(monkeypatch, respond)
    engine = GeminiReviewEngine(api_key="review-key", model="m1", fallback_model="m2",
                                budget=ReviewBudget(5, tmp_path / "s.json"))
    outcome = await engine.review({"x": 1})
    assert outcome.status == "ok" and outcome.verdict == "modify" and outcome.commands.target_temperature == 25
    assert seen == [("/v1beta/models/m1:generateContent", "review-key")]


async def test_engine_falls_back_once_on_5xx_and_counts_both(monkeypatch, tmp_path):
    calls = []

    def respond(request):
        calls.append(request.url.path)
        return httpx.Response(503) if "m1" in request.url.path else gemini_reply(OK_BODY)
    transport(monkeypatch, respond)
    monkeypatch.setattr(review_module.asyncio, "sleep", AsyncMock())
    budget = ReviewBudget(5, tmp_path / "s.json")
    outcome = await GeminiReviewEngine(api_key="k", model="m1", fallback_model="m2", budget=budget).review({})
    assert outcome.status == "ok" and outcome.model == "m2" and len(calls) == 2
    assert budget.remaining() == 3


@pytest.mark.parametrize("response", [httpx.Response(429), httpx.Response(200, json={"candidates": []}),
                                      gemini_reply({"verdict": "maybe"})])
async def test_engine_failures_are_reported_not_raised(monkeypatch, tmp_path, response):
    transport(monkeypatch, lambda request: response)
    budget = ReviewBudget(5, tmp_path / "s.json")
    outcome = await GeminiReviewEngine(api_key="k", model="m1", fallback_model="m2", budget=budget).review({})
    assert outcome.status == "failed" and outcome.verdict is None
    assert "k" != outcome.error and (outcome.error or "").startswith(("HTTP", "Index", "Validation", "Value", "Key"))
    assert budget.failures == 1


async def test_engine_without_key_or_budget(tmp_path):
    assert (await GeminiReviewEngine(api_key="", budget=ReviewBudget(5)).review({})).status == "no_key"
    assert (await GeminiReviewEngine(api_key="k", budget=ReviewBudget(0)).review({})).status == "limit"


def test_budget_survives_a_restart_and_rolls_over_daily(monkeypatch, tmp_path):
    path = tmp_path / "review_state.json"
    first = ReviewBudget(3, path)
    assert first.take() and first.take()
    again = ReviewBudget(3, path)
    assert again.remaining() == 1
    monkeypatch.setattr(ReviewBudget, "today", staticmethod(lambda: "2099-01-01"))
    assert ReviewBudget(3, path).remaining() == 3


def test_budget_stops_after_repeated_failures_and_on_a_broken_file(tmp_path):
    budget = ReviewBudget(10, tmp_path / "s.json")
    for _ in range(review_module.FAILURES_TO_STOP):
        budget.take()
        budget.failed()
    assert budget.remaining() == 0 and not budget.take()
    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")
    assert ReviewBudget(10, broken).remaining() == 0  # unreadable state never means "unlimited"
