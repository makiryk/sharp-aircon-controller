from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import List, Optional
from src.domain.layout import HouseholdProfile

def calculate_discomfort_index(temp_celsius: float, humidity_percent: float) -> float:
    """不快指数 (Discomfort Index: DI) を計算する
    DI = 0.81 * T + 0.01 * H * (0.99 * T - 14.3) + 46.3
    """
    return round(0.81 * temp_celsius + 0.01 * humidity_percent * (0.99 * temp_celsius - 14.3) + 46.3, 1)

@dataclass
class SensorMetric:
    device_id: str
    name: str
    temperature: float          # ℃
    humidity: float             # %
    heat_index: float           # 不快指数 (DI)
    x: float                    # マップX座標 (m)
    y: float                    # マップY座標 (m)
    height_meters: float        # 床面からの高さ (m)
    height_level: str           # floor / seating / standing / ceiling
    is_human_point: bool        # 人の主たる滞在ポイントか
    is_solar_point: bool        # 日射・窓際ポイントか
    timestamp: datetime = field(default_factory=datetime.now)

@dataclass
class AirconState:
    is_on: bool
    operation_mode: str         # cool / heat / dry / fan / auto
    target_temperature: Optional[float]  # 設定温度 (℃)。自動運転中など機器が未定義(0xFD)を返すと None
    air_volume: str             # auto / low / med / high / silent
    air_direction: Optional[str]  # auto / horizontal / upper / lower。風向に未対応の機種は None
    internal_temperature: float # 吸込温度 (℃)
    outdoor_temperature: Optional[float] = None
    ip_address: Optional[str] = None
    device_id: Optional[str] = None  # レイアウト上の機器 ID（複数台の区別に使う）
    name: Optional[str] = None
    stale: bool = False  # 今回の取得に失敗し、キャッシュ（最大15分前）の値。制御の書き込みには使わない
    plasmacluster: Optional[bool] = None
    mode_known: bool = True
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

@dataclass
class AirPurifierState:
    is_on: bool
    air_volume: str             # auto / low / med / high
    temperature: Optional[float] = None
    humidity: Optional[float] = None
    air_quality: Optional[str] = "clean"  # clean / dirty
    ip_address: Optional[str] = None
    stale: bool = False  # キャッシュの値（AirconState.stale と同じ）

    illuminance: Optional[str] = None
    pm25: Optional[int] = None
    humidifying: Optional[bool] = None
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

@dataclass
class OutdoorWeather:
    """現在地の外気・天気（Open-Meteo）。"""
    temperature: float          # 外気温 (℃)
    humidity: float             # 外気湿度 (%)
    weather_name: str           # 晴れ / 雨 など
    weather_code: Optional[int] = None  # WMO weather code
    temp_max: Optional[float] = None    # 本日の最高気温 (℃)
    temp_min: Optional[float] = None    # 本日の最低気温 (℃)
    pop: Optional[int] = None           # 本日の最大降水確率 (%)
    apparent_temperature: Optional[float] = None  # 体感温度 (℃)
    precipitation: Optional[float] = None  # 現在の降水量 (mm)
    wind_speed: Optional[float] = None     # 風速 (km/h)
    location_name: str = ""     # 例: 東京都千代田区


@dataclass
class ClimateSpatialSnapshot:
    timestamp: datetime
    sensors: List[SensorMetric]
    aircon: AirconState
    air_purifier: Optional[AirPurifierState] = None
    outdoor_temperature: Optional[float] = None
    outdoor_humidity: Optional[float] = None
    outdoor_weather: Optional[OutdoorWeather] = None
    
    # 計算集約値
    temp_min: float = 0.0
    temp_max: float = 0.0
    vertical_temp_diff: float = 0.0     # 天井付近と着座域の温度差 (成層化度)
    human_zone_temp: float = 0.0        # 人の居場所の温度
    human_zone_humidity: float = 0.0    # 人の居場所の湿度
    human_zone_di: float = 0.0          # 人の居場所の不快指数
    aircons: List[AirconState] = field(default_factory=list)  # 取得できた全エアコン（aircon は制御・表示の対象）
    household: Optional[HouseholdProfile] = None
    zone: Optional[str] = None          # この snapshot が対象とする zone（None は全体）
