"""Validate and bound every command, including forced commands."""
import math
from datetime import datetime
from src.config import settings
from src.core.ai_engine import validate_commands
from src.domain.aircon import AIControlDecision
from src.domain.climate import AirconState


class SafetyGuard:
    def __init__(self, min_change_interval_seconds=None, cool_temp_range=(24.0, 28.5),
                 heat_temp_range=(19.0, 24.0), deadband_temp=None,
                 min_mode_change_interval_seconds=None):
        if min_change_interval_seconds is None:
            min_change_interval_seconds = settings.min_change_interval_seconds
        if deadband_temp is None:
            deadband_temp = settings.deadband_temp
        if min_mode_change_interval_seconds is None:
            min_mode_change_interval_seconds = settings.min_mode_change_interval_seconds
        if min_change_interval_seconds < 0 or deadband_temp < 0 or min_mode_change_interval_seconds < 0:
            raise ValueError("Invalid safety settings")
        for bounds in (cool_temp_range, heat_temp_range):
            if len(bounds) != 2 or not all(math.isfinite(v) for v in bounds) or bounds[0] > bounds[1]:
                raise ValueError("Invalid temperature range")
        self.min_change_interval_seconds = min_change_interval_seconds
        self.cool_temp_range, self.heat_temp_range = cool_temp_range, heat_temp_range
        self.deadband_temp = deadband_temp
        self.min_mode_change_interval_seconds = min_mode_change_interval_seconds

    def filter_decision(self, decision: AIControlDecision, current_aircon: AirconState,
                        last_change_time, force=False, last_mode_change_time=None) -> AIControlDecision:
        result = decision.model_copy(deep=True)
        try:
            validate_commands(result.commands)
        except ValueError:
            result.should_change = False
            result.reasoning += "。無効なコマンドを拒否しました"
            return result
        command = result.commands
        mode = command.mode if command.mode not in (None, "keep") else current_aircon.operation_mode
        target = command.target_temperature
        current = current_aircon.target_temperature
        if target is not None:
            bounds = self.heat_temp_range if mode == "heat" else self.cool_temp_range
            if not current_aircon.mode_known and command.mode in (None, "keep"):
                target = None
                result.reasoning += "。現在の運転モードが不明のため温度は変更しません"
            elif current is None:
                # No reference for a ±1℃ step (e.g. auto mode reports B3 as undefined). Only an explicit
                # switch to cool/heat may carry an absolute setting, clamped to the safe range.
                if command.mode in ("cool", "heat") and command.mode != current_aircon.operation_mode:
                    target = min(max(target, bounds[0]), bounds[1])
                    if target != command.target_temperature:
                        result.reasoning += "。設定温度を安全範囲に補正しました"
                else:
                    target = None
                    result.reasoning += "。現在の設定温度が不明（自動運転など）のため温度は変更しません"
            elif not math.isfinite(current):
                result.should_change = False
                result.reasoning += "。現在の設定温度が無効です"
                return result
            elif command.mode in ("cool", "heat") and command.mode != current_aircon.operation_mode:
                # The present setting belongs to the previous mode, so the ±1℃ step does not apply.
                target = min(max(target, bounds[0]), bounds[1])
                if target != command.target_temperature:
                    result.reasoning += "。設定温度を安全範囲に補正しました"
            else:
                target = min(max(target, bounds[0]), bounds[1])
                # Hard limits take priority when the current setting is already unsafe.
                target = min(max(min(max(target, current - 1), current + 1), bounds[0]), bounds[1])
                if target != command.target_temperature:
                    result.reasoning += "。設定温度を安全範囲・段階的変更に補正しました"
            command.target_temperature = target
        if current_aircon.air_direction is None and command.air_direction is not None:
            command.air_direction = None  # the unit does not support A4; sending it rejects the whole write
        for field, value in (("power", "on" if current_aircon.is_on else "off"),
                             ("mode", current_aircon.operation_mode),
                             ("air_volume", current_aircon.air_volume),
                             ("air_direction", current_aircon.air_direction)):
            if getattr(command, field) in (value, "keep"):
                setattr(command, field, None)
        if command.air_purifier_airflow == "keep":
            command.air_purifier_airflow = None
        # A setting that comes with a switch to cool/heat belongs to the new mode, so the deadband does not apply.
        if (not force and target is not None and current is not None and command.mode not in ("cool", "heat")
                and abs(target - current) <= self.deadband_temp):
            command.target_temperature = None
        if not any(v is not None for v in command.model_dump().values()):
            result.should_change = False
            result.reasoning += "。デッドバンド内または変更不要です"
        if not force and last_change_time is not None:
            elapsed = (datetime.now(last_change_time.tzinfo) - last_change_time).total_seconds()
            if elapsed < self.min_change_interval_seconds:
                result.should_change = False
                result.reasoning += "。チャタリング防止インターバル待機中"
        if not force and last_mode_change_time is not None and (
                command.mode is not None or command.power is not None):
            elapsed = (datetime.now(last_mode_change_time.tzinfo) - last_mode_change_time).total_seconds()
            if elapsed < self.min_mode_change_interval_seconds:
                if command.mode is not None:
                    # chosen for the mode that is now on hold
                    command.target_temperature = command.air_volume = command.air_direction = None
                command.mode = command.power = None
                result.reasoning += "。運転モード/電源の切り替え待機中（安定化バッファ）"
                if not any(v is not None for v in command.model_dump().values()):
                    result.should_change = False
        return result
