"""Shared application operations for the HTTP and MCP interfaces."""
import math
import logging
import time
from pathlib import Path
from typing import Optional

from src.config import settings
from src.adapters.homeassistant.client import HomeAssistantClient
from src.core.write_result import WriteResult
from src.core.ai_engine import validate_commands
from src.core.scheduler import COMMAND_FIELDS, room_matches
from src.domain.aircon import AirconControlCommand, UserFeedback
from src.domain.layout import FloorMapLayout


logger = logging.getLogger(__name__)


def layout_path() -> Path:
    return settings.layout_file_path if settings.layout_file_path.exists() else settings.layout_example_path


def device_client(layout, mock_mode):
    from src.adapters.echonet.client import EchonetClient
    if mock_mode or settings.device_backend == "echonet":
        return EchonetClient(mock_mode=mock_mode)
    if settings.device_backend == "homeassistant":
        return HomeAssistantClient(layout, settings.ha_url, settings.ha_token)
    raise ValueError("DEVICE_BACKEND は echonet または homeassistant を指定してください")


def build_interface_controller(mock_mode=False):
    mock_mode = mock_mode or settings.mock_mode
    # Import lazily: importing CLI also configures stdout, which must stay clean for MCP.
    from src.adapters.switchbot.client import SwitchBotClient
    from src.core.aggregator import ClimateAggregator
    from src.core.ai_engine import GeminiDecisionEngine
    from src.core.review_engine import GeminiReviewEngine, log_review_setup
    from src.core.safety_guard import SafetyGuard
    from src.core.scheduler import AutoAirconController

    layout = FloorMapLayout.model_validate_json(layout_path().read_text(encoding="utf-8"))
    if not mock_mode and any(d.type == "switchbot_meter" for d in layout.devices):
        if not (settings.switchbot_token and settings.switchbot_secret):
            raise ValueError("SwitchBot認証情報が必要です。デモには --mock を指定してください")
    client = device_client(layout, mock_mode)
    log_review_setup(mock_mode)
    return AutoAirconController(
        ClimateAggregator(layout, client, SwitchBotClient(mock_mode=mock_mode)),
        GeminiDecisionEngine(mock_mode=mock_mode), SafetyGuard(), client,
        review_engine=GeminiReviewEngine(mock_mode=mock_mode),
    )


class InterfaceService:
    # The UI polls every 3 s; collecting each time would spend ~57,600 SwitchBot calls a day per open
    # browser (limit 10,000/day) and repeat device timeouts. Reuse a result (or failure) this long.
    STATUS_TTL_SECONDS = 60

    def __init__(self, controller):
        self.controller = controller
        self._status_cache = None  # (monotonic time, snapshot or exception, cache generation)

    def set_auto_control(self, enabled: bool) -> dict:
        return {"success": True, "auto_control_enabled": self.controller.set_auto_control(enabled)}

    def invalidate_status(self):
        self._status_cache = None

    async def status(self):
        async with self.controller._lock:
            cached = self._status_cache
            if (cached is None or cached[2] != self.controller.cache_generation
                    or time.monotonic() - cached[0] >= self.STATUS_TTL_SECONDS):
                try:
                    result = await self.controller.aggregator.collect_snapshot()
                except (RuntimeError, OSError) as exc:
                    result = exc
                self._status_cache = cached = (time.monotonic(), result, self.controller.cache_generation)
            if isinstance(cached[1], Exception):
                raise cached[1]
            self.controller.last_snapshot = cached[1]
            return {"snapshot": cached[1], "decision": self.controller.last_decision,
                    "decisions": dict(self.controller.last_decisions),
                    "auto_control_enabled": self.controller.auto_control_enabled}

    def _select_aircon(self, snapshot, device_id):
        """The unit addressed by device_id. It may be omitted only when the layout configures a single
        aircon (judged from the configuration, not from how many units happened to answer)."""
        configured = [d.id for d in self.controller.aggregator.layout.devices if d.type == "sharp_aircon"]
        units = snapshot.aircons or [snapshot.aircon]
        if device_id is None:
            if len(configured) > 1:
                raise ValueError("エアコンが複数あります。device_id で対象を指定してください: " + ", ".join(configured))
            unit = units[0]
        else:
            unit = next((u for u in units if device_id in (u.device_id, u.ip_address)), None)
            if unit is None:
                raise ValueError(f"エアコン {device_id} の状態を取得できません" if device_id in configured
                                 else f"エアコン {device_id} が見つかりません")
        if unit.stale:
            raise ValueError(f"エアコン {unit.device_id} の最新状態を取得できないため操作しません")
        return unit

    async def save_layout(self, layout: FloorMapLayout):
        floor = layout.floor
        if any(not math.isfinite(v) or v <= 0 for v in
               (floor.width_meters, floor.depth_meters, floor.grid_size)):
            raise ValueError("フロアサイズとグリッド間隔は正の有限値が必要です")
        for room in layout.rooms:
            if (any(not math.isfinite(v) for v in (room.x, room.y, room.width, room.depth))
                    or room.width <= 0 or room.depth <= 0
                    or not (0 <= room.x and 0 <= room.y
                            and room.x + room.width <= floor.width_meters
                            and room.y + room.depth <= floor.depth_meters)):
                raise ValueError("部屋の座標・サイズはフロアの範囲内に指定してください")
        loc = layout.location
        if (loc.latitude is None) != (loc.longitude is None):
            raise ValueError("緯度と経度は両方指定してください")
        if loc.latitude is not None and not (math.isfinite(loc.latitude) and math.isfinite(loc.longitude)
                                             and -90 <= loc.latitude <= 90 and -180 <= loc.longitude <= 180):
            raise ValueError("緯度・経度が範囲外です")
        ids = [item.id for item in [*layout.furniture, *layout.devices]]
        if len(set(ids)) != len(ids):
            raise ValueError("配置IDが重複しています")
        for item in [*layout.furniture, *layout.devices]:
            if not (math.isfinite(item.x) and math.isfinite(item.y)
                    and 0 <= item.x <= floor.width_meters and 0 <= item.y <= floor.depth_meters):
                raise ValueError("配置座標はフロアの範囲内に指定してください")
        for item in layout.furniture:
            if any(not math.isfinite(v) or v <= 0 for v in (item.width, item.depth)):
                raise ValueError("家具サイズは正の有限値が必要です")
        # HA のエンティティ ID は画面（認証のない UI の待受）から変えさせない。変えられると、VM の HA のトークンで
        # 任意のエンティティ（暖房器具のプラグなど）を操作させられる。変えるときは layout.json を直接直す。
        current_layout = self.controller.aggregator.layout
        if current_layout is None and layout_path().exists():
            current_layout = FloorMapLayout.model_validate_json(layout_path().read_text(encoding="utf-8"))
        current = {d.id: d.ha_entities for d in current_layout.devices} if current_layout else {}
        for item in layout.devices:
            stored = current.get(item.id)
            if item.ha_entities is None:
                item.ha_entities = stored
            elif item.ha_entities != stored:
                raise ValueError("HA のエンティティは画面から変更できません（layout.json を直接編集してください）")
        for item in layout.devices:
            if not math.isfinite(item.height_meters) or item.height_meters < 0:
                raise ValueError("設置高さが無効です")
            if item.blow_direction_deg is not None and not math.isfinite(item.blow_direction_deg):
                raise ValueError("吹き出し角度が無効です")
        async with self.controller._lock:
            client = getattr(self.controller, "echonet_client", None)
            if isinstance(client, HomeAssistantClient):
                table = client.build_table(layout)
            path = settings.layout_file_path
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".json.tmp")
            try:
                temporary.write_text(layout.model_dump_json(indent=2), encoding="utf-8")
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
            if isinstance(client, HomeAssistantClient):
                client.entities = table
                self.controller.aggregator._cache.clear()
            if hasattr(self.controller, "units"):
                self.controller.units.clear()
            self.controller.aggregator.layout = layout
            self.controller.last_snapshot = None
            self.invalidate_status()
        return layout

    async def control(self, command: AirconControlCommand, device_id: Optional[str] = None, room: Optional[str] = None):
        # Validate all fields before the first device write.
        command = command.model_copy(deep=True)
        validate_commands(command)
        for key, value in command.model_dump().items():
            if value == "keep":
                setattr(command, key, None)
        if command.air_direction == "upper":
            command.air_direction = "horizontal"
        target = command.target_temperature
        if target is not None and (not 18 <= target <= 30 or int(target) != target):
            raise ValueError("設定温度は18〜30℃の整数で指定してください")
        if not any(v is not None for v in command.model_dump().values()):
            raise ValueError("変更する設定を指定してください")
        async with self.controller._lock:
            ha = isinstance(self.controller.echonet_client, HomeAssistantClient)
            stop_only = ha and command.model_dump(exclude_none=True) == {"power": "off"}
            snapshot = None if stop_only else await self.controller.aggregator.collect_snapshot()
            if room:
                kind = "sharp_air_purifier" if any((command.air_purifier_airflow, command.purifier_humidification, command.purifier_mode)) else "sharp_aircon"
                devices = [d for d in self.controller.aggregator.layout.devices if d.type == kind]
                matches = [d for d in devices if room in (d.id, d.name)] or [
                    d for d in devices if room_matches(room, d.zone, d.name, d.id)]
                if len(matches) != 1:
                    raise ValueError(f"対象機器を一意に特定できません: {room}")
                device = matches[0]
                if kind == "sharp_aircon":
                    device_id = device.id
                else:
                    snapshots = await self.controller.aggregator.collect_snapshots()
                    snapshot = next((s for s in snapshots if s.air_purifier
                        and (not ha or device.ip_address is not None)
                        and (device.ip_address if ha else (device.ip_address or settings.sharp_air_purifier_ip)) ==
                            (s.air_purifier.ip_address if ha else (s.air_purifier.ip_address or settings.sharp_air_purifier_ip))), None)
                    if snapshot is None:
                        raise ValueError(f"指定された部屋の機器の状態を取得できません: {room}")
            purifier_change = any((command.air_purifier_airflow, command.purifier_humidification, command.purifier_mode))
            if purifier_change and not snapshot.air_purifier:
                raise ValueError("空気清浄機が見つかりません")
            if purifier_change and snapshot.air_purifier.stale:
                raise ValueError("空気清浄機の最新状態を取得できないため操作しません")
            aircon = None
            if stop_only:
                devices = [d for d in self.controller.aggregator.layout.devices if d.type == "sharp_aircon"
                           and (device_id is None or device_id in (d.id, d.ip_address))]
                if len(devices) != 1:
                    raise ValueError("停止するエアコンを device_id で一意に指定してください")
                aircon = devices[0].model_copy(update={"device_id": devices[0].id})
            elif any(getattr(command, name) is not None for name in
                     ("power", "mode", "target_temperature", "air_volume", "air_direction", "plasmacluster")):
                aircon = self._select_aircon(snapshot, device_id)
                if ha and not aircon.is_on and command.mode and command.power is None:
                    raise ValueError("停止中です。起動するときは電源オンも指定してください")
                if not ha and command.air_direction and aircon.air_direction is None:
                    logger.info("エアコン %s は風向非対応のためスキップします", aircon.device_id)
                    command.air_direction = None
            result = WriteResult()
            try:
                await self.controller.send_commands(result, command, aircon,
                    snapshot.air_purifier if purifier_change else None)
            except Exception:
                if not result.applied:
                    raise
                logger.warning("エアコンの操作後に空気清浄機の操作に失敗しました")
            self.controller.last_snapshot = None
            self.invalidate_status()
        report = result.report()
        message = {"written": "設定を受け付けました", "partial": "一部の設定に失敗しました",
                   "failed": "設定に失敗しました", "unconfirmed": "状態の反映を確認できません",
                   "unknown": "設定が届いたか分かりません"}.get(report["outcome"], "変更はありません")
        return {**report, "success": not report["problem"], "message": message, "commands_applied": command,
                "device_id": aircon.device_id if aircon else None}

    async def tune(self, force=False, user_feedback=None, room=None):
        if user_feedback is not None:
            user_feedback = UserFeedback.model_validate(user_feedback).model_dump(exclude_unset=True)
        if room is not None:
            user_feedback = UserFeedback.model_validate({**(user_feedback or {}), "room": room}).model_dump(exclude_unset=True)
        room = (user_feedback or {}).get("room")
        try:
            results = await self.controller.run_all(force=force, **({"user_feedback": user_feedback} if user_feedback is not None else {}))
        finally:
            self.invalidate_status()
        reports = results.reports
        units = []
        for (s, d), report in zip(results, reports, strict=True):
            applied = {COMMAND_FIELDS[k] for k in report["applied"]}
            message = {"failed": "設定に失敗しました", "partial": "一部の設定に失敗しました",
                       "unknown": "設定が届いたか分かりません", "unconfirmed": "状態の反映を確認できません",
                       "skipped": "設定を見送りました", "interrupted": "設定を途中で中断しました",
                       "no_change": "設定を変更しませんでした" if d.should_change else d.user_message_ja
                       }.get(report["outcome"], d.user_message_ja)
            units.append({"device_id": s.aircon.device_id, "name": s.aircon.name, "zone": s.zone,
                          "executed": report["written"] is True, "result": report,
                          "reasoning": d.reasoning, "user_message": message, "commands_proposed": d.commands,
                          "commands_applied": d.commands.model_dump(include=applied) if applied else None})
        if not results:
            raise ValueError("診断対象の機器がありません")
        snapshot, decision = results[0]
        # Top-level fields describe the first unit for single-aircon clients; `units` covers all of them.
        return {"snapshot": snapshot, "decision": decision, "executed": any(u["executed"] for u in units),
                "reasoning": decision.reasoning, "problem": any(r["problem"] for r in reports),
                "result": reports[0], "commands_proposed": decision.commands,
                "user_message": (f"{room}: " if room else "") + (" / ".join(f'{u["name"] or u["device_id"]}: {u["user_message"]}' for u in units)
                if len(units) > 1 else units[0]["user_message"]),
                "commands_applied": units[0]["commands_applied"], "units": units}
