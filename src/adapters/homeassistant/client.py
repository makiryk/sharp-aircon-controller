"""HA の状態とサービスを同期的に扱う。呼び出し側は asyncio.to_thread を使う。"""
import json
import logging
import math
import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from src.config import PROJECT_ROOT
from src.core.aggregator import ClimateAggregator
from src.core.write_result import PREVIOUS, STOPPED, WriteResult
from src.domain.climate import AirconState, AirPurifierState

logger = logging.getLogger(__name__)
MODES = {"auto": "auto", "heat": "heat", "cool": "cool", "dry": "dry", "fan": "fan_only"}
LEVELS = ("auto", "silent", "low", "med", "med", "high", "high", "high", "high")
FANS = {f"level_{i}": v for i, v in enumerate(LEVELS) if i}
PERCENT = {"low": 25, "med": 37.5, "high": 62.5}
DOMAINS = {"climate": "climate", "fan": "fan", "plasmacluster": "switch",
           "air_pollution": "binary_sensor", "illuminance": "binary_sensor",
           "outdoor_temperature": "sensor", "temperature": "sensor", "humidity": "sensor", "pm25": "sensor"}
READ_TIMEOUT = 5
CONFIRM_ATTEMPTS = 6


def number(value):
    try:
        if not isinstance(value, bool) and math.isfinite(float(value)):
            return float(value)
    except (TypeError, ValueError, OverflowError):
        pass
    raise ValueError("数値が不正です")


class HomeAssistantClient:
    def __init__(self, layout, url, token, *, transport=None, modes_path=None,
                 poll_interval=5, confirm_attempts=CONFIRM_ATTEMPTS, read_timeout=READ_TIMEOUT):
        url, token = (url or "").strip(), (token or "").strip()
        if not url or not token:
            raise ValueError("HA_URL と HA_TOKEN が必要です")
        self.entities = self.build_table(layout)
        self.read_timeout = max(READ_TIMEOUT, read_timeout)
        self.http = httpx.Client(base_url=url.rstrip("/") + "/api/", timeout=self.read_timeout, transport=transport,
                                 headers={"Authorization": f"Bearer {token}"})
        self.poll_interval = poll_interval
        self.confirm_attempts = confirm_attempts
        self.lock = threading.Lock()
        self.path = Path(modes_path or PROJECT_ROOT / "data/ha_last_modes.json")
        self.modes = {}
        try:
            saved = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                self.modes = {k: v for k, v in saved.items() if isinstance(v, str) and v in MODES}
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            logger.warning("停止前のモードを読み込めません")
        for entity in {v for row in self.entities.values() for v in row.values()}:
            try:
                data = self._get(entity)
            except (httpx.HTTPError, ValueError):
                logger.warning("HA の %s を起動時に確認できません", entity)
                continue
            if not data.get("last_reported"):
                raise ValueError(f"HA の {entity} に last_reported がありません")
            if entity.startswith("climate.") and data.get("state") in MODES.values():
                try:
                    self._timestamp(entity, data)
                except ValueError:
                    logger.warning("HA の %s の測定時刻を確認できません", entity)
                else:
                    self._remember(entity, "fan" if data["state"] == "fan_only" else data["state"])

    @staticmethod
    def build_table(layout):
        table, used = {}, set()
        for d in layout.devices:
            key = {"sharp_aircon": "climate", "sharp_air_purifier": "fan"}.get(d.type)
            if not key:
                continue
            ip, row = (d.ip_address or "").strip(), d.ha_entities or {}
            if not ip or ip != d.ip_address or ip in table:
                raise ValueError(f"{d.id} の IP が未設定または重複しています")
            if not row.get(key) or row[key] in used or {"climate", "fan"}.intersection(row) != {key}:
                raise ValueError(f"{d.id} の {key} が未設定または重複しています")
            for name, entity in row.items():
                if name not in DOMAINS or not re.fullmatch(DOMAINS[name] + r"\.[a-z0-9_]+", entity):
                    raise ValueError(f"{d.id} の HA エンティティが不正です")
            used.add(row[key])
            table[ip] = dict(row)
        return table

    def _row(self, ip, key):
        if key not in self.entities.get(ip, {}):
            raise ValueError(f"{ip} に対応する {key} がありません")
        return self.entities[ip]

    def discover_devices(self, timeout=2):
        raise NotImplementedError("HA 経由では機器を探索できません")

    @staticmethod
    def _auth(response):
        if response.status_code == 401:
            logger.warning("HA のトークンが無効です")

    def _get(self, entity, timeout=None):
        effective = self.read_timeout if timeout is None else max(READ_TIMEOUT, timeout)
        response = self.http.get("states/" + entity, timeout=effective)
        self._auth(response)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError("HA の応答が不正です")
        return data

    @staticmethod
    def _timestamp(entity, data):
        try:
            stamp = datetime.fromisoformat(str(data.get("last_reported")).replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"{entity} の測定時刻が不正です") from exc
        if stamp.tzinfo is None or not -timedelta(seconds=60) <= datetime.now(timezone.utc) - stamp < ClimateAggregator.MAX_AGE:
            raise ValueError(f"{entity} の測定時刻が範囲外です")
        return stamp

    def _read(self, entity, timeout=None):
        data = self._get(entity, timeout)
        return data.get("state"), data.get("attributes") or {}, self._timestamp(entity, data)

    def _aux(self, row, key, times=None):
        if key not in row:
            return None
        try:
            state, _, stamp = self._read(row[key])
            if DOMAINS[key] != "sensor":
                return {"on": True, "off": False}[state]
            value = number(state)
            if key == "humidity" and not 0 <= value <= 100:
                raise ValueError
            if times is not None:
                times.append(stamp)
            return value
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            logger.warning("HA の補助値 %s を取得できません", row[key])
            return None

    def _remember(self, entity, mode):
        with self.lock:
            if self.modes.get(entity) == mode:
                return
            self.modes[entity] = mode
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(self.modes), encoding="utf-8")
                tmp.replace(self.path)
            except OSError:
                logger.warning("停止前のモードを保存できません")

    def get_aircon_state(self, ip):
        row = self._row(ip, "climate")
        entity = row["climate"]
        state, attrs, stamp = self._read(entity)
        if state == "off":
            mode = self.modes.get(entity, "other")
        elif state in MODES.values():
            mode = "fan" if state == "fan_only" else state
            self._remember(entity, mode)
        else:
            raise ValueError("エアコンの状態が不明です")
        current = number(attrs.get("current_temperature"))
        try:
            target = number(attrs.get("temperature"))
        except ValueError:
            target = None
        return AirconState(state != "off", mode, target if target is not None and 0 <= target <= 50 else None,
                           FANS.get(attrs.get("fan_mode"), "auto"), None, current,
                           self._aux(row, "outdoor_temperature"), ip, mode_known=mode != "other",
                           plasmacluster=self._aux(row, "plasmacluster"), timestamp=stamp)

    def _fan(self, entity):
        state, attrs, stamp = self._read(entity)
        if state not in ("on", "off"):
            raise ValueError("空気清浄機の状態が不明です")
        return state, attrs, stamp

    def get_air_purifier_state(self, ip):
        row = self._row(ip, "fan")
        state, attrs, stamp = self._fan(row["fan"])
        level = 0
        if attrs.get("preset_mode") != "auto":
            try:
                value = number(attrs.get("percentage"))
                if 0 < value <= 100:
                    level = max(1, int(value / 12.5 + 0.5))
            except ValueError:
                pass
        times = []
        temp = self._aux(row, "temperature", times)
        humidity = self._aux(row, "humidity", times)
        return AirPurifierState(state == "on", LEVELS[level], temp, humidity,
            {True: "dirty", False: "clean"}.get(self._aux(row, "air_pollution")), ip,
            illuminance={True: "bright", False: "dark"}.get(self._aux(row, "illuminance")),
            pm25=self._aux(row, "pm25"), timestamp=min(times, default=stamp))

    def _post(self, service, body, still_ok):
        for attempt in range(2):
            if still_ok is not None and not still_ok():
                return "stopped"
            try:
                response = self.http.post("services/" + service, json=body)
                self._auth(response)
                if response.status_code == 200:
                    return "applied"
                return "failed" if 400 <= response.status_code < 500 else "unknown"
            except (httpx.ConnectError, httpx.ConnectTimeout):
                if attempt:
                    return "failed"
            except httpx.HTTPError:
                return "unknown"

    def _confirm(self, entity, expected, stop_confirm):
        for _ in range(self.confirm_attempts):
            if stop_confirm.wait(self.poll_interval):
                return None
            try:
                state, _, _ = self._read(entity, self.read_timeout)
                if stop_confirm.is_set():
                    return None
                if state == expected:
                    if entity.startswith("climate.") and state != "off":
                        self._remember(entity, "fan" if state == "fan_only" else state)
                    return True
            except (httpx.HTTPError, ValueError):
                pass
        if stop_confirm.is_set():
            return None
        logger.warning("HA の %s が要求した状態になったことを確認できません", entity)
        return False

    def _send(self, steps, result, still_ok, stop_confirm):
        confirm = None
        reason = None
        for fields, service, body, expected in steps:
            if reason is not None:
                result.dropped.update(dict.fromkeys(fields, reason))
                continue
            status = self._post(service, body, still_ok)
            if status == "stopped":
                reason = STOPPED
                result.dropped.update(dict.fromkeys(fields, reason))
                continue
            getattr(result, status).extend(fields)
            if expected and status in ("applied", "unknown"):
                confirm = (body["entity_id"], expected)
            if status != "applied":
                reason = PREVIOUS
        if confirm:
            result.confirmed = self._confirm(*confirm, stop_confirm or threading.Event())
        return result

    def set_aircon_state(self, ip, power=None, mode=None, temp=None, volume=None,
                         direction=None, plasmacluster=None, *, still_ok=None, stop_confirm=None):
        row = self._row(ip, "climate")
        entity = row["climate"]
        if (power not in (None, "on", "off") or plasmacluster not in (None, "on", "off")
                or mode is not None and mode not in MODES
                or volume is not None and volume not in LEVELS
                or direction not in (None, "auto", "horizontal", "upper", "lower")):
            raise ValueError("エアコンの設定値が不正です")
        if temp is not None and (type(temp) not in (int, float) or not 0 <= temp <= 50 or int(temp) != temp):
            raise ValueError("温度は0〜50℃の整数で指定してください")
        result, steps = WriteResult(), []
        if power == "off":
            for name, value in dict(mode=mode, temp=temp, volume=volume, direction=direction).items():
                if value is not None:
                    result.dropped[name] = "停止時は設定しません"
            steps.append((["power"], "climate/turn_off", dict(entity_id=entity), "off"))
        else:
            if mode or power:
                selected = mode or self.modes.get(entity)
                if not selected:
                    raise ValueError("停止前のモードが分からないため、モードを指定して起動してください")
                fields = [k for k, v in dict(power=power, mode=mode).items() if v]
                steps.append((fields, "climate/set_hvac_mode",
                              dict(entity_id=entity, hvac_mode=MODES[selected]), MODES[selected]))
            if temp is not None:
                steps.append((["temp"], "climate/set_temperature", dict(entity_id=entity, temperature=int(temp)), None))
            if volume:
                fan = "auto" if volume == "auto" else f"level_{LEVELS.index(volume)}"
                steps.append((["volume"], "climate/set_fan_mode", dict(entity_id=entity, fan_mode=fan), None))
            if direction:
                result.dropped["direction"] = "風向の変更には対応していません"
        if plasmacluster:
            if "plasmacluster" in row:
                steps.append((["plasmacluster"], "switch/turn_" + plasmacluster,
                              dict(entity_id=row["plasmacluster"]), None))
            else:
                result.dropped["plasmacluster"] = "エンティティが未設定です"
        return self._send(steps, result, still_ok, stop_confirm)

    def set_air_purifier_state(self, ip, volume=None, humidification=None, mode=None, *, still_ok=None, stop_confirm=None):
        entity = self._row(ip, "fan")["fan"]
        if humidification is not None or mode is not None:
            raise ValueError("HA 経由では加湿とモードの切り替えはできません")
        if volume is None:
            return WriteResult()
        if volume != "auto" and volume not in PERCENT:
            raise ValueError("空気清浄機の風量が不正です")
        try:
            state, _, _ = self._fan(entity)
        except (httpx.HTTPError, ValueError):
            logger.warning("空気清浄機の状態を確認できないため、風量を送信しません")
            return WriteResult(failed=["volume"])
        field = "preset_mode" if volume == "auto" else "percentage"
        service = "turn_on" if state == "off" else "set_" + field
        body = {"entity_id": entity, field: PERCENT.get(volume, "auto")}
        return self._send([(["volume"], "fan/" + service, body, "on" if state == "off" else None)],
                          WriteResult(), still_ok, stop_confirm)
