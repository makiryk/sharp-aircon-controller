"""Automatic cycles: the first stage only proposes, a review decides (docs/ai_decision_spec.md 5)."""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from src.core.write_result import WriteResult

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
    monkeypatch.setitem(review_module.PRICES_USD, "m1", (1.5, 7.5))  # the dummy model names used below
    monkeypatch.setitem(review_module.PRICES_USD, "m2", (1.5, 7.5))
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
    ctl.echonet_client.get_aircon_state.return_value = s.aircon  # nobody touched the unit meanwhile
    return ctl


def records(tmp_path):
    return [json.loads(line) for line in (tmp_path / "decisions.jsonl").read_text(encoding="utf-8").splitlines()]


def no_change(**kwargs):
    d = decision(**kwargs)
    d.should_change = False
    return d


async def test_approve_writes_the_proposal(review_on):
    ctl = setup(warm(), decision(target_temperature=27))
    await ctl.run_once(automatic=True)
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
    await ctl.run_once(automatic=True)
    sent = ctl.echonet_client.set_aircon_state.call_args.kwargs["temp"]
    assert sent == 27  # SafetyGuard limits the step from the present 26℃; 40 is never sent


async def test_reject_writes_nothing(review_on):
    review = fake_review(ReviewOutcome(status="ok", verdict="reject", model="m", reasoning="様子見", user_message_ja="見送り"))
    ctl = setup(warm(), decision(target_temperature=27), review)
    _, result = await ctl.run_once(automatic=True)
    ctl.echonet_client.set_aircon_state.assert_not_called()
    assert not result.should_change
    assert records(review_on)[-1]["review"]["verdict"] == "reject" and not records(review_on)[-1]["written"]


@pytest.mark.parametrize("status", ["failed", "limit", "no_key"])
async def test_review_failure_never_falls_back_to_the_proposal(review_on, status):
    ctl = setup(warm(), decision(target_temperature=27), fake_review(ReviewOutcome(status=status, error="HTTP 429")))
    _, result = await ctl.run_once(automatic=True)
    ctl.echonet_client.set_aircon_state.assert_not_called()
    record = records(review_on)[-1]
    assert record["review"]["status"] == status and not record["written"]
    assert record["message_ja"]


async def test_calm_no_change_skips_the_review(review_on):
    ctl = setup(warm(), no_change())
    await ctl.run_once(automatic=True)
    ctl.review_engine.review.assert_not_awaited()
    record = records(review_on)[-1]
    assert record["review"] == {"status": "skipped", "skip_reason": "no_need"}
    assert "レビューしませんでした" in record["message_ja"]


async def test_uncertain_or_out_of_comfort_is_reviewed_even_without_a_change():
    proposal = no_change()
    proposal.uncertain = True
    ctl = setup(warm(), proposal)
    await ctl.run_once(automatic=True)
    ctl.review_engine.review.assert_awaited_once()
    ctl = setup(warm(31, 70), no_change())  # DI far above 75
    await ctl.run_once(automatic=True)
    context = ctl.review_engine.review.await_args.args[0]
    assert any("不快指数" in t for t in context["triggers"])
    assert context["limits"]["cool_target_range"] == list(ctl.safety_guard.cool_temp_range)


async def test_waiting_interval_or_stale_state_skips_the_review():
    ctl = setup(warm(), decision(target_temperature=27))
    ctl.record_change("127.0.0.1")
    await ctl.run_once(automatic=True)
    ctl.review_engine.review.assert_not_awaited()
    ctl.echonet_client.set_aircon_state.assert_not_called()
    s = warm()
    s.aircon.stale = True
    ctl = setup(s, decision(target_temperature=27))
    await ctl.run_once(automatic=True)
    ctl.review_engine.review.assert_not_awaited()


async def test_missing_review_engine_means_no_write(review_on):
    ctl = setup(warm(), decision(target_temperature=27))
    ctl.review_engine.configured = False
    await ctl.run_once(automatic=True)
    ctl.echonet_client.set_aircon_state.assert_not_called()
    assert records(review_on)[-1]["review"]["skip_reason"] == "no_key"


async def test_season_guard_heats_without_waiting_for_review(review_on):
    ctl = setup(winter(), no_change(air_purifier_airflow="high"))
    await ctl.run_once(automatic=True)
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
    await ctl.run_once(automatic=True)
    for call in ctl.echonet_client.set_aircon_state.call_args_list:
        assert call.kwargs.get("mode") != "cool"


async def test_manual_control_during_review_wins(review_on):
    ctl = setup(warm(), decision(target_temperature=27))

    async def manual_meanwhile(context):
        ctl.record_change("127.0.0.1")
        return ReviewOutcome(status="ok", verdict="approve", model="m", reasoning="r", user_message_ja="u")
    ctl.review_engine.review = AsyncMock(side_effect=manual_meanwhile)
    await ctl.run_once(automatic=True)
    ctl.echonet_client.set_aircon_state.assert_not_called()
    assert records(review_on)[-1]["review"]["status"] == "stale_state"


async def test_review_waits_outside_the_controller_lock():
    ctl = setup(warm(), decision(target_temperature=27))
    seen = []

    async def check_lock(context):
        seen.append(ctl._lock.locked())
        return ReviewOutcome(status="ok", verdict="reject", model="m", reasoning="r", user_message_ja="u")
    ctl.review_engine.review = AsyncMock(side_effect=check_lock)
    await ctl.run_once(automatic=True)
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
    await ctl.run_once(automatic=True)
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
    await ctl.run_once(automatic=True)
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


# ---------------- fixes after the first cross-review ----------------

async def test_approving_a_no_change_proposal_writes_nothing(review_on):
    proposal = no_change(power="keep", mode="keep", target_temperature=27, air_volume="keep", air_direction="keep")
    proposal.uncertain = True  # Gemini fills every required field even when it says "no change"
    ctl = setup(warm(), proposal)
    await ctl.run_once(automatic=True)
    ctl.review_engine.review.assert_awaited_once()
    assert ctl.review_engine.review.await_args.args[0]["proposal"]["commands"] == {}
    ctl.echonet_client.set_aircon_state.assert_not_called()
    assert records(review_on)[-1]["proposal"]["commands"] == {}


@pytest.mark.parametrize("proposal", [decision(mode="heat", target_temperature=22), decision(power="off")])
async def test_season_guard_does_not_depend_on_the_proposal(review_on, proposal):
    review = fake_review(ReviewOutcome(status="failed", error="HTTP 503"))
    ctl = setup(winter(), proposal, review)
    await ctl.run_once(automatic=True)
    review.review.assert_not_awaited()
    assert ctl.echonet_client.set_aircon_state.call_args.kwargs["mode"] == "heat"
    assert records(review_on)[-1]["review"]["skip_reason"] == "season_forced"


async def test_requests_without_the_automatic_flag_are_never_reviewed():
    """MCP's diagnose_and_tune with its defaults calls run_all(force=False) with no feedback."""
    ctl = setup(warm(), decision(target_temperature=27))
    await ctl.run_once()
    ctl.review_engine.review.assert_not_awaited()
    ctl.echonet_client.set_aircon_state.assert_called_once()


async def test_a_remote_control_change_during_review_wins(review_on):
    ctl = setup(warm(), decision(target_temperature=27))
    changed = warm().aircon
    changed.target_temperature = 24
    ctl.echonet_client.get_aircon_state.return_value = changed
    await ctl.run_once(automatic=True)
    ctl.echonet_client.set_aircon_state.assert_not_called()
    assert records(review_on)[-1]["review"]["status"] == "stale_state"
    ctl.echonet_client.get_aircon_state.side_effect = OSError("timeout")
    await ctl.run_once(automatic=True)
    ctl.echonet_client.set_aircon_state.assert_not_called()  # an unreadable unit counts as changed


@pytest.mark.parametrize("meanwhile", ["auto_off", "layout"])
async def test_stopping_auto_control_or_saving_the_layout_during_review(meanwhile):
    ctl = setup(warm(), decision(target_temperature=27))

    async def act(context):
        if meanwhile == "auto_off":
            ctl.set_auto_control(False)
        else:
            ctl.aggregator.layout = object()
        return ReviewOutcome(status="ok", verdict="approve", model="m", reasoning="r", user_message_ja="u")
    ctl.review_engine.review = AsyncMock(side_effect=act)
    await ctl.run_once(automatic=True)
    ctl.echonet_client.set_aircon_state.assert_not_called()


def two_units():
    first, second = warm(), warm()
    first.aircon.device_id, second.aircon.device_id = "living", "bedroom"
    second.aircon.ip_address = "127.0.0.3"
    return first, second


async def test_shared_purifier_written_by_one_unit_does_not_block_the_other(review_on):
    first, second = two_units()
    ctl = setup(first, decision(target_temperature=27, air_purifier_airflow="high"))
    ctl.aggregator.collect_snapshots = AsyncMock(return_value=[first, second])
    ctl.echonet_client.get_aircon_state.side_effect = lambda ip: first.aircon if ip == "127.0.0.1" else second.aircon
    await ctl.run_all(automatic=True)
    assert ctl.echonet_client.set_aircon_state.call_count == 2  # both aircons
    assert ctl.echonet_client.set_air_purifier_state.call_count == 1  # the shared purifier only once
    assert [r["written"] for r in records(review_on)] == [True, True]


async def test_season_forced_unit_respects_a_manual_change_during_the_other_review(review_on):
    cold, other = winter(), winter(temp=24, mode="heat", target=21)
    cold.aircon.device_id, other.aircon.device_id, other.aircon.ip_address = "bedroom", "living", "127.0.0.3"
    ctl = setup(cold, decision(target_temperature=22))
    ctl.aggregator.collect_snapshots = AsyncMock(return_value=[cold, other])

    async def manual_on_bedroom(context):
        ctl.record_change("bedroom")
        return ReviewOutcome(status="ok", verdict="reject", model="m", reasoning="r", user_message_ja="u")
    ctl.review_engine.review = AsyncMock(side_effect=manual_on_bedroom)
    await ctl.run_all(automatic=True)
    ctl.echonet_client.set_aircon_state.assert_not_called()
    assert records(review_on)[0]["review"]["status"] == "stale_state"


async def test_stopped_unit_is_not_reviewed_for_room_numbers_alone():
    s = warm(31, 70)
    s.aircon.is_on = False
    ctl = setup(s, no_change())
    await ctl.run_once(automatic=True)
    ctl.review_engine.review.assert_not_awaited()


async def test_no_key_is_recorded_as_no_key(review_on):
    ctl = setup(warm(), decision(target_temperature=27))
    ctl.review_engine.configured = False
    await ctl.run_once(automatic=True)
    assert records(review_on)[-1]["review"]["status"] == "no_key"


async def test_write_errors_keep_only_the_error_type(review_on):
    ctl = setup(warm(), decision(target_temperature=27))
    ctl.echonet_client.set_aircon_state.side_effect = OSError("192.168.10.5 unreachable")
    with pytest.raises(OSError):
        await ctl.run_once(automatic=True)
    assert records(review_on)[-1]["error"] == "OSError"


async def test_unexpected_review_error_is_a_failed_review(review_on):
    ctl = setup(warm(), decision(target_temperature=27))
    ctl.review_engine.review = AsyncMock(side_effect=RuntimeError("boom"))
    await ctl.run_once(automatic=True)
    ctl.echonet_client.set_aircon_state.assert_not_called()
    assert records(review_on)[-1]["review"]["status"] == "failed"


async def test_household_notes_never_reach_the_reviewer():
    from src.domain.layout import HouseholdProfile
    s = warm()
    s.household = HouseholdProfile(has_baby=True, notes="祖母は1階の和室")
    ctl = setup(s, decision(target_temperature=27))
    await ctl.run_once(automatic=True)
    context = ctl.review_engine.review.await_args.args[0]
    assert context["snapshot"]["household"]["has_baby"] is True
    assert "祖母" not in json.dumps(context, ensure_ascii=False, default=str)


def test_broken_utf8_lines_are_skipped(tmp_path):
    from src.core.decision_log import read_decisions
    log = tmp_path / "d.jsonl"
    good = json.dumps({"ts": "1", "device": "a", "message_ja": "日本語"}, ensure_ascii=False).encode("utf-8")
    cut = json.dumps({"ts": "2", "m": "日本"}, ensure_ascii=False).encode("utf-8")[:-4]
    log.write_bytes(good + b"\n" + cut + b"\n")
    assert [r["ts"] for r in read_decisions(str(log))] == ["1"]


def failing_saves(monkeypatch):
    """Make the atomic rename fail the same way on Windows and on Linux (the VM)."""
    from pathlib import Path
    real = Path.replace
    state = {"fail": True}

    def replace(self, target):
        if state["fail"]:
            raise PermissionError("read-only")
        return real(self, target)
    monkeypatch.setattr(Path, "replace", replace)
    return state


def test_budget_fails_closed_when_the_state_cannot_be_saved(monkeypatch, tmp_path):
    failing_saves(monkeypatch)
    budget = ReviewBudget(10, tmp_path / "review_state.json")
    assert not budget.take()
    assert budget.remaining() == 0


async def test_limit_after_a_failed_first_model_names_the_model_that_was_called(monkeypatch, tmp_path):
    transport(monkeypatch, lambda request: httpx.Response(503))
    monkeypatch.setattr(review_module.asyncio, "sleep", AsyncMock())
    outcome = await GeminiReviewEngine(api_key="k", model="m1", fallback_model="m2",
                                       budget=ReviewBudget(1, tmp_path / "s.json")).review({})
    assert (outcome.status, outcome.model, outcome.error) == ("limit", "m1", "HTTP 503")
    assert outcome.elapsed_ms is not None


# ---------------- fixes after the second cross-review ----------------

async def test_a_stop_during_the_read_back_still_wins(review_on):
    s = warm()
    ctl = setup(s, decision(target_temperature=27))

    def read_back(ip):
        ctl.set_auto_control(False)  # the stop API does not take the controller lock
        return s.aircon
    ctl.echonet_client.get_aircon_state.side_effect = read_back
    await ctl.run_once(automatic=True)
    ctl.echonet_client.set_aircon_state.assert_not_called()
    assert records(review_on)[-1]["message_ja"] == "自動運転が止められたため、操作しません"


async def test_a_stop_and_restart_during_review_discards_the_old_decision():
    ctl = setup(warm(), decision(target_temperature=27))

    async def stop_and_restart(context):
        ctl.set_auto_control(False)
        ctl.set_auto_control(True)
        return ReviewOutcome(status="ok", verdict="approve", model="m", reasoning="r", user_message_ja="u")
    ctl.review_engine.review = AsyncMock(side_effect=stop_and_restart)
    await ctl.run_once(automatic=True)
    ctl.echonet_client.set_aircon_state.assert_not_called()


async def test_a_stop_and_restart_during_the_first_stage_discards_the_proposal():
    ctl = setup(warm(), None)

    async def propose_while_stopped(snapshot):
        ctl.set_auto_control(False)
        ctl.set_auto_control(True)
        return decision(target_temperature=27)
    ctl.ai_engine.evaluate_climate = AsyncMock(side_effect=propose_while_stopped)
    await ctl.run_once(automatic=True)
    ctl.echonet_client.set_aircon_state.assert_not_called()


async def test_a_stop_during_the_aircon_write_keeps_the_purifier_unwritten(review_on):
    s = warm()
    ctl = setup(s, decision(target_temperature=27, air_purifier_airflow="high"))

    def aircon_write(ip, **values):
        ctl.set_auto_control(False)
        return WriteResult(applied=["temp"])
    ctl.echonet_client.set_aircon_state.side_effect = aircon_write
    await ctl.run_once(automatic=True)
    ctl.echonet_client.set_aircon_state.assert_called_once()
    ctl.echonet_client.set_air_purifier_state.assert_not_called()
    record = records(review_on)[-1]
    assert record["written"] and "air_purifier_airflow" not in record["commands"]
    assert "空気清浄機は変更していません" in record["message_ja"]


async def test_no_review_is_paid_for_after_a_stop(review_on):
    ctl = setup(warm(), None)

    async def propose_then_stop(snapshot):
        ctl.set_auto_control(False)
        return decision(target_temperature=27)
    ctl.ai_engine.evaluate_climate = AsyncMock(side_effect=propose_then_stop)
    await ctl.run_once(automatic=True)
    ctl.review_engine.review.assert_not_awaited()
    assert records(review_on)[-1]["review"]["skip_reason"] == "auto_off"


def test_only_our_fixed_error_messages_are_kept():
    from src.core.scheduler import error_text
    assert error_text(RuntimeError("Aircon command rejected")) == "Aircon command rejected"
    assert error_text(RuntimeError("Failed for token secret")) == "RuntimeError"
    assert error_text(OSError("192.168.10.5 unreachable")) == "OSError"


def test_budget_resumes_once_the_state_file_can_be_written_again(monkeypatch, tmp_path):
    saves = failing_saves(monkeypatch)
    budget = ReviewBudget(10, tmp_path / "review_state.json")
    assert not budget.take()
    saves["fail"] = False
    assert budget.remaining() == 9  # the call counted while unsaved is kept
    assert json.loads((tmp_path / "review_state.json").read_text(encoding="utf-8"))["count"] == 1


# ---------------- monthly yen limit (credits must cover the Alexa skill too) ----------------

def priced_reply(body, prompt=4000, output=300, thoughts=700):
    reply = gemini_reply(body).json()
    reply["usageMetadata"] = {"promptTokenCount": prompt, "candidatesTokenCount": output,
                              "thoughtsTokenCount": thoughts, "totalTokenCount": prompt + output + thoughts}
    return httpx.Response(200, json=reply)


def test_usage_cost_counts_everything_past_the_prompt_and_unknown_models_have_no_price():
    usage = {"promptTokenCount": 1_000_000, "candidatesTokenCount": 500_000, "thoughtsTokenCount": 500_000,
             "totalTokenCount": 2_000_000}
    assert review_module.usage_cost_jpy("gemini-4-hydrogen", usage, 100) == pytest.approx((1.5 + 7.5) * 100)
    assert review_module.usage_cost_jpy("some-new-model", usage, 100) is None
    # tokens the parts do not name (e.g. tool use) are still counted through the total
    assert review_module.usage_cost_jpy("m1", {"promptTokenCount": 0, "totalTokenCount": 1_000_000}, 100) \
        == pytest.approx(750)


@pytest.mark.parametrize("usage", [{}, {"promptTokenCount": 1}, {"promptTokenCount": 5, "totalTokenCount": 4},
                                   {"promptTokenCount": -1, "totalTokenCount": 3},
                                   {"promptTokenCount": "1", "totalTokenCount": 3},
                                   {"promptTokenCount": 1, "totalTokenCount": 3, "thoughtsTokenCount": None}])
def test_incomplete_or_odd_usage_keeps_the_reserve(usage):
    assert review_module.usage_cost_jpy("gemini-4-hydrogen", usage, 100) is None


def test_budget_stops_for_the_month_before_the_yen_limit(monkeypatch, tmp_path):
    path = tmp_path / "s.json"
    budget = ReviewBudget(48, path, monthly_limit_jpy=25, reserve_jpy=10)
    assert budget.take() and budget.take()
    assert budget.refusal() == "limit_month" and not budget.take()  # 20 + 10 would pass 25
    assert budget.refusal(3) == "limit_month"  # the reserve is a floor
    assert ReviewBudget(48, path, monthly_limit_jpy=25, reserve_jpy=10).refusal() == "limit_month"  # restart
    monkeypatch.setattr(ReviewBudget, "today", staticmethod(lambda: "2099-02-01"))
    assert ReviewBudget(48, path, monthly_limit_jpy=25, reserve_jpy=10).refusal() is None  # next month


def test_a_worst_case_larger_than_what_is_left_is_refused(tmp_path):
    budget = ReviewBudget(48, tmp_path / "s.json", monthly_limit_jpy=100, reserve_jpy=10)
    assert budget.reserve(95) is not None
    assert budget.refusal(10) == "limit_month" and budget.reserve(5) is None


def test_settle_lowers_the_reserve_to_the_real_cost_only(tmp_path):
    budget = ReviewBudget(48, tmp_path / "s.json", monthly_limit_jpy=100, reserve_jpy=10)
    first = budget.reserve(20)
    budget.settle(first, 1.25)
    assert budget.spent_jpy == pytest.approx(1.25)
    second = budget.reserve(20)
    budget.settle(second, None)  # unknown cost keeps the reserve
    assert budget.spent_jpy == pytest.approx(21.25)
    third = budget.reserve(10)
    budget.settle(third, 30)  # more than reserved: the real cost is what counts
    assert budget.spent_jpy == pytest.approx(51.25)


def test_calls_across_the_month_boundary_settle_in_their_own_month(monkeypatch, tmp_path):
    budget = ReviewBudget(48, tmp_path / "s.json", monthly_limit_jpy=100, reserve_jpy=10)
    old = budget.reserve()  # still waiting when the month turns
    monkeypatch.setattr(ReviewBudget, "today", staticmethod(lambda: "2099-02-01"))
    new = budget.reserve()
    budget.settle(new, 1.0)
    budget.settle(old, 1.0)  # must not take anything off the new month
    assert budget.spent_jpy == pytest.approx(1.0)


@pytest.mark.parametrize("state", [
    {"day": "TODAY", "count": 0, "failures": 0, "month": "MONTH", "spent_jpy": float("nan")},
    {"day": "TODAY", "count": 0, "failures": 0, "month": "MONTH", "spent_jpy": -50},
    {"day": "TODAY", "count": 0, "failures": 0, "month": "1999-01", "spent_jpy": 0},
    {"day": "yesterday", "count": 0, "failures": 0, "month": "MONTH", "spent_jpy": 0},
    {"day": "TODAY", "count": -3, "failures": 0, "month": "MONTH", "spent_jpy": 0},
    {"day": "TODAY", "count": 0, "failures": 0, "month": "MONTH", "spent_jpy": "1"},
    {"day": "2026-13-99", "count": 0, "failures": 0, "month": "2026-13", "spent_jpy": 0},
    {"day": "TODAY", "count": 0, "failures": 0, "month": "MONTH", "spent_jpy": 10 ** 400},
])
def test_odd_values_in_the_state_file_mean_the_month_is_used_up(tmp_path, state):
    today = ReviewBudget.today()
    text = json.dumps(state).replace("TODAY", today).replace("MONTH", today[:7])
    path = tmp_path / "s.json"
    path.write_text(text, encoding="utf-8")
    budget = ReviewBudget(48, path, monthly_limit_jpy=100, reserve_jpy=10)
    assert budget.month_left_jpy() == 0 and budget.refusal() is not None


def test_old_state_file_and_broken_file_for_the_month(tmp_path):
    old = tmp_path / "old.json"
    old.write_text(json.dumps({"day": ReviewBudget.today(), "count": 3, "failures": 0}), encoding="utf-8")
    assert ReviewBudget(48, old, monthly_limit_jpy=100, reserve_jpy=10).month_left_jpy() == pytest.approx(70)
    broken = tmp_path / "broken.json"
    broken.write_text("{", encoding="utf-8")
    assert ReviewBudget(48, broken, monthly_limit_jpy=100, reserve_jpy=10).month_left_jpy() == 0


def test_without_a_state_file_paid_calls_are_refused():
    assert ReviewBudget(48, None, monthly_limit_jpy=100, reserve_jpy=10).refusal() == "limit_month"


def test_a_failed_settle_save_keeps_the_worst_case_after_a_restart(monkeypatch, tmp_path):
    path = tmp_path / "s.json"
    budget = ReviewBudget(48, path, monthly_limit_jpy=100, reserve_jpy=10)
    reservation = budget.reserve(20)
    monkeypatch.setattr(review_module.Path, "replace", Mock(side_effect=OSError("disk")))
    budget.settle(reservation, 1.0)
    monkeypatch.undo()
    assert ReviewBudget(48, path, monthly_limit_jpy=100, reserve_jpy=10).month_left_jpy() == pytest.approx(80)


async def test_engine_reserves_the_worst_case_and_settles_from_usage(monkeypatch, tmp_path):
    seen = []

    def respond(request):
        seen.append(json.loads(request.content)["generationConfig"]["maxOutputTokens"])
        return priced_reply(OK_BODY)
    transport(monkeypatch, respond)
    monkeypatch.setattr(settings, "review_jpy_per_usd", 100)
    budget = ReviewBudget(5, tmp_path / "s.json", monthly_limit_jpy=100, reserve_jpy=1)
    outcome = await GeminiReviewEngine(api_key="k", model="gemini-4-hydrogen", fallback_model="",
                                       budget=budget).review({})
    assert outcome.status == "ok" and seen == [settings.review_max_output_tokens]
    assert budget.spent_jpy == pytest.approx((4000 * 1.5 + 1000 * 7.5) / 1_000_000 * 100)


async def test_engine_refuses_when_the_worst_case_does_not_fit(monkeypatch, tmp_path):
    calls = []
    transport(monkeypatch, lambda request: calls.append(1) or priced_reply(OK_BODY))
    monkeypatch.setattr(settings, "review_jpy_per_usd", 100)
    # 8192 output tokens alone cost about 6.1 yen at this rate; 5 yen left is not enough
    budget = ReviewBudget(5, tmp_path / "s.json", monthly_limit_jpy=5, reserve_jpy=1)
    outcome = await GeminiReviewEngine(api_key="k", model="gemini-4-hydrogen", fallback_model="",
                                       budget=budget).review({})
    assert outcome.status == "limit_month" and not calls
    from src.core.scheduler import MESSAGES
    assert "料金の上限" in MESSAGES["limit_month"]


async def test_engine_settles_a_billed_reply_that_fails_validation(monkeypatch, tmp_path):
    transport(monkeypatch, lambda request: priced_reply({"verdict": "maybe"}))
    monkeypatch.setattr(settings, "review_jpy_per_usd", 100)
    budget = ReviewBudget(5, tmp_path / "s.json", monthly_limit_jpy=100, reserve_jpy=1)
    outcome = await GeminiReviewEngine(api_key="k", model="gemini-4-hydrogen", fallback_model="",
                                       budget=budget).review({})
    assert outcome.status == "failed" and budget.spent_jpy == pytest.approx(1.35)  # settled, not the reserve


async def test_engine_never_calls_a_model_without_a_price(monkeypatch, tmp_path):
    calls = []
    transport(monkeypatch, lambda request: calls.append(request.url.path) or priced_reply(OK_BODY))
    budget = ReviewBudget(5, tmp_path / "s.json", monthly_limit_jpy=100, reserve_jpy=1)
    only_unknown = GeminiReviewEngine(api_key="k", model="gemini-9-new", fallback_model="", budget=budget)
    assert (await only_unknown.review({})).status == "failed" and not calls and budget.count == 0
    with_known = GeminiReviewEngine(api_key="k", model="gemini-9-new", fallback_model="gemini-3.8-flash",
                                    budget=budget)
    assert (await with_known.review({})).status == "ok"
    assert calls == ["/v1beta/models/gemini-3.8-flash:generateContent"]


async def test_heat_start_in_a_warm_room_is_not_sent_to_review(review_on):
    """2026-11-30〜12-02: 17 of 25 paid reviews only rejected "start heating at 21" in a 24.5 degree room."""
    s = winter(temp=24.5, humidity=45, mode="fan", target=21)
    s.aircon.is_on = False
    ctl = setup(s, decision(power="on", mode="heat", target_temperature=21, air_volume="low"))
    await ctl.run_once(automatic=True)
    ctl.review_engine.review.assert_not_awaited()
    ctl.echonet_client.set_aircon_state.assert_not_called()
    assert records(review_on)[-1]["review"]["skip_reason"] == "no_need"
