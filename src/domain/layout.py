from typing import List, Optional
from pydantic import BaseModel, Field

class RoomDimension(BaseModel):
    name: str = "リビング"
    width_meters: float = 6.0
    depth_meters: float = 4.5
    grid_size: float = 0.5

class FurnitureItem(BaseModel):
    id: str
    type: str                  # sofa / table / bed / desk / window / other
    name: str
    x: float
    y: float
    width: float
    depth: float
    is_human_presence_zone: bool = False
    has_solar_radiation: bool = False

class DeviceItem(BaseModel):
    id: str
    type: str                  # sharp_aircon / sharp_air_purifier / switchbot_meter
    name: str
    x: float
    y: float
    height_level: str = "seating" # floor / seating / standing / ceiling
    height_meters: float = 0.8
    blow_direction_deg: Optional[float] = None
    is_primary_human_point: bool = False
    device_id: Optional[str] = None
    ip_address: Optional[str] = None
    # 同じ zone の機器をまとめて扱う（エアコンが複数部屋にあるとき、各エアコンは自分の zone のセンサーで判断する）。
    # 未指定のエアコンは全センサーを使う。
    zone: Optional[str] = None

class FloorMapLayout(BaseModel):
    room: RoomDimension = Field(default_factory=RoomDimension)
    furniture: List[FurnitureItem] = Field(default_factory=list)
    devices: List[DeviceItem] = Field(default_factory=list)
