"""Serialize collection, inference, safety checks and device writes."""
import asyncio
import contextvars
import functools
import threading
import json
import logging
import math
import re
import unicodedata
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from src.config import settings
from src.core.aggregator import ClimateAggregator
from src.core import ai_engine as ai_engine_module
from src.core.ai_engine import JST, GeminiDecisionEngine, is_sleep_time, season_context, time_context
from src.core.decision_log import read_decisions
from src.core.review_engine import GeminiReviewEngine, ReviewOutcome
from src.core.season import is_cold_season
from src.core.safety_guard import SafetyGuard
from src.adapters.echonet.client import EchonetClient
from src.adapters.homeassistant.client import HomeAssistantClient
from src.core.write_result import CANCELLED, PREVIOUS, STOPPED, WriteResult
from src.domain.climate import AirconState, AirPurifierState, ClimateSpatialSnapshot
from src.domain.aircon import AIControlDecision, AirconControlCommand

logger = logging.getLogger(__name__)

# Comfort band of the human zone (docs/ai_decision_spec.md 1.1 and 5.3): outside it the proposal is
# treated as "uncertain" and reviewed even if the first stage saw no reason to change.
COMFORT_DI_LOW, COMFORT_DI_HIGH = 60.0, 75.0
TEMP_SHIFT_FOR_REVIEW = 1.5
FORCED_HEAT_FIELDS = ("power", "mode", "target_temperature", "air_direction")

MESSAGES = {
    "no_need": "迷いがなく変更もないため、レビューしませんでした",
    "waiting": "変更間隔の待機中のため、レビューせず現状を維持します",
    "stale": "エアコンの最新状態を取得できないため、レビューせず現状を維持します",
    "no_key": "レビュー用のキーが設定されていないため、操作しません",
    "limit": "1日のレビューの上限に達したため、操作しません",
    "limit_month": "今月のレビューの料金の上限に達したため、操作しません",
    "failed": "レビューに失敗したため、操作しません",
    "stale_state": "レビューの間に機器が操作されたため、今回は操作しません",
    "reject": "レビューで見送りと判断したため、操作しません",
    "approve_no_change": "レビューで現状維持が妥当と判断したため、操作しません",
    "guarded": "レビューの結果は安全装置の条件により見送りました",
    "auto_off": "自動運転が止められたため、操作しません",
}
PURIFIER_FIELDS = ("air_purifier_airflow", "purifier_humidification", "purifier_mode")
COMMAND_FIELDS = {
    "power": "power", "mode": "mode", "temp": "target_temperature", "volume": "air_volume",
    "direction": "air_direction", "plasmacluster": "plasmacluster",
    "purifier.volume": "air_purifier_airflow", "purifier.humidification": "purifier_humidification",
    "purifier.mode": "purifier_mode",
}
FIELD_LABELS = {
    "power": "電源", "mode": "モード", "temp": "設定温度", "volume": "風量",
    "direction": "風向", "plasmacluster": "プラズマクラスター",
    "purifier.volume": "空気清浄機の風量", "purifier.humidification": "空気清浄機の加湿",
    "purifier.mode": "空気清浄機のモード",
}


def coolest_occupied_temp(snapshot: ClimateSpatialSnapshot) -> Optional[float]:
    """The coolest reading below the ceiling (floor, seating, standing), or None when only ceiling-level
    readings are fresh: an aircon's own intake near the ceiling must never prove a room warm."""
    temps = [s.temperature for s in snapshot.sensors
             if s.height_level != "ceiling" and isinstance(s.temperature, (int, float)) and math.isfinite(s.temperature)
             and s.temperature > 0]
    return min(temps) if temps else None


def aircon_key(aircon: AirconState) -> str:
    return aircon.device_id or aircon.ip_address or "aircon"


def purifier_key(purifier: AirPurifierState) -> str:
    return f"purifier:{purifier.ip_address or settings.sharp_air_purifier_ip}"


def room_matches(room, *values):
    """Normalize room aliases while retaining specific device/location suffixes."""
    def normalize(value):
        value = unicodedata.normalize("NFKC", value or "").casefold()
        for alias, canonical in (("リビング", "living"), ("居間", "living"),
                                 ("寝室", "bedroom"), ("和室", "washitsu"),
                                 ("書斎", "study"), ("子供部屋", "kids"), ("子ども部屋", "kids")):
            value = value.replace(alias, canonical)
        return re.sub(r"[\W_]+", "", value)
    target = normalize(room)
    return bool(target) and any(target in normalize(value) for value in values)


def select_room_snapshots(snapshots, room):
    if not room:
        return snapshots
    # An exact device identifier/name takes precedence over a broader room match.
    exact = [s for s in snapshots if room in (s.aircon.device_id, s.aircon.name)]
    selected = exact or [s for s in snapshots if room_matches(room, s.zone, s.aircon.name, s.aircon.device_id)]
    if not selected:
        raise ValueError(f"指定された部屋・機器が見つかりません: {room}")
    return selected


@dataclass
class _PendingUnit:
    """One unit between the proposal (under the lock) and the final write (under the lock again)."""
    snapshot: ClimateSpatialSnapshot
    key: str
    proposal: AIControlDecision
    effective: AIControlDecision
    triggers: List[str]
    skip: Optional[str]
    markers: Tuple[Any, Any]
    purifier_marker: Any
    layout: Any
    generation: int
    context: Dict[str, Any] = field(default_factory=dict)
    review: Optional[ReviewOutcome] = None


def _set_commands(command: AirconControlCommand) -> dict:
    return {k: v for k, v in command.model_dump().items() if v not in (None, "keep")}


# The only error texts the decision log keeps verbatim: the fixed messages _write raises itself.
KNOWN_ERRORS = frozenset({"Aircon command rejected", "Air purifier command rejected", "Air purifier state unavailable"})


def error_text(exc: Exception) -> str:
    """What the decision log may keep of an error: one of our fixed messages, otherwise the type only
    (any other text, e.g. an OSError's, may carry addresses or worse)."""
    text = str(exc)
    return text if type(exc) is RuntimeError and text in KNOWN_ERRORS else type(exc).__name__


def _dropped_fields(before: AirconControlCommand, after: AirconControlCommand) -> List[str]:
    return [k for k, v in before.model_dump().items() if v not in (None, "keep") and getattr(after, k) is None]


class RunResults(list[tuple[ClimateSpatialSnapshot, AIControlDecision]]):
    """Keep snapshot/decision pair unpacking compatible with existing callers."""

    def __init__(self):
        super().__init__()
        self.reports: list[dict] = []

    def add(self, snapshot, decision, written: WriteResult):
        self.append((snapshot, decision))
        self.reports.append(written.report())


class AutoAirconController:
    """Each aircon is decided and written independently, with its own anti-chattering interval."""

    def __init__(self, aggregator: ClimateAggregator, ai_engine: GeminiDecisionEngine,
                 safety_guard: SafetyGuard, echonet_client: EchonetClient | HomeAssistantClient,
                 review_engine: Optional[GeminiReviewEngine] = None):
        self.aggregator, self.ai_engine = aggregator, ai_engine
        self.review_engine = review_engine
        self.safety_guard = safety_guard if safety_guard is not None else SafetyGuard(
            min_change_interval_seconds=settings.min_change_interval_seconds)
        self.echonet_client = echonet_client
        self.last_change_times: Dict[str, datetime] = {}
        self.last_mode_change_times: Dict[str, datetime] = {}
        self.last_snapshot = None
        self.last_decision = None
        self.last_decisions: Dict[str, AIControlDecision] = {}
        self._last_control_snapshots: Dict[str, ClimateSpatialSnapshot] = {}
        self.auto_control_enabled: bool = True
        # Bumped on every stop/start, so a decision made before a stop is never written after it
        self.auto_control_generation: int = 0
        self._lock = asyncio.Lock()
        self.cache_generation = 0
        self.units = {}
        self.summary_review = None
        self.last_cycle = self.last_read_cycle = None
        self.cycle_minutes = settings.auto_tune_interval_minutes
        if isinstance(aggregator, ClimateAggregator):
            aggregator.on_read = self.remember_reads

    def remember_reads(self, aircons, snapshots=(), purifiers=None):
        now = datetime.now(JST)
        rooms = {aircon_key(s.aircon): s.human_zone_temp for s in snapshots}
        for ac in aircons:
            key = aircon_key(ac)
            row = self.units.setdefault(key, {})
            row.update(read_at=now, read_ok=not ac.stale, is_on=ac.is_on,
                       mode=ac.operation_mode if ac.mode_known else "unknown",
                       target=ac.target_temperature)
            if key in rooms:
                row["room_temp"] = rooms[key]
            elif row.get("room_temp") is None:
                row["room_temp"] = ac.internal_temperature
        if purifiers is not None:
            for d in self.aggregator.layout.devices:
                if d.type == "sharp_air_purifier":
                    fan = purifiers.get(d.id)
                    self.units.setdefault(d.id, {}).update(
                        read_at=now, read_ok=fan is not None and not fan.stale,
                        is_on=fan.is_on if fan else None, room_temp=fan.temperature if fan else None)

    def decision_error(self, key):
        self.units.setdefault(key, {}).update(decided_at=datetime.now(JST), outcome="error",
                                               message="判断に失敗しました", problem=True)

    def _is_ha(self) -> bool:
        return isinstance(self.echonet_client, HomeAssistantClient)

    def _device_ip(self, ip: Optional[str], default: str) -> Optional[str]:
        return ip if self._is_ha() else (ip or default)

    def _update_purifiers(self, ip, touched, **fields):
        if not isinstance(self.aggregator, ClimateAggregator):
            return
        ha = self._is_ha()
        for d in self.aggregator.layout.devices:
            if (d.type == "sharp_air_purifier" and (not ha or d.ip_address is not None)
                    and self._device_ip(d.ip_address, settings.sharp_air_purifier_ip) == ip):
                self.units.setdefault(d.id, {}).update(fields)
                if touched is not None:
                    touched.add(d.id)

    def _clear_healthy_purifiers(self, touched, snapshots=None, scoped=False):
        if not isinstance(self.aggregator, ClimateAggregator):
            return
        ips = ({self._device_ip(s.air_purifier.ip_address, settings.sharp_air_purifier_ip)
                for s in snapshots if s.air_purifier is not None}
               if scoped and snapshots is not None else None)
        for d in self.aggregator.layout.devices:
            if d.type != "sharp_air_purifier" or d.id in touched:
                continue
            if ips is not None and self._device_ip(d.ip_address, settings.sharp_air_purifier_ip) not in ips:
                continue
            row = self.units.get(d.id)
            if row and row.get("read_ok") is True:
                row["problem"] = False

    async def _snapshots(self):
        try:
            snapshots = await self.aggregator.collect_snapshots()
        except Exception:
            if isinstance(self.aggregator, ClimateAggregator):
                for d in self.aggregator.layout.devices:
                    if d.type == "sharp_aircon":
                        self.decision_error(d.id)
            raise
        self.remember_reads([s.aircon for s in snapshots], snapshots)
        return snapshots

    def set_auto_control(self, enabled: bool) -> bool:
        self.auto_control_enabled = enabled
        self.auto_control_generation += 1
        return self.auto_control_enabled

    @property
    def last_change_time(self) -> Optional[datetime]:
        """Most recent write to any device (kept for callers that predate multiple units)."""
        return max(self.last_change_times.values(), default=None)

    def record_change(self, key: str):
        self.last_change_times[key] = datetime.now(timezone.utc)

    def record_mode_change(self, key: str):
        self.last_mode_change_times[key] = datetime.now(timezone.utc)

    def _mode_recently_changed(self, key: str) -> bool:
        """True while the long stabilization buffer after a mode / power change is still running."""
        last = self.last_mode_change_times.get(key)
        now = datetime.now(timezone.utc)
        interval = self.safety_guard.min_mode_change_interval_seconds
        if is_sleep_time(now):
            interval = max(interval, settings.sleep_min_change_interval_seconds)
        return last is not None and (now - last).total_seconds() < interval

    def _recently_changed(self, key: str) -> bool:
        last = self.last_change_times.get(key)
        now = datetime.now(timezone.utc)
        interval = (settings.sleep_min_change_interval_seconds if is_sleep_time(now)
                    else self.safety_guard.min_change_interval_seconds)
        return last is not None and (now - last).total_seconds() < interval

    @staticmethod
    def _drop(decision: AIControlDecision, fields, reason: str):
        command = decision.commands
        if any(getattr(command, f) is not None for f in fields):
            for f in fields:
                setattr(command, f, None)
            decision.reasoning += f"。{reason}"
        if not any(v is not None for v in command.model_dump().values()):
            decision.should_change = False

    @classmethod
    def _keep_stopped_unit_quiet(cls, decision: AIControlDecision, snapshot: ClimateSpatialSnapshot):
        """A stopped unit that is not being started gets no settings (spec 4.3): they change nothing the
        family feels and were rewritten every cycle. A "no change" answer's filled-in fields are cleared
        without a note."""
        if snapshot.aircon.is_on or (decision.should_change and decision.commands.power == "on"):
            return
        fields = ("power", "mode", "target_temperature", "air_volume", "air_direction", "plasmacluster")
        if decision.should_change:
            cls._drop(decision, fields, "停止中のエアコンの設定は変えません")
        else:
            for f in fields:
                setattr(decision.commands, f, None)

    def review_mode(self, automatic=False, force=False, dry_run=False, user_feedback=None) -> bool:
        """Only the automatic loop is reviewed; any request made by a person (Web UI, MCP, Alexa, CLI) is
        applied as before (spec 5.1). `automatic` is set by start_loop alone, never inferred."""
        return (settings.review_enabled and automatic and not force and not dry_run and user_feedback is None)

    def review_status(self) -> dict:
        engine = self.review_engine
        return {"enabled": settings.review_enabled, "configured": bool(engine and engine.configured),
                "model": engine.model if engine else None,
                "remaining_today": engine.budget.remaining() if engine else None,
                "max_per_day": engine.budget.max_per_day if engine else None,
                "month_left_jpy": round(engine.budget.month_left_jpy()) if engine else None,
                "monthly_limit_jpy": engine.budget.monthly_limit_jpy if engine else None}

    async def run_all(self, force=False, dry_run=False, user_feedback=None,
                      automatic=False) -> RunResults:
        if self.review_mode(automatic, force, dry_run, user_feedback):
            return await self._run_all_reviewed()
        generation = self.auto_control_generation

        def still_ok():
            return self.auto_control_enabled and generation == self.auto_control_generation

        async with self._lock:
            snapshots = await self._snapshots()
            room = user_feedback.get("room") if isinstance(user_feedback, dict) else getattr(user_feedback, "room", None)
            snapshots = select_room_snapshots(snapshots, room)
            results, errors, touched = RunResults(), [], set()
            for snapshot in snapshots:
                key = aircon_key(snapshot.aircon)
                try:
                    decision, written = await self._run_unit(
                        snapshot, force, dry_run, user_feedback, still_ok if automatic else None, touched=touched)
                    results.add(snapshot, decision, written)
                except Exception as exc:  # one failing unit must not stop the others
                    logger.warning("エアコン %s の制御に失敗: %s", key, exc)
                    errors.append(exc)
                    if key not in touched:
                        self.decision_error(key)
                        touched.add(key)
            if not dry_run and not errors:
                self._clear_healthy_purifiers(touched, snapshots, scoped=bool(room))
            if results:
                self.last_snapshot, self.last_decision = results[0]
            if errors:
                raise errors[0]
            return results

    async def _run_all_reviewed(self) -> RunResults:
        """Propose under the lock, review outside it (manual control is never kept waiting), then take the
        lock again and write only if nobody changed the unit meanwhile (spec 5.5)."""
        pending, errors, touched = [], [], set()
        generation = self.auto_control_generation  # before anything is read: a stop from here on wins
        async with self._lock:
            snapshots = await self._snapshots()
            for snapshot in snapshots:
                key = aircon_key(snapshot.aircon)
                try:
                    pending.append(await self._propose(snapshot, generation))
                except Exception as exc:  # one failing unit must not stop the others
                    logger.warning("エアコン %s の提案に失敗: %s", key, exc)
                    errors.append(exc)
                    self.decision_error(key)
                    touched.add(key)
        for unit in pending:
            if unit.skip is None and not self._still_automatic(unit):
                unit.skip = "auto_off"  # stopped meanwhile: the result would be discarded, so do not pay for it
            if unit.skip is None:
                try:
                    unit.review = await self.review_engine.review(unit.context)
                except Exception as exc:  # an unexpected error is a failed review, never a write
                    logger.warning("エアコン %s のレビューで想定外のエラー: %s", unit.key, type(exc).__name__)
                    unit.review = ReviewOutcome(status="failed", error=type(exc).__name__)
        results = RunResults()
        async with self._lock:
            for unit in pending:
                try:
                    decision, written = await self._finish(unit, touched=touched)
                    results.add(unit.snapshot, decision, written)
                except Exception as exc:
                    logger.warning("エアコン %s の制御に失敗: %s", unit.key, exc)
                    errors.append(exc)
                    if unit.key not in touched:
                        self.decision_error(unit.key)
                        touched.add(unit.key)
            if not errors:
                self._clear_healthy_purifiers(touched)
            if results:
                self.last_snapshot, self.last_decision = results[0]
        if errors:
            raise errors[0]
        return results

    def _markers(self, key: str):
        """What a write made meanwhile by this process changes (service.control records its writes)."""
        return (self.last_change_times.get(key), self.last_mode_change_times.get(key))

    def _review_triggers(self, snapshot: ClimateSpatialSnapshot, key: str, proposal: AIControlDecision,
                         effective: AIControlDecision) -> List[str]:
        """Reasons to treat the proposal as uncertain, judged by code as well as by the model (spec 5.3).
        A unit that is off and stays off is not reviewed for the room's numbers alone (it would spend the
        daily budget every cycle while nobody is home)."""
        triggers = []
        if proposal.uncertain:
            triggers.append("一次判断が迷うと答えた")
        if not snapshot.aircon.is_on and not effective.should_change:
            return triggers
        di = snapshot.human_zone_di
        if math.isfinite(di) and di > 0 and not COMFORT_DI_LOW <= di <= COMFORT_DI_HIGH:
            triggers.append(f"居住域の不快指数 {di:.1f} が快適域（{COMFORT_DI_LOW:.0f}〜{COMFORT_DI_HIGH:.0f}）の外")
        previous = self._last_control_snapshots.get(key)
        if previous is not None:
            shift = snapshot.human_zone_temp - previous.human_zone_temp
            if math.isfinite(shift) and abs(shift) >= TEMP_SHIFT_FOR_REVIEW:
                triggers.append(f"前回の操作から居住域の温度が {shift:+.1f}℃ 動いた")
        return triggers

    async def _propose(self, snapshot: ClimateSpatialSnapshot, generation: int) -> _PendingUnit:
        key = aircon_key(snapshot.aircon)
        proposal = (await self.ai_engine.evaluate_climate(snapshot)).model_copy(deep=True)
        effective, forced = self._guard(proposal.model_copy(deep=True), snapshot, key, False)
        if not forced:
            # The season guard is a rule about the room, not about the proposal: a proposal that already says
            # "heat" (or "off") must not keep a cold room cooling when the review then fails or rejects.
            blank = AIControlDecision(should_change=False, commands=AirconControlCommand(),
                                      reasoning="", user_message_ja="", source="season_guard")
            guarded, forced = self._guard(blank, snapshot, key, False)
            if forced:
                effective = guarded
        triggers = self._review_triggers(snapshot, key, proposal, effective)
        if forced:
            skip = "season_forced"
        elif snapshot.aircon.stale:
            skip = "stale"
        elif self._recently_changed(key) or self._mode_recently_changed(key):
            skip = "waiting"
        elif not effective.should_change and not triggers:
            skip = "no_need"
        elif self.review_engine is None or not self.review_engine.configured:
            skip = "no_key"
        else:
            skip = None
        purifier = snapshot.air_purifier
        unit = _PendingUnit(snapshot, key, proposal, effective, triggers, skip, self._markers(key),
                            self.last_change_times.get(purifier_key(purifier)) if purifier else None,
                            self.aggregator.layout, generation)
        if skip is None:
            unit.context = self._review_context(unit)
        return unit

    def _review_context(self, unit: _PendingUnit) -> dict:
        snapshot, key = unit.snapshot, unit.key
        history = read_decisions(settings.decision_log_path, settings.review_history_records, key)
        now = ai_engine_module.current_time_jst()
        trend = None
        for record in history:  # newest first: the oldest record within 3 hours is the baseline
            room = record.get("room") or {}
            try:
                age = now - datetime.fromisoformat(record["ts"])
            except (KeyError, TypeError, ValueError):
                continue
            temp, di = room.get("temp"), room.get("di")
            if (timedelta(0) <= age <= timedelta(hours=3) and isinstance(temp, (int, float))
                    and math.isfinite(temp)):
                trend = {"since": record["ts"], "temp_change": round(snapshot.human_zone_temp - temp, 1),
                         "di_change": (round(snapshot.human_zone_di - di, 1)
                                       if isinstance(di, (int, float)) and math.isfinite(di) else None)}

        def minutes_since(value):
            return round((datetime.now(timezone.utc) - value).total_seconds() / 60) if value else None

        snapshot_data = asdict(snapshot)
        for ac in [snapshot_data["aircon"], *snapshot_data["aircons"]]:
            if not ac["mode_known"]:
                ac["operation_mode"] = "unknown"
        household = snapshot.household.model_dump() if snapshot.household else None
        if household:
            household.pop("notes", None)  # free text stays out of the reviewer's reasoning (spec 5.4)
        snapshot_data["household"] = household
        snapshot_data["outdoor_weather"] = asdict(snapshot.outdoor_weather) if snapshot.outdoor_weather else None
        guard = self.safety_guard
        notes = unit.effective.reasoning[len(unit.proposal.reasoning):] if unit.effective.reasoning.startswith(
            unit.proposal.reasoning) else ""
        return {
            "snapshot": snapshot_data, **time_context(), **season_context(snapshot),
            "proposal": {"source": unit.proposal.source, "should_change": unit.proposal.should_change,
                         "uncertain": unit.proposal.uncertain,
                         "commands": _set_commands(unit.proposal.commands) if unit.proposal.should_change else {},
                         "reasoning": unit.proposal.reasoning},
            "commands_after_safety": _set_commands(unit.effective.commands),
            "dropped_by_safety": _dropped_fields(unit.proposal.commands, unit.effective.commands)
            if unit.proposal.should_change else [],
            "safety_notes": [n for n in notes.split("。") if n.strip()],
            "triggers": unit.triggers,
            "history": [{k: r.get(k) for k in ("ts", "state", "room", "outdoor", "commands", "written")}
                        for r in history],
            "trend_3h": trend,
            "minutes_since_last_write": minutes_since(self.last_change_times.get(key)),
            "minutes_since_last_mode_change": minutes_since(self.last_mode_change_times.get(key)),
            "limits": {"cool_target_range": list(guard.cool_temp_range), "heat_target_range": list(guard.heat_temp_range),
                       "min_change_interval_seconds": guard.min_change_interval_seconds,
                       "min_mode_change_interval_seconds": guard.min_mode_change_interval_seconds},
        }

    def _still_automatic(self, unit: _PendingUnit) -> bool:
        return self.auto_control_enabled and self.auto_control_generation == unit.generation

    async def _device_unchanged(self, snapshot: ClimateSpatialSnapshot) -> bool:
        """Read the unit again right before writing: a remote control, the maker's app or another process
        may have changed it while the review was pending (spec 5.5). A failed read counts as changed."""
        before = snapshot.aircon
        try:
            now = await asyncio.to_thread(self.echonet_client.get_aircon_state,
                                          self._device_ip(before.ip_address, settings.sharp_aircon_ip))
        except Exception as exc:
            logger.info("書き込み前の状態の読み直しに失敗: %s", type(exc).__name__)
            return False
        fields = ("is_on", "operation_mode", "target_temperature", "air_volume")
        return all(getattr(now, f, None) == getattr(before, f) for f in fields)

    async def _finish(self, unit: _PendingUnit, touched=None) -> tuple[AIControlDecision, WriteResult]:
        """Build the final decision from the review, check it again, write it and log the whole path."""
        snapshot, key, review = unit.snapshot, unit.key, unit.review
        if unit.skip == "no_key":
            status, reason = "no_key", "no_key"
        elif unit.skip:
            status, reason = "skipped", unit.skip
        else:
            status, reason = review.status, (None if review.status == "ok" else review.status)
        decision = AIControlDecision(should_change=False, commands=AirconControlCommand(),
                                     reasoning="", user_message_ja="", source="review")
        if not self._still_automatic(unit):
            reason = "auto_off"
        elif self._markers(key) != unit.markers or self.aggregator.layout is not unit.layout:
            status, reason = "stale_state", "stale_state"
        elif unit.skip == "season_forced":
            # A safety rule, not a judgement: only the heating switch itself goes out without review.
            decision = unit.effective.model_copy(deep=True)
            for name in decision.commands.model_dump():
                if name not in FORCED_HEAT_FIELDS:
                    setattr(decision.commands, name, None)
            decision.source = "season_guard"
        elif review is not None and review.status == "ok" and review.verdict == "approve" \
                and not unit.proposal.should_change:
            reason = "approve_no_change"
            decision.reasoning, decision.user_message_ja = review.reasoning, MESSAGES["approve_no_change"]
        elif review is not None and review.status == "ok" and review.verdict in ("approve", "modify"):
            commands = (unit.proposal.commands if review.verdict == "approve" else review.commands).model_copy(deep=True)
            decision = AIControlDecision(
                should_change=any(v not in (None, "keep") for v in commands.model_dump().values()),
                commands=commands, reasoning=review.reasoning, user_message_ja=review.user_message_ja, source="review")
            decision, _ = self._guard(decision, snapshot, key, False)
            if not decision.should_change:
                reason = "guarded"
                decision.user_message_ja = MESSAGES["guarded"]
        elif review is not None and review.status == "ok":
            reason = "reject"
            decision.reasoning, decision.user_message_ja = review.reasoning, review.user_message_ja
        purifier = snapshot.air_purifier
        if purifier and self.last_change_times.get(purifier_key(purifier)) != unit.purifier_marker:
            # Another unit (or a person) changed the shared purifier meanwhile; leave it, but not the aircon.
            self._drop(decision, PURIFIER_FIELDS, "空気清浄機はこの間に操作されたため変更しません")
        if decision.should_change and not await self._device_unchanged(snapshot):
            status, reason = "stale_state", "stale_state"
            decision = AIControlDecision(should_change=False, commands=AirconControlCommand(),
                                         reasoning="", user_message_ja="", source="review")
        if decision.should_change and not self._still_automatic(unit):
            # set_auto_control does not take the lock: a stop during the read-back above must still win.
            reason = "auto_off"
            decision = AIControlDecision(should_change=False, commands=AirconControlCommand(),
                                         reasoning="", user_message_ja="", source="review")
        message = MESSAGES.get(reason) if reason else None
        if reason in ("stale_state", "auto_off"):
            decision.user_message_ja = message
        if message and not decision.user_message_ja:
            decision.user_message_ja = message
        if not decision.reasoning:
            decision.reasoning = message or decision.user_message_ja
        extra = {
            "proposal": {"source": unit.proposal.source, "should_change": unit.proposal.should_change,
                         "uncertain": unit.proposal.uncertain, "triggers": unit.triggers,
                         "commands": _set_commands(unit.proposal.commands) if unit.proposal.should_change else {},
                         "reasoning": unit.proposal.reasoning[:600]},
            "review": {"status": status, "skip_reason": unit.skip},
            "message_ja": decision.user_message_ja,
        }
        if review is not None:
            extra["review"].update(model=review.model, verdict=review.verdict, elapsed_ms=review.elapsed_ms,
                                   reasoning=(review.reasoning or "")[:600], error=review.error)
        written, skipped = WriteResult(), []
        if reason == "auto_off":
            written.dropped.update(dict.fromkeys(_set_commands(unit.effective.commands) or ["control"], STOPPED))
        try:
            await self._write(written, decision, snapshot, False, still_ok=lambda: self._still_automatic(unit),
                              skipped=skipped, touched=touched)
        except asyncio.CancelledError as exc:
            self._drop_cancelled(decision, written)
            if skipped:
                decision = self._interrupted(decision, written, skipped)
                extra["message_ja"] = decision.user_message_ja
            error = error_text(exc.__cause__) if exc.__cause__ is not None else None
            self._log_decision(snapshot, decision, key, False, False, None, written,
                               error=error, extra=extra, touched=touched)
            if exc.__cause__ is None:
                self.last_decisions[key] = decision
            raise
        except Exception as exc:
            self._log_decision(snapshot, decision, key, False, False, None, written, error=error_text(exc),
                               extra=extra, touched=touched)
            raise
        if skipped:  # stopped while writing: log what was really sent, not what was meant
            decision = self._interrupted(decision, written, skipped)
            extra["message_ja"] = decision.user_message_ja
        self._log_decision(snapshot, decision, key, False, False, None, written, extra=extra, touched=touched)
        self.last_decisions[key] = decision
        return decision, written

    @staticmethod
    def _drop_cancelled(decision: AIControlDecision, written: WriteResult):
        """Items never sent because the caller was cancelled must not look sent."""
        for k, v in written.dropped.items():
            if v == CANCELLED and k in COMMAND_FIELDS:
                setattr(decision.commands, COMMAND_FIELDS[k], None)

    def _interrupted(self, decision: AIControlDecision, written: WriteResult, skipped) -> AIControlDecision:
        """Rewrite a decision cut short by stopping auto control so it shows only what was really sent."""
        if "aircon" in skipped:
            return AIControlDecision(should_change=False, commands=AirconControlCommand(),
                                     reasoning=MESSAGES["auto_off"], user_message_ja=MESSAGES["auto_off"],
                                     source=decision.source)
        if "partial" in skipped:
            dropped_keys = [k for k, v in written.dropped.items() if v in (STOPPED, CANCELLED)]
            for k in dropped_keys:
                if k in COMMAND_FIELDS:
                    setattr(decision.commands, COMMAND_FIELDS[k], None)
            applied_text = "・".join(FIELD_LABELS.get(k, k) for k in written.applied)
            dropped_text = "・".join(FIELD_LABELS.get(k, k) for k in dropped_keys)
            decision.user_message_ja = f"自動運転が止められたため途中で中断しました（適用済み: {applied_text}）"
            decision.reasoning = f"{decision.user_message_ja}。未送信の項目（{dropped_text}）は変更していません"
            return decision
        self._drop(decision, PURIFIER_FIELDS, "自動運転が止められたため空気清浄機は変更しません")
        decision.user_message_ja += "（自動運転が止められたため、空気清浄機は変更していません）"
        return decision

    async def run_once(self, force=False, dry_run=False, user_feedback=None,
                       automatic=False) -> Tuple[ClimateSpatialSnapshot, AIControlDecision]:
        """Run every unit; return the first unit's result (single-aircon compatible)."""
        return (await self.run_all(force=force, dry_run=dry_run, user_feedback=user_feedback,
                                   automatic=automatic))[0]

    async def _run_unit(self, snapshot: ClimateSpatialSnapshot, force: bool, dry_run: bool, user_feedback=None, still_ok=None, touched=None) -> tuple[AIControlDecision, WriteResult]:
        key = aircon_key(snapshot.aircon)
        decision = await self.ai_engine.evaluate_climate(snapshot, **({"user_preference": user_feedback} if user_feedback is not None else {}))
        decision = decision.model_copy(deep=True)
        decision, _ = self._guard(decision, snapshot, key, force, user_feedback)
        written, skipped = WriteResult(), []
        try:
            await self._write(written, decision, snapshot, dry_run, still_ok, skipped=skipped, touched=touched)
        except asyncio.CancelledError as exc:
            self._drop_cancelled(decision, written)
            if skipped:
                decision = self._interrupted(decision, written, skipped)
            error = error_text(exc.__cause__) if exc.__cause__ is not None else None
            self._log_decision(snapshot, decision, key, force, dry_run, user_feedback, written,
                               error=error, touched=touched)
            if exc.__cause__ is None:
                self.last_decisions[key] = decision
            raise
        except Exception as exc:
            self._log_decision(snapshot, decision, key, force, dry_run, user_feedback, written, error=error_text(exc), touched=touched)
            raise
        if skipped:
            decision = self._interrupted(decision, written, skipped)
        self._log_decision(snapshot, decision, key, force, dry_run, user_feedback, written, touched=touched)
        self.last_decisions[key] = decision
        return decision, written

    def _guard(self, decision: AIControlDecision, snapshot: ClimateSpatialSnapshot, key: str, force: bool,
               user_feedback=None) -> Tuple[AIControlDecision, bool]:
        """Every safety check. Returns the checked decision and whether the season guard itself switched
        the unit to heating."""
        forced_heat = self._apply_season_guard(decision, snapshot, user_feedback, key, force)
        if decision.commands.plasmacluster == "keep":
            decision.commands.plasmacluster = None
        self._keep_stopped_unit_quiet(decision, snapshot)
        if decision.commands.air_direction == "upper":
            decision.commands.air_direction = "horizontal"
        # The aircon's own history gates this decision; a shared purifier is gated by its own history below,
        # so a purifier change made for another unit never blocks this aircon.
        # Bounds/validation from SafetyGuard; the anti-chattering interval is applied here per device, so an
        # aircon waiting out its interval does not also hold back the purifier (and vice versa).
        decision = self.safety_guard.filter_decision(decision, snapshot.aircon, None, force)
        aircon_fields = ("power", "mode", "target_temperature", "air_volume", "air_direction", "plasmacluster")
        if not force and self._recently_changed(key):
            self._drop(decision, aircon_fields, "チャタリング防止インターバル待機中")
        if not force and self._mode_recently_changed(key):
            # A setting that came with a mode switch belongs to that mode; drop it together with the mode.
            fields = (("mode", "power", "target_temperature", "air_volume", "air_direction")
                      if decision.commands.mode is not None else ("mode", "power"))
            self._drop(decision, fields, "運転モード/電源の切り替え待機中（安定化バッファ）")
        if snapshot.aircon.stale:
            self._drop(decision, aircon_fields, "エアコンの最新状態を取得できないため操作しません")
        self._keep_stopped_unit_quiet(decision, snapshot)  # again: a held start leaves its settings behind
        purifier = snapshot.air_purifier
        if purifier is None:
            self._drop(decision, PURIFIER_FIELDS, "空気清浄機がないため変更しません")
        room = user_feedback.get("room") if isinstance(user_feedback, dict) else getattr(user_feedback, "room", None)
        if room and purifier:
            devices = self.aggregator.layout.devices
            ac = next((d for d in devices if d.id == snapshot.aircon.device_id), None)
            ha = self._is_ha()
            local = [d for d in devices if d.type == "sharp_air_purifier"
                     and ac and ac.zone and d.zone == ac.zone
                     and (not ha or d.ip_address is not None)
                     and self._device_ip(d.ip_address, settings.sharp_air_purifier_ip)
                         == self._device_ip(purifier.ip_address, settings.sharp_air_purifier_ip)]
            if not local:
                self._drop(decision, ("air_purifier_airflow", "purifier_humidification", "purifier_mode"),
                           "指定位置に属さない空気清浄機は操作しません")
        if purifier and purifier.stale:
            self._drop(decision, ("air_purifier_airflow", "purifier_humidification", "purifier_mode"), "空気清浄機の最新状態を取得できないため操作しません")
        elif purifier and not force and self._recently_changed(purifier_key(purifier)):
            self._drop(decision, ("air_purifier_airflow", "purifier_humidification", "purifier_mode"), "空気清浄機はチャタリング防止インターバル待機中")
        previous = self._last_control_snapshots.get(key)
        if previous is not None and not force:
            stable = (abs(snapshot.human_zone_temp - previous.human_zone_temp) <= self.safety_guard.deadband_temp
                      and abs(snapshot.human_zone_di - previous.human_zone_di) <= 0.8)
            # Inside the deadband, suppress minor tweaks (not mode/power, which have their own guard,
            # nor purifier/plasmacluster). Explicit user feedback is always honoured.
            # A setting that comes with a mode switch belongs to the new mode and is never a minor tweak.
            if stable and user_feedback is None and decision.commands.mode not in ("cool", "heat"):
                minor = ("target_temperature",)
                if any(getattr(decision.commands, f) is not None for f in minor):
                    self._drop(decision, minor, "居住域の温度・DI変化がデッドバンド内のため現状維持")
        if decision.commands.target_temperature is not None and math.isfinite(decision.commands.target_temperature):
            mode = decision.commands.mode or snapshot.aircon.operation_mode
            bounds = self.safety_guard.heat_temp_range if mode == "heat" else self.safety_guard.cool_temp_range
            target = decision.commands.target_temperature
            current = snapshot.aircon.target_temperature
            lower, upper = math.ceil(bounds[0]), math.floor(bounds[1])
            if decision.commands.mode in ("cool", "heat"):
                # A switch to cool/heat carries an absolute setting for the new mode.
                integer = max(lower, min(upper, math.floor(target + 0.5)))  # 四捨五入
            elif current is None or not math.isfinite(current):
                integer = None  # SafetyGuard already refuses this; never write blind
            elif not bounds[0] <= current <= bounds[1]:
                # Back into the safe range, by at most 1℃ when that is enough.
                lo, hi = max(lower, math.ceil(current - 1)), min(upper, math.floor(current + 1))
                integer = (min(max(math.floor(target + 0.5), lo), hi) if lo <= hi
                           else lower if current < bounds[0] else upper)
            else:
                # The one integer within 1℃ in the asked direction, unless staying is as close to the target.
                step = math.floor(current) + 1 if target > current else math.ceil(current) - 1
                integer = (step if target != current and lower <= step <= upper
                           and abs(target - step) < abs(target - current) - 1e-9 else None)
            if integer is None:
                self._drop(decision, ("target_temperature",), "指定方向に変更できる整数温度がありません")
            decision.commands.target_temperature = integer
        return decision, forced_heat and decision.commands.mode == "heat"

    async def send_commands(self, result, command, aircon, purifier, still_ok=None, skipped=None, baseline=None, touched=None):
        client = self.echonet_client
        ha = self._is_ha()
        if ha and (command.purifier_humidification or command.purifier_mode):
            raise ValueError("HA 経由では加湿とモードの切り替えはできません")
        ac = dict(power=command.power, mode=command.mode, temp=command.target_temperature,
                  volume=command.air_volume, direction=command.air_direction)
        if command.plasmacluster and command.plasmacluster != "keep":
            ac["plasmacluster"] = command.plasmacluster
        fan = dict(volume=command.air_purifier_airflow)
        if command.purifier_humidification:
            fan["humidification"] = command.purifier_humidification
        if command.purifier_mode:
            fan["mode"] = command.purifier_mode
        if any(fan.values()) and not purifier:
            raise RuntimeError("空気清浄機の状態がありません")
        for device, values, prefix in ((aircon, ac, ""), (purifier, fan, "purifier.")):
            fields = [k for k, v in values.items() if v is not None]
            if not fields:
                continue
            if result.failed or result.unknown:
                result.dropped.update({prefix + k: PREVIOUS for k in fields})
                continue
            stopped = still_ok is not None and not still_ok()
            if prefix:
                method = client.set_air_purifier_state
                key = purifier_key(device)
                ip = self._device_ip(device.ip_address, settings.sharp_air_purifier_ip)
            else:
                method = client.set_aircon_state
                key = aircon_key(device)
                ip = self._device_ip(device.ip_address, settings.sharp_aircon_ip)
            if ha:
                stop_confirm = threading.Event()
                values.update(still_ok=still_ok, stop_confirm=stop_confirm)
            cancellation = None
            if stopped:
                part = WriteResult(dropped=dict.fromkeys(fields, STOPPED))
            else:
                # A cancelled await cannot stop a worker thread. Keep the lock until
                # its outcome is accounted for, even if cancellation is repeated.
                # A Task wrapping to_thread would itself be cancelled by asyncio.run at shutdown.
                call = functools.partial(contextvars.copy_context().run, method, ip, **values)
                worker = asyncio.get_running_loop().run_in_executor(None, call)
                try:
                    while not worker.done():
                        try:
                            await asyncio.shield(worker)
                        except asyncio.CancelledError as exc:
                            cancellation = exc
                            if ha:
                                stop_confirm.set()
                            if not prefix:
                                result.dropped.update({"purifier." + k: CANCELLED
                                                       for k, v in fan.items() if v is not None})
                    part = worker.result()
                except Exception as exc:
                    result.failed.extend(prefix + k for k in fields)
                    if prefix:
                        self._update_purifiers(ip, touched, decided_at=datetime.now(JST), outcome="error", problem=True)
                    if cancellation is not None:
                        raise cancellation from exc
                    raise
            result.merge(part, prefix)
            if skipped is not None and STOPPED in part.dropped.values():
                label = ("purifier" if prefix else "partial") if (result.applied or result.unknown) else "aircon"
                if label not in skipped:
                    skipped.append(label)
            if prefix:
                report = part.report()
                self._update_purifiers(ip, touched, decided_at=datetime.now(JST),
                                       outcome=report["outcome"], problem=report["problem"])
            if part.applied or part.unknown:
                self.record_change(key)
                if not prefix:
                    if {"mode", "power"}.intersection(part.applied + part.unknown):
                        self.record_mode_change(key)
                    if baseline is not None:
                        self._last_control_snapshots[key] = baseline
                self.cache_generation += 1
                if isinstance(self.aggregator, ClimateAggregator):
                    self.aggregator.invalidate(key, ip)
            if cancellation is not None:
                raise cancellation
            if part.failed and not ha and baseline is not None:
                raise RuntimeError("Air purifier command rejected" if prefix else "Aircon command rejected")

    async def _write(self, result, decision, snapshot, dry_run, still_ok=None, skipped=None, touched=None):
        if decision.should_change and not dry_run:
            await self.send_commands(result, decision.commands, snapshot.aircon, snapshot.air_purifier,
                                     still_ok, skipped, snapshot, touched=touched)

    def _apply_season_guard(self, decision: AIControlDecision, snapshot: ClimateSpatialSnapshot,
                            user_feedback, key: str, force: bool):
        """In the cold season never start cooling/drying, and bring a unit left cooling back to heating."""
        command, aircon = decision.commands, snapshot.aircon
        # Gemini must answer every field and may say "keep"; treat it as "no change" before judging.
        for field in ("power", "mode", "air_volume", "air_direction", "plasmacluster", "air_purifier_airflow"):
            if getattr(command, field) == "keep":
                setattr(command, field, None)
        if command.power == "off":
            # The schema makes Gemini fill every field; sent with "off" they would only rewrite the unit's
            # remembered mode and setting (and could slip past the rules below).
            command.mode = command.target_temperature = command.air_volume = command.air_direction = None
        if not is_cold_season(snapshot):
            return False
        forced = False
        if aircon.is_on and command.mode == aircon.operation_mode:
            command.mode = None  # repeating the present mode is not a switch
        cooling_now = aircon.operation_mode in ("cool", "dry")
        rejected = command.mode in ("cool", "dry")
        if rejected:
            command.mode = None
            # The setting and airflow were chosen for the rejected mode.
            command.target_temperature = command.air_volume = command.air_direction = None
            decision.reasoning += "。寒い季節のため冷房・除湿への切り替えは行いません"
        start_rejected = (command.power == "on" and not aircon.is_on and command.mode is None
                          and (rejected or cooling_now or not aircon.mode_known))
        if start_rejected:
            # Would start the unit in its last cooling/drying mode; nothing else may be sent to it either.
            command.power = command.target_temperature = command.air_volume = command.air_direction = None
            decision.reasoning += "。寒い季節のため冷房・除湿での起動は行いません"
        current = aircon.target_temperature
        if (cooling_now and command.mode is None and command.target_temperature is not None
                and current is not None and command.target_temperature < current):
            command.target_temperature = None  # never strengthen cooling in the cold season
            decision.reasoning += "。寒い季節のため冷房の設定温度は下げません"
        feedback = (user_feedback if isinstance(user_feedback, dict)
                    else user_feedback.model_dump() if user_feedback is not None else {})
        feeling, comment = feedback.get("feeling"), feedback.get("comment") or ""
        explicit = feeling not in (None, "clear")
        lowered = comment.lower()
        feels_warm = feeling in ("hot", "humid") or (not explicit and (
            any(w in comment for w in ("暑い", "蒸し暑")) or any(w in lowered for w in ("hot", "humid"))))
        feels_cold = not feels_warm and (
            feeling == "cold" or (not explicit and ("寒い" in comment or "cold" in lowered)))
        coolest = coolest_occupied_temp(snapshot)
        warm_room = coolest is not None and coolest >= settings.winter_heat_below_temp
        t = snapshot.human_zone_temp
        # The warm-room rule and the switch back to heating read the room the same way, so they never
        # disagree (a ceiling-skewed human_zone_temp could call a warm room cold).
        room_cold = math.isfinite(t) and 0 < t < settings.winter_heat_below_temp and not (feels_warm or warm_room)
        # Starting (or switching to) heating in a room that is already warm is never wanted: the first
        # stage tended to "get ahead of the evening chill" at 24-25 degrees (spec 4.3). Applies to forced
        # tuning too; a person who wants heat says so ("寒い") or uses the direct control.
        heat_after = command.mode == "heat" or (command.mode is None and aircon.operation_mode == "heat")
        starts_heat = heat_after and command.power != "off" and (
            (not aircon.is_on and command.power == "on") or (aircon.is_on and command.mode == "heat"))
        if starts_heat and (feels_warm or (warm_room and not feels_cold)):
            command.power = command.mode = command.target_temperature = None
            command.air_volume = command.air_direction = None
            if not aircon.is_on:
                command.plasmacluster = None
            if decision.should_change:
                reason = "暑いとの申告がある" if feels_warm else f"居住域が{coolest:.1f}℃と暖かい"
                decision.reasoning += f"。{reason}ため、暖房は入れません"
                message = ("暑いとのことなので、暖房は入れません" if feels_warm
                           else "部屋が十分暖かいため、暖房は入れません")
                others = any(v not in (None, "keep") for v in command.model_dump().values())
                decision.user_message_ja = (f"{decision.user_message_ja}（{message}）" if others else message)
        if (aircon.is_on and not aircon.stale and command.power != "off" and command.mode is None
                and cooling_now and (feels_cold or room_cold)
                and (force or not (self._mode_recently_changed(key) or self._recently_changed(key)))):
            low, high = self.safety_guard.heat_temp_range
            target = settings.winter_heat_target_temp + (1 if feels_cold else 0)
            command.mode, command.target_temperature = "heat", max(math.ceil(low), min(math.floor(high), target))
            if not decision.should_change:
                command.air_volume = None  # a "no change" answer's filled-in fields carry no intent
            if aircon.air_direction is not None:
                baby = snapshot.household is not None and snapshot.household.has_baby
                command.air_direction = "horizontal" if baby else "lower"
            message = f"寒い季節に冷房・除湿で運転していたため、暖房{command.target_temperature}℃へ切り替えます"
            decision.reasoning += f"。{message}"
            decision.user_message_ja = message
            decision.should_change = True
            forced = True
        elif start_rejected:
            decision.user_message_ja = "寒い季節のため冷房・除湿では起動しません"
        elif rejected and command.power != "off":
            decision.user_message_ja = "寒い季節のため冷房・除湿には切り替えず、現在の運転を続けます"
        # Never turn a "no change" answer into a write; only drop what is left empty.
        decision.should_change = decision.should_change and any(
            v is not None for v in command.model_dump().values())
        return forced

    def _log_decision(self, snapshot: ClimateSpatialSnapshot, decision: AIControlDecision, key: str,
                      force: bool, dry_run: bool, user_feedback, written: WriteResult, error: Optional[str] = None,
                      extra: Optional[dict] = None, touched=None):
        """Append one JSON line per decision so mode choices can be reviewed later."""
        report = written.report()
        if error and not (written.applied or written.failed or written.unknown):
            report.update(outcome="error", problem=True)
        self.units.setdefault(key, {}).update(
            decided_at=datetime.now(JST), outcome=report["outcome"],
            problem=report["problem"] or snapshot.aircon.stale,
            message=(decision.user_message_ja or decision.reasoning)[:200])
        if touched is not None:
            touched.add(key)
        extra = {**(extra or {}), **report}
        path = settings.decision_log_path
        if not path:
            return
        try:  # a logging failure must never stop control (nor hide the original error)
            self._append_decision(Path(path), snapshot, decision, key, force, dry_run, user_feedback, report["written"], error,
                                  extra)
        except Exception as exc:
            logger.warning("判断ログを書けませんでした: %s", exc)

    @staticmethod
    def _append_decision(file: Path, snapshot, decision, key, force, dry_run, user_feedback, written, error,
                         extra=None):
        def num(value):
            return round(value, 1) if isinstance(value, (int, float)) and math.isfinite(value) else None

        aircon, weather = snapshot.aircon, snapshot.outdoor_weather
        feedback = (user_feedback if isinstance(user_feedback, dict)
                    else user_feedback.model_dump() if user_feedback is not None else {})
        record = {
            "ts": datetime.now(JST).isoformat(timespec="seconds"), "device": key, "zone": snapshot.zone,
            "season": "cold" if is_cold_season(snapshot) else "warm", "source": decision.source,
            "force": force, "dry_run": dry_run, "feeling": feedback.get("feeling"),
            "state": {"is_on": aircon.is_on, "mode": aircon.operation_mode if aircon.mode_known else "unknown",
                      "target": num(aircon.target_temperature), "volume": aircon.air_volume, "stale": aircon.stale},
            "room": {"temp": num(snapshot.human_zone_temp), "humidity": num(snapshot.human_zone_humidity),
                     "di": num(snapshot.human_zone_di)},
            "outdoor": {"temp": num(weather.temperature if weather else snapshot.outdoor_temperature),
                        "max": num(weather.temp_max) if weather else None,
                        "min": num(weather.temp_min) if weather else None},
            "should_change": decision.should_change,
            "commands": {k: v for k, v in decision.commands.model_dump().items() if v is not None},
            "written": written, "reasoning": decision.reasoning[:600],
        }
        if error:
            record["error"] = error[:300]
        if extra:
            record.update(extra)
        line = json.dumps(record, ensure_ascii=False, default=str, allow_nan=False)
        file.parent.mkdir(parents=True, exist_ok=True)
        if file.exists() and file.stat().st_size > settings.decision_log_max_bytes:
            file.replace(file.with_name(file.name + ".1"))
        with file.open("a", encoding="utf-8") as f:
            f.write(line + "\n")

    async def start_loop(self, interval_minutes=None, stop_event: Optional[asyncio.Event] = None):
        if interval_minutes is not None and (not math.isfinite(interval_minutes) or interval_minutes <= 0):
            raise ValueError("Interval must be positive")
        stop_event = stop_event if stop_event is not None else asyncio.Event()
        while not stop_event.is_set():
            try:
                if self.auto_control_enabled:
                    self.last_cycle = datetime.now(JST)
                    await self.run_all(automatic=True)
                else:
                    logger.info("リアルタイムAI制御は停止中です")
                    self.last_read_cycle = datetime.now(JST)
                    async with self._lock:
                        snapshots = await self.aggregator.collect_snapshots()
                        self.remember_reads([s.aircon for s in snapshots], snapshots)
                        for row in self.units.values():
                            if row.get("read_ok") is True:
                                row["problem"] = False
            except Exception:
                logger.exception("自動運転の実行に失敗しました。次回再試行します")
            if self.summary_review is not None:
                self.summary_review = self.review_status()
            wait_minutes = (settings.sleep_auto_tune_interval_minutes if is_sleep_time()
                            else settings.auto_tune_interval_minutes if interval_minutes is None
                            else interval_minutes)
            self.cycle_minutes = wait_minutes
            if not math.isfinite(wait_minutes) or wait_minutes <= 0:
                raise ValueError("Interval must be positive")
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=wait_minutes * 60)
            except asyncio.TimeoutError:
                pass
