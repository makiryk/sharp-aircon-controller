from typing import List, Optional
from pydantic import BaseModel, Field, computed_field, model_validator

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
    ha_entities: Optional[dict[str, str]] = None
    # 同じ zone の機器をまとめて扱う（エアコンが複数部屋にあるとき、各エアコンは自分の zone のセンサーで判断する）。
    # 未指定のエアコンは全センサーを使う。
    zone: Optional[str] = None

class FloorDimension(BaseModel):
    name: str = "フロア全体"
    width_meters: float = 12.0
    depth_meters: float = 8.0
    grid_size: float = 0.5


class RoomArea(BaseModel):
    id: str
    name: str
    x: float
    y: float
    width: float
    depth: float
    zone: str = ""


class WallItem(BaseModel):
    id: str
    x1: float
    y1: float
    x2: float
    y2: float
    thickness: float = 0.1


class HouseholdProfile(BaseModel):
    has_baby: bool = False
    has_pets: bool = False
    has_elderly: bool = False
    notes: Optional[str] = None


class LocationProfile(BaseModel):
    """現在地（郵便番号から解決した市区町村と座標）。外気・天気の取得に使う。"""
    postal_code: str = ""
    city: str = ""
    prefecture: str = ""
    latitude: Optional[float] = None
    longitude: Optional[float] = None


class FloorMapLayout(BaseModel):
    household: HouseholdProfile = Field(default_factory=HouseholdProfile)
    location: LocationProfile = Field(default_factory=LocationProfile)
    floor: FloorDimension = Field(default_factory=FloorDimension)
    rooms: List[RoomArea] = Field(default_factory=list)
    walls: List[WallItem] = Field(default_factory=list)
    furniture: List[FurnitureItem] = Field(default_factory=list)
    devices: List[DeviceItem] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def migrate_legacy_room(cls, data):
        if not isinstance(data, dict) or "room" not in data:
            return data

        # Validate with the original model to retain its defaults and accepted inputs.
        room = RoomDimension.model_validate(data["room"])
        if data.get("rooms"):
            # Existing API clients may submit both representations. Do not hide
            # invalid legacy dimensions behind the authoritative rooms list.
            if room.width_meters <= 0 or room.depth_meters <= 0 or room.grid_size <= 0:
                raise ValueError("room dimensions and grid_size must be positive")
            return data
        migrated = dict(data)
        migrated["floor"] = FloorDimension(
            width_meters=room.width_meters,
            depth_meters=room.depth_meters,
            grid_size=room.grid_size,
        )
        legacy_room = data["room"]
        name = legacy_room.get("name", room.name) if isinstance(legacy_room, dict) else room.name
        migrated["rooms"] = [RoomArea(
            id="room_1", name=name, x=0.0, y=0.0,
            width=room.width_meters, depth=room.depth_meters, zone="",
        )]
        return migrated

    @computed_field
    @property
    def room(self) -> RoomDimension:
        if self.rooms:
            room = self.rooms[0]
            return RoomDimension(
                name=room.name, width_meters=room.width, depth_meters=room.depth,
                grid_size=self.floor.grid_size,
            )
        return RoomDimension(**self.floor.model_dump())
