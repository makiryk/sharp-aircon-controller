"""Serialize collection, inference, safety checks and device writes."""
import asyncio
import json
import logging
import math
import re
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from src.config import settings
from src.core.aggregator import ClimateAggregator
from src.core.ai_engine import JST, GeminiDecisionEngine, is_sleep_time
from src.core.season import is_cold_season
from src.core.safety_guard import SafetyGuard
from src.adapters.echonet.client import EchonetClient
from src.domain.climate import AirconState, AirPurifierState, ClimateSpatialSnapshot
from src.domain.aircon import AIControlDecision

logger = logging.getLogger(__name__)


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


class AutoAirconController:
    """Each aircon is decided and written independently, with its own anti-chattering interval."""

    def __init__(self, aggregator: ClimateAggregator, ai_engine: GeminiDecisionEngine,
                 safety_guard: SafetyGuard, echonet_client: EchonetClient):
        self.aggregator, self.ai_engine = aggregator, ai_engine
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
        self._lock = asyncio.Lock()

    def set_auto_control(self, enabled: bool) -> bool:
        self.auto_control_enabled = enabled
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

    async def run_all(self, force=False, dry_run=False, user_feedback=None) -> List[Tuple[ClimateSpatialSnapshot, AIControlDecision]]:
        async with self._lock:
            snapshots = await self.aggregator.collect_snapshots()
            room = user_feedback.get("room") if isinstance(user_feedback, dict) else getattr(user_feedback, "room", None)
            snapshots = select_room_snapshots(snapshots, room)
            results, errors = [], []
            for snapshot in snapshots:
                try:
                    results.append((snapshot, await self._run_unit(snapshot, force, dry_run, user_feedback)))
                except Exception as exc:  # one failing unit must not stop the others
                    logger.warning("エアコン %s の制御に失敗: %s", aircon_key(snapshot.aircon), exc)
                    errors.append(exc)
            if results:
                self.last_snapshot, self.last_decision = results[0]
            if errors:
                raise errors[0]
            return results

    async def run_once(self, force=False, dry_run=False, user_feedback=None) -> Tuple[ClimateSpatialSnapshot, AIControlDecision]:
        """Run every unit; return the first unit's result (single-aircon compatible)."""
        return (await self.run_all(force=force, dry_run=dry_run, user_feedback=user_feedback))[0]

    async def _run_unit(self, snapshot: ClimateSpatialSnapshot, force: bool, dry_run: bool, user_feedback=None) -> AIControlDecision:
        key = aircon_key(snapshot.aircon)
        decision = await self.ai_engine.evaluate_climate(snapshot, **({"user_preference": user_feedback} if user_feedback is not None else {}))
        decision = decision.model_copy(deep=True)
        self._apply_season_guard(decision, snapshot, user_feedback, key, force)
        if decision.commands.plasmacluster == "keep":
            decision.commands.plasmacluster = None
        # B3 supports integer Celsius; round toward the present setting.
        target = decision.commands.target_temperature
        if target is not None and math.isfinite(target):
            current = snapshot.aircon.target_temperature
            decision.commands.target_temperature = (round(target) if current is None
                else math.floor(target) if target > current else math.ceil(target))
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
        purifier = snapshot.air_purifier
        room = user_feedback.get("room") if isinstance(user_feedback, dict) else getattr(user_feedback, "room", None)
        if room and purifier:
            devices = self.aggregator.layout.devices
            ac = next((d for d in devices if d.id == snapshot.aircon.device_id), None)
            local = [d for d in devices if d.type == "sharp_air_purifier"
                     and ac and ac.zone and d.zone == ac.zone
                     and (d.ip_address or settings.sharp_air_purifier_ip) == (purifier.ip_address or settings.sharp_air_purifier_ip)]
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
            decision.commands.target_temperature = max(math.ceil(bounds[0]), min(math.floor(bounds[1]),
                round(decision.commands.target_temperature)))
        written = False
        try:
            written = await self._write(decision, snapshot, key, dry_run)
        except Exception as exc:
            self._log_decision(snapshot, decision, key, force, dry_run, user_feedback, written, error=str(exc))
            raise
        self._log_decision(snapshot, decision, key, force, dry_run, user_feedback, written)
        self.last_decisions[key] = decision
        return decision

    async def _write(self, decision: AIControlDecision, snapshot: ClimateSpatialSnapshot, key: str, dry_run: bool) -> bool:
        written = False
        if decision.should_change and not dry_run:
            command = decision.commands
            airflow = command.air_purifier_airflow
            purifier_change = any((airflow, command.purifier_humidification, command.purifier_mode))
            if purifier_change and not snapshot.air_purifier:
                raise RuntimeError("Air purifier state unavailable")
            ac_values = dict(power=command.power, mode=command.mode, temp=command.target_temperature,
                             volume=command.air_volume, direction=command.air_direction)
            if command.plasmacluster and command.plasmacluster != "keep":
                ac_values["plasmacluster"] = command.plasmacluster
            if any(v is not None for v in ac_values.values()):
                ok = await asyncio.to_thread(self.echonet_client.set_aircon_state,
                    snapshot.aircon.ip_address or settings.sharp_aircon_ip, **ac_values)
                if not ok:
                    raise RuntimeError("Aircon command rejected")
                self.record_change(key)
                if command.mode is not None or command.power is not None:
                    self.record_mode_change(key)
                # Deadband baseline = conditions at the last successful write (not merely the last cycle).
                self._last_control_snapshots[key] = snapshot
                written = True
            if purifier_change:
                extras = {k: v for k, v in dict(humidification=command.purifier_humidification, mode=command.purifier_mode).items() if v is not None}
                ok = await asyncio.to_thread(self.echonet_client.set_air_purifier_state,
                    snapshot.air_purifier.ip_address or settings.sharp_air_purifier_ip, volume=airflow, **extras)
                if not ok:
                    raise RuntimeError("Air purifier command rejected")
                self.record_change(purifier_key(snapshot.air_purifier))
                written = True
        return written

    def _apply_season_guard(self, decision: AIControlDecision, snapshot: ClimateSpatialSnapshot,
                            user_feedback, key: str, force: bool):
        """In the cold season never start cooling/drying, and bring a unit left cooling back to heating."""
        command, aircon = decision.commands, snapshot.aircon
        # Gemini must answer every field and may say "keep"; treat it as "no change" before judging.
        for field in ("power", "mode", "air_volume", "air_direction"):
            if getattr(command, field) == "keep":
                setattr(command, field, None)
        if not is_cold_season(snapshot):
            return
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
                          and (rejected or cooling_now))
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
        feels_cold = feeling == "cold" or (not explicit and ("寒い" in comment or "cold" in comment.lower()))
        feels_warm = feeling in ("hot", "humid") or (not explicit and any(w in comment for w in ("暑", "蒸し")))
        t = snapshot.human_zone_temp
        room_cold = math.isfinite(t) and 0 < t < settings.winter_heat_below_temp and not feels_warm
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
        elif start_rejected:
            decision.user_message_ja = "寒い季節のため冷房・除湿では起動しません"
        elif rejected and command.power != "off":
            decision.user_message_ja = "寒い季節のため冷房・除湿には切り替えず、現在の運転を続けます"
        # Never turn a "no change" answer into a write; only drop what is left empty.
        decision.should_change = decision.should_change and any(
            v is not None for v in command.model_dump().values())

    def _log_decision(self, snapshot: ClimateSpatialSnapshot, decision: AIControlDecision, key: str,
                      force: bool, dry_run: bool, user_feedback, written: bool, error: Optional[str] = None):
        """Append one JSON line per decision so mode choices can be reviewed later."""
        path = settings.decision_log_path
        if not path:
            return
        try:  # a logging failure must never stop control (nor hide the original error)
            self._append_decision(Path(path), snapshot, decision, key, force, dry_run, user_feedback, written, error)
        except Exception as exc:
            logger.warning("判断ログを書けませんでした: %s", exc)

    @staticmethod
    def _append_decision(file: Path, snapshot, decision, key, force, dry_run, user_feedback, written, error):
        def num(value):
            return round(value, 1) if isinstance(value, (int, float)) and math.isfinite(value) else None

        aircon, weather = snapshot.aircon, snapshot.outdoor_weather
        feedback = (user_feedback if isinstance(user_feedback, dict)
                    else user_feedback.model_dump() if user_feedback is not None else {})
        record = {
            "ts": datetime.now(JST).isoformat(timespec="seconds"), "device": key, "zone": snapshot.zone,
            "season": "cold" if is_cold_season(snapshot) else "warm", "source": decision.source,
            "force": force, "dry_run": dry_run, "feeling": feedback.get("feeling"),
            "state": {"is_on": aircon.is_on, "mode": aircon.operation_mode, "target": num(aircon.target_temperature),
                      "volume": aircon.air_volume, "stale": aircon.stale},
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
                    await self.run_all()
                else:
                    logger.info("リアルタイムAI制御は停止中です")
            except Exception:
                logger.exception("自動運転の実行に失敗しました。次回再試行します")
            wait_minutes = (settings.sleep_auto_tune_interval_minutes if is_sleep_time()
                            else settings.auto_tune_interval_minutes if interval_minutes is None
                            else interval_minutes)
            if not math.isfinite(wait_minutes) or wait_minutes <= 0:
                raise ValueError("Interval must be positive")
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=wait_minutes * 60)
            except asyncio.TimeoutError:
                pass
