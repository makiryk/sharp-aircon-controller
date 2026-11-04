"""Multi-room layout serialization and legacy single-room compatibility."""
import copy
import json
import asyncio
from types import SimpleNamespace

import pytest

from pydantic import ValidationError
from src.config import settings
from src.core.interface_service import InterfaceService

from src.domain.layout import (
    DeviceItem, FloorDimension, FloorMapLayout, FurnitureItem,
    RoomArea, RoomDimension, WallItem,
)


@pytest.fixture
def layout_service(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "layout_file_path", tmp_path / "layout.json")
    controller = SimpleNamespace(
        _lock=asyncio.Lock(), aggregator=SimpleNamespace(layout=None), last_snapshot=object(),
    )
    return InterfaceService(controller)


def multi_room_layout():
    return FloorMapLayout(
        floor=FloorDimension(width_meters=12, depth_meters=7, grid_size=0.5),
        rooms=[RoomArea(id="living", name="リビング", x=0, y=0, width=7.5, depth=7),
               RoomArea(id="bedroom", name="寝室", x=7.5, y=0, width=4.5, depth=7)],
        devices=[DeviceItem(id="ac", type="sharp_aircon", name="エアコン", x=11, y=6)],
        furniture=[FurnitureItem(id="bed", type="bed", name="ベッド", x=9, y=5,
                                 width=2, depth=1)],
    )


async def test_save_multi_room_layout_uses_floor_bounds(layout_service):
    layout = multi_room_layout()
    layout_service._status_cache = (0, object())
    assert await layout_service.save_layout(layout) is layout
    saved = FloorMapLayout.model_validate_json(settings.layout_file_path.read_text(encoding="utf-8"))
    assert saved == layout
    assert layout_service.controller.aggregator.layout is layout
    assert layout_service.controller.last_snapshot is None
    assert layout_service._status_cache is None


@pytest.mark.parametrize("field", ["width_meters", "depth_meters", "grid_size"])
@pytest.mark.parametrize("value", [0, -1, float("nan"), float("inf")])
async def test_save_rejects_invalid_floor(layout_service, field, value):
    layout = multi_room_layout()
    setattr(layout.floor, field, value)
    with pytest.raises(ValueError, match="フロアサイズ"):
        await layout_service.save_layout(layout)
    assert not settings.layout_file_path.exists()


@pytest.mark.parametrize("field,value", [
    ("x", -1), ("y", -1), ("width", 5), ("depth", 8),
    ("width", 0), ("depth", -1), ("x", float("nan")), ("width", float("inf")),
])
async def test_save_rejects_invalid_room(layout_service, field, value):
    layout = multi_room_layout()
    setattr(layout.rooms[1], field, value)
    with pytest.raises(ValueError, match="部屋の座標・サイズ"):
        await layout_service.save_layout(layout)
    assert not settings.layout_file_path.exists()


@pytest.mark.parametrize("collection", ["devices", "furniture"])
@pytest.mark.parametrize("field,value", [("x", 12.1), ("y", 7.1), ("x", -0.1)])
async def test_save_rejects_items_outside_floor(layout_service, collection, field, value):
    layout = multi_room_layout()
    setattr(getattr(layout, collection)[0], field, value)
    with pytest.raises(ValueError, match="配置座標はフロア"):
        await layout_service.save_layout(layout)
    assert not settings.layout_file_path.exists()


def test_new_layout_round_trip():
    data = {
        "floor": {"name": "1階", "width_meters": 14, "depth_meters": 9, "grid_size": 0.25},
        "rooms": [
            {"id": "living", "name": "リビング", "x": 0, "y": 0,
             "width": 8, "depth": 9, "zone": "living"},
            {"id": "bedroom", "name": "寝室", "x": 8, "y": 0,
             "width": 6, "depth": 9, "zone": "bedroom"},
        ],
        "walls": [{"id": "partition", "x1": 8, "y1": 0, "x2": 8, "y2": 9, "thickness": 0.2}],
        "furniture": [{"id": "sofa", "type": "sofa", "name": "ソファ", "x": 1,
                       "y": 1, "width": 2, "depth": 1, "is_human_presence_zone": True}],
        "devices": [{"id": "ac", "type": "sharp_aircon", "name": "エアコン", "x": 0,
                     "y": 1, "zone": "living", "ip_address": "192.0.2.1"}],
    }
    layout = FloorMapLayout.model_validate_json(json.dumps(data))
    assert isinstance(layout.floor, FloorDimension)
    assert all(isinstance(room, RoomArea) for room in layout.rooms)
    assert isinstance(layout.walls[0], WallItem)
    assert isinstance(layout.furniture[0], FurnitureItem)
    assert isinstance(layout.devices[0], DeviceItem)
    assert layout.devices[0].zone == layout.rooms[0].zone
    assert layout.walls[0].thickness == 0.2
    assert layout.furniture[0].is_human_presence_zone is True
    for key, value in data.items():
        if key == "floor":
            assert layout.model_dump()[key] == value
        else:
            for expected, actual in zip(value, layout.model_dump()[key], strict=True):
                assert all(actual[field] == item for field, item in expected.items())
    assert FloorMapLayout.model_validate(layout.model_dump()) == layout
    assert FloorMapLayout.model_validate_json(layout.model_dump_json()) == layout


@pytest.mark.parametrize("empty_rooms", [False, True])
def test_legacy_json_migrates_room(empty_rooms):
    data = {"room": {"name": "旧リビング", "width_meters": 7,
                     "depth_meters": 5, "grid_size": 0.25},
            "furniture": [], "devices": []}
    if empty_rooms:
        data["rooms"] = []
    original = copy.deepcopy(data)
    layout = FloorMapLayout.model_validate_json(json.dumps(data))
    assert layout.floor == FloorDimension(width_meters=7, depth_meters=5, grid_size=0.25)
    assert layout.rooms == [RoomArea(id="room_1", name="旧リビング", x=0, y=0,
                                    width=7, depth=5, zone="")]
    assert layout.room == RoomDimension(**data["room"])
    assert layout.walls == []
    assert FloorMapLayout.model_validate(data) == layout
    assert data == original
    assert FloorMapLayout.model_validate_json(layout.model_dump_json()) == layout


def test_legacy_missing_values_use_defaults():
    layout = FloorMapLayout.model_validate({"room": {}})
    assert layout.rooms[0].name == RoomDimension().name
    assert layout.floor.width_meters == RoomDimension().width_meters
    assert layout.floor.depth_meters == RoomDimension().depth_meters
    assert layout.floor.grid_size == RoomDimension().grid_size


def test_legacy_room_model_constructor():
    room = RoomDimension(name="書斎", width_meters=3, depth_meters=4, grid_size=1)
    assert FloorMapLayout(room=room).room == room


def test_room_property_uses_first_room_and_floor_grid():
    layout = FloorMapLayout(
        floor=FloorDimension(grid_size=0.25),
        rooms=[RoomArea(id="a", name="寝室", x=2, y=1, width=4, depth=3),
               RoomArea(id="b", name="書斎", x=6, y=1, width=2, depth=3)],
    )
    assert isinstance(layout.room, RoomDimension)
    assert layout.room.width_meters == 4
    assert layout.room.depth_meters == 3
    assert layout.room.name == "寝室"
    assert layout.room.grid_size == 0.25
    assert layout.model_dump()["room"] == layout.room.model_dump()
    assert json.loads(layout.model_dump_json())["room"] == layout.room.model_dump()
    layout.rooms[0].width = 5
    assert layout.room.width_meters == 5


def test_room_property_falls_back_to_floor():
    layout = FloorMapLayout(floor=FloorDimension(name="2階", width_meters=10,
                                                depth_meters=6, grid_size=1))
    assert layout.room == RoomDimension(name="2階", width_meters=10, depth_meters=6, grid_size=1)


def test_populated_rooms_take_precedence_over_legacy_room():
    layout = FloorMapLayout.model_validate({
        "room": {"name": "旧部屋", "width_meters": 2},
        "floor": {"width_meters": 20},
        "rooms": [{"id": "new", "name": "新部屋", "x": 0, "y": 0, "width": 10, "depth": 5}],
    })
    assert layout.floor.width_meters == 20
    assert len(layout.rooms) == 1
    assert layout.room.name == "新部屋"


def test_defaults_and_independent_collections():
    first, second = FloorMapLayout(), FloorMapLayout()
    assert first.floor == FloorDimension(name="フロア全体", width_meters=12, depth_meters=8, grid_size=0.5)
    assert first.rooms == first.walls == first.furniture == first.devices == []
    assert first.room == RoomDimension(name="フロア全体", width_meters=12, depth_meters=8)
    first.floor.width_meters = 99
    first.rooms.append(RoomArea(id="a", name="部屋", x=0, y=0, width=1, depth=1))
    first.walls.append(WallItem(id="wall", x1=0, y1=0, x2=1, y2=0))
    assert first.rooms[0].zone == ""
    assert first.walls[0].thickness == 0.1
    assert second.floor.width_meters == 12
    assert second.rooms == second.walls == []


@pytest.mark.parametrize("field", ["width_meters", "depth_meters", "grid_size"])
def test_invalid_legacy_dimensions_are_not_hidden_by_rooms(field):
    layout = FloorMapLayout(room={"name": "リビング"})
    data = layout.model_dump()
    data["room"][field] = 0
    with pytest.raises(ValidationError):
        FloorMapLayout.model_validate(data)


def test_empty_layout_canonical_round_trip():
    layout = FloorMapLayout()
    # Pydantic's round_trip output omits the derived compatibility property.
    assert "room" not in layout.model_dump(round_trip=True)
    assert FloorMapLayout.model_validate_json(layout.model_dump_json(round_trip=True)) == layout


def test_layout_multi_room_json_file():
    import pathlib
    file_path = pathlib.Path("data/layout.multi_room.json")
    assert file_path.exists()
    layout = FloorMapLayout.model_validate_json(file_path.read_text(encoding="utf-8"))
    assert len(layout.rooms) == 2
    assert len(layout.walls) == 1
    assert len(layout.devices) == 5
    assert layout.rooms[0].zone == "living"
    assert layout.rooms[1].zone == "bedroom"
    assert any(d.zone == "living" for d in layout.devices)
    assert any(d.zone == "bedroom" for d in layout.devices)

