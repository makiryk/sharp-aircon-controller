"""Serialize collection, inference, safety checks and device writes."""
import asyncio
import logging
import math
from datetime import datetime, timezone
from typing import Optional, Tuple
from src.config import settings
from src.core.aggregator import ClimateAggregator
from src.core.ai_engine import GeminiDecisionEngine
from src.core.safety_guard import SafetyGuard
from src.adapters.echonet.client import EchonetClient
from src.domain.climate import ClimateSpatialSnapshot
from src.domain.aircon import AIControlDecision

logger = logging.getLogger(__name__)


class AutoAirconController:
    def __init__(self, aggregator: ClimateAggregator, ai_engine: GeminiDecisionEngine,
                 safety_guard: SafetyGuard, echonet_client: EchonetClient):
        self.aggregator, self.ai_engine = aggregator, ai_engine
        self.safety_guard, self.echonet_client = safety_guard, echonet_client
        self.last_change_time = None
        self.last_snapshot = None
        self.last_decision = None
        self._last_control_snapshot = None
        self._lock = asyncio.Lock()

    async def run_once(self, force=False, dry_run=False) -> Tuple[ClimateSpatialSnapshot, AIControlDecision]:
        async with self._lock:
            snapshot = await self.aggregator.collect_snapshot()
            decision = await self.ai_engine.evaluate_climate(snapshot)
            # B3 supports integer Celsius; round toward the present setting.
            target = decision.commands.target_temperature
            if target is not None and math.isfinite(target):
                current = snapshot.aircon.target_temperature
                decision.commands.target_temperature = (round(target) if current is None
                    else math.floor(target) if target > current else math.ceil(target))
            if decision.commands.air_direction == "upper":
                decision.commands.air_direction = "horizontal"
            decision = self.safety_guard.filter_decision(decision, snapshot.aircon, self.last_change_time, force)
            previous = self._last_control_snapshot
            if previous is not None and not force:
                stable = (abs(snapshot.human_zone_temp - previous.human_zone_temp) <= self.safety_guard.deadband_temp
                          and abs(snapshot.human_zone_di - previous.human_zone_di) <= 0.5)
                temperature_only = (decision.commands.target_temperature is not None and all(
                    value is None for key, value in decision.commands.model_dump().items()
                    if key != "target_temperature"))
                if stable and temperature_only:
                    decision.should_change = False
                    decision.reasoning += "。居住域の温度・DI変化がデッドバンド内のため現状維持"
            if decision.commands.target_temperature is not None:
                mode = decision.commands.mode or snapshot.aircon.operation_mode
                bounds = self.safety_guard.heat_temp_range if mode == "heat" else self.safety_guard.cool_temp_range
                decision.commands.target_temperature = max(math.ceil(bounds[0]), min(math.floor(bounds[1]),
                    round(decision.commands.target_temperature)))
            self.last_snapshot = snapshot
            if not dry_run:
                self._last_control_snapshot = snapshot
            if decision.should_change and not dry_run:
                command = decision.commands
                airflow = command.air_purifier_airflow
                if airflow and not snapshot.air_purifier:
                    raise RuntimeError("Air purifier state unavailable")
                ac_values = dict(power=command.power, mode=command.mode, temp=command.target_temperature,
                                 volume=command.air_volume, direction=command.air_direction)
                if any(v is not None for v in ac_values.values()):
                    ok = await asyncio.to_thread(self.echonet_client.set_aircon_state,
                        snapshot.aircon.ip_address or settings.sharp_aircon_ip, **ac_values)
                    if not ok:
                        raise RuntimeError("Aircon command rejected")
                    self.last_change_time = datetime.now(timezone.utc)
                if airflow:
                    ok = await asyncio.to_thread(self.echonet_client.set_air_purifier_state,
                        snapshot.air_purifier.ip_address or settings.sharp_air_purifier_ip, volume=airflow)
                    if not ok:
                        raise RuntimeError("Air purifier command rejected")
                    self.last_change_time = datetime.now(timezone.utc)
            self.last_decision = decision
            return snapshot, decision

    async def start_loop(self, interval_minutes=10, stop_event: Optional[asyncio.Event] = None):
        if not math.isfinite(interval_minutes) or interval_minutes <= 0:
            raise ValueError("Interval must be positive")
        stop_event = stop_event if stop_event is not None else asyncio.Event()
        while not stop_event.is_set():
            try:
                await self.run_once()
            except Exception:
                logger.exception("自動運転の実行に失敗しました。次回再試行します")
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval_minutes * 60)
            except asyncio.TimeoutError:
                pass
