"""Merge live measurements with layout metadata; never reuse expired data."""
import asyncio
import logging
import math
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from statistics import mean
from typing import List
from src.adapters.weather.client import fetch_weather
from src.config import settings
from src.domain.climate import AirconState, ClimateSpatialSnapshot, SensorMetric, calculate_discomfort_index

logger = logging.getLogger(__name__)


class ClimateAggregator:
    MAX_AGE = timedelta(minutes=15)

    def __init__(self, layout, echonet_client, switchbot_client):
        self.layout = layout
        self.echonet_client = echonet_client
        self.switchbot_client = switchbot_client
        self._cache = {}
        self._humidity_estimate_warned = set()
        self.on_read = None

    def _ip(self, device, default):
        from src.adapters.homeassistant.client import HomeAssistantClient
        if isinstance(self.echonet_client, HomeAssistantClient):
            return device.ip_address
        return device.ip_address or default

    def invalidate(self, key, ip):
        from src.adapters.homeassistant.client import HomeAssistantClient
        ha = isinstance(self.echonet_client, HomeAssistantClient)
        for d in self.layout.devices:
            if d.id == key or (d.type == "sharp_air_purifier" and (not ha or d.ip_address is not None)
                               and self._ip(d, settings.sharp_air_purifier_ip) == ip):
                self._cache.pop(d.id, None)

    @staticmethod
    def _timestamp(value, now):
        if value is None:
            return now
        if isinstance(value, str):
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value

    async def _collect(self, device):
        try:
            if device.type == "sharp_aircon":
                value = await asyncio.to_thread(self.echonet_client.get_aircon_state,
                    self._ip(device, settings.sharp_aircon_ip))
                temp, humidity = value.internal_temperature, None
            elif device.type == "sharp_air_purifier":
                value = await asyncio.to_thread(self.echonet_client.get_air_purifier_state,
                    self._ip(device, settings.sharp_air_purifier_ip))
                temp, humidity = value.temperature, value.humidity
            elif device.type == "switchbot_meter":
                value = await asyncio.to_thread(self.switchbot_client.get_meter_status, device.device_id or device.id)
                temp, humidity = value["temperature"], value["humidity"]
            else:
                return None
            now = datetime.now(timezone.utc)
            timestamp = self._timestamp(value.get("timestamp") if isinstance(value, dict) else getattr(value, "timestamp", None), now)
            if now - timestamp >= self.MAX_AGE or timestamp > now + timedelta(seconds=60):
                raise ValueError("Stale or future measurement")
            for measurement in (temp, humidity):
                if measurement is not None and not math.isfinite(measurement):
                    raise ValueError("Non-finite measurement")
            if humidity is not None and not 0 <= humidity <= 100:
                raise ValueError("Humidity outside 0..100")
            result = (device, value, temp, humidity, timestamp)
            self._cache[device.id] = result
            return result
        except Exception as exc:
            now = datetime.now(timezone.utc)
            logger.warning("センサー %s を取得できません: %s", device.id, exc)
            cached = self._cache.get(device.id)
            if cached and now - cached[4] < self.MAX_AGE:
                value = cached[1]
                if device.type in ("sharp_aircon", "sharp_air_purifier"):
                    value = replace(value, stale=True)  # usable for display/sensing, never for control
                return (device, value, *cached[2:])
            return None

    async def _readings(self):
        readings = [r for r in await asyncio.gather(*(self._collect(d) for d in self.layout.devices)) if r]
        aircon_readings = {r[0].id: replace(r[1], device_id=r[0].id, name=r[0].name)
                           for r in readings if r[0].type == "sharp_aircon"}

        configured_aircons = [d for d in self.layout.devices if d.type == "sharp_aircon"]
        if not configured_aircons:
            raise RuntimeError("No aircon configured in layout")

        sensor_temps = [r[2] for r in readings if r[2] is not None]
        fallback_temp = mean(sensor_temps) if sensor_temps else 25.0

        aircons = []
        for d in configured_aircons:
            if d.id in aircon_readings:
                aircons.append(aircon_readings[d.id])
            else:
                logger.warning("Aircon %s unavailable; fallback to offline stale state", d.id)
                aircons.append(AirconState(
                    is_on=False,
                    operation_mode="auto",
                    target_temperature=None,
                    air_volume="auto",
                    air_direction=None,
                    internal_temperature=fallback_temp,
                    ip_address=d.ip_address,
                    device_id=d.id,
                    name=d.name,
                    stale=True,
                ))
        if self.on_read:
            purifiers = {r[0].id: r[1] for r in readings if r[0].type == "sharp_air_purifier"}
            self.on_read(aircons, purifiers=purifiers)
        return readings, aircons

    async def collect_snapshot(self) -> ClimateSpatialSnapshot:
        """Whole-home view (all sensors); `aircon` is the first unit, `aircons` lists every unit."""
        readings, aircons = await self._readings()
        weather = await self._outdoor_weather()
        return self._build(readings, aircons[0], aircons, zone=None, weather=weather)

    async def collect_snapshots(self) -> List[ClimateSpatialSnapshot]:
        """One snapshot per aircon, each built from the sensors in that unit's zone."""
        readings, aircons = await self._readings()
        weather = await self._outdoor_weather()
        zones = {d.id: d.zone for d in self.layout.devices}
        result = []
        for aircon in aircons:
            try:
                result.append(self._build(readings, aircon, aircons, zone=zones.get(aircon.device_id), weather=weather))
            except RuntimeError as exc:
                logger.warning("Aircon %s skipped: %s", aircon.device_id, exc)
        if not result and aircons:
            try:
                result.append(self._build(readings, aircons[0], aircons, zone=None, weather=weather))
            except RuntimeError:
                pass
        if not result:
            raise RuntimeError("No aircon has fresh sensor data in its zone")
        return result

    async def _outdoor_weather(self):
        """layout.location に座標があるときだけ外気・天気を取得する。失敗しても制御は止めない（None）。"""
        location = getattr(self.layout, "location", None)
        if location is None or location.latitude is None or location.longitude is None:
            return None
        try:
            weather = await asyncio.to_thread(fetch_weather, location.latitude, location.longitude)
        except Exception as exc:  # 天気は補助情報。取得失敗で空調制御を止めない
            logger.warning("Weather unavailable: %s", exc)
            return None
        if weather is None:
            return None
        return replace(weather, location_name=f"{location.prefecture}{location.city}")

    def _build(self, readings, aircon, aircons, zone, weather=None) -> ClimateSpatialSnapshot:
        if zone is not None:
            zone_readings = [r for r in readings if r[0].zone == zone]
            if zone_readings:
                readings = zone_readings
        purifiers = [r[1] for r in readings if r[0].type == "sharp_air_purifier"]
        humidity_sources = [r[3] for r in readings if r[3] is not None]
        if not humidity_sources:
            raise RuntimeError("No fresh humidity measurement available")
        fallback_humidity = mean(humidity_sources)
        sensors = []
        for device, _, temp, humidity, timestamp in readings:
            if temp is None:
                continue
            if humidity is None:
                # Aircons never report humidity, so warn once per device instead of every cycle.
                if device.id not in self._humidity_estimate_warned:
                    self._humidity_estimate_warned.add(device.id)
                    logger.warning("Sensor %s humidity estimated from other sensors (reported once)", device.id)
                humidity = fallback_humidity
            furniture = [f for f in self.layout.furniture if f.x <= device.x <= f.x + f.width and f.y <= device.y <= f.y + f.depth]
            sensors.append(SensorMetric(device.id, device.name, temp, humidity,
                calculate_discomfort_index(temp, humidity), device.x, device.y, device.height_meters,
                device.height_level, device.is_primary_human_point or any(f.is_human_presence_zone for f in furniture),
                any(f.has_solar_radiation for f in furniture), timestamp))
        if not sensors:
            raise RuntimeError("No fresh temperature measurement available")
        human = [s for s in sensors if s.is_human_point] or [s for s in sensors if s.height_level == "seating"] or sensors
        seating = [s.temperature for s in sensors if s.height_level == "seating"]
        ceiling = [s.temperature for s in sensors if s.height_level == "ceiling"]
        temp, humidity = mean(s.temperature for s in human), mean(s.humidity for s in human)
        outdoor = next((a.outdoor_temperature for a in [aircon, *aircons] if a.outdoor_temperature is not None), None)
        if outdoor is None and weather is not None:
            outdoor = weather.temperature
        return ClimateSpatialSnapshot(timestamp=datetime.now(timezone.utc), sensors=sensors, aircon=aircon,
            air_purifier=purifiers[0] if purifiers else None, outdoor_temperature=outdoor,
            outdoor_humidity=weather.humidity if weather else None, outdoor_weather=weather,
            temp_min=min(s.temperature for s in sensors), temp_max=max(s.temperature for s in sensors),
            vertical_temp_diff=mean(ceiling) - mean(seating) if ceiling and seating else 0.0,
            human_zone_temp=temp, human_zone_humidity=humidity, human_zone_di=calculate_discomfort_index(temp, humidity),
            aircons=aircons, zone=zone, household=self.layout.household.model_copy(deep=True))
