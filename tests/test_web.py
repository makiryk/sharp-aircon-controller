import copy
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.testclient import TestClient

from src.config import settings
from src.core.interface_service import build_interface_controller
from src.web.app import create_app


@pytest.fixture
def web(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "layout_file_path", tmp_path / "layout.json")
    controller = build_interface_controller(mock_mode=True)
    controller.echonet_client.set_aircon_state = Mock(return_value=True)
    controller.echonet_client.set_air_purifier_state = Mock(return_value=True)
    with TestClient(create_app(controller)) as client:
        yield client, controller


def test_static_and_initial_status(web):
    client, controller = web
    assert client.get("/").status_code == 200
    assert 'lang="ja"' in client.get("/").text
    for path in ("app.js", "style.css"):
        assert client.get(f"/static/{path}").status_code == 200
    result = client.get("/api/status").json()
    assert result["decision"] is None
    assert len(result["snapshot"]["sensors"]) == 3
    assert result["snapshot"]["human_zone_di"] > 0
    assert controller.last_snapshot is not None


def test_layout_round_trip_and_aggregator_update(web):
    client, controller = web
    layout = client.get("/api/layout").json()
    assert not settings.layout_file_path.exists()
    layout["devices"][2]["x"] = 2.1
    layout["devices"][2]["height_meters"] = 1.5
    assert client.post("/api/layout", json=layout).status_code == 200
    assert client.get("/api/layout").json() == layout
    assert controller.aggregator.layout.devices[2].x == 2.1
    assert controller.last_snapshot is None
    sensor = client.get("/api/status").json()["snapshot"]["sensors"][2]
    assert sensor["x"] == 2.1
    assert sensor["height_meters"] == 1.5


@pytest.mark.parametrize("mutation", [
    lambda l: l["room"].update(width_meters=0),
    lambda l: l["room"].update(grid_size=-1),
    lambda l: l["devices"][0].update(x=-1),
    lambda l: l["devices"][0].update(height_meters=-1),
    lambda l: l["devices"][0].update(id=l["devices"][1]["id"]),
    lambda l: l["furniture"][0].update(width=0),
])
def test_invalid_layout_does_not_write(web, mutation):
    client, controller = web
    before = controller.aggregator.layout.model_dump()
    invalid = copy.deepcopy(before)
    mutation(invalid)
    assert client.post("/api/layout", json=invalid).status_code == 422
    assert not settings.layout_file_path.exists()
    assert controller.aggregator.layout.model_dump() == before


def test_manual_command_and_ai_decision(web):
    client, controller = web
    response = client.post("/api/aircon/control", json={"power": "on", "mode": "cool",
        "target_temperature": 26, "air_volume": "low", "air_direction": "upper"})
    assert response.status_code == 200
    assert response.json()["success"] is True
    controller.echonet_client.set_aircon_state.assert_called_once_with(
        "", power="on", mode="cool", temp=26, volume="low", direction="horizontal")
    assert controller.last_change_time is not None
    original = controller.run_all
    controller.run_all = AsyncMock(wraps=original)
    result = client.post("/api/ai/tune").json()
    controller.run_all.assert_awaited_once_with(force=True)
    assert len(result["units"]) == 1
    assert result["decision"]["reasoning"]
    assert client.get("/api/status").json()["decision"] == result["decision"]


@pytest.mark.parametrize("command", [{"mode": "invalid"}, {"target_temperature": 26.5},
    {"target_temperature": 50}, {"power": "invalid"}, {"air_direction": "invalid"}, {}])
def test_invalid_control_never_writes(web, command):
    client, controller = web
    assert client.post("/api/aircon/control", json=command).status_code == 422
    controller.echonet_client.set_aircon_state.assert_not_called()


@pytest.mark.parametrize("other", [{"power": "on", "mode": "cool",
    "target_temperature": 26, "air_volume": "low"}, {}])
def test_unsupported_direction_skipped(web, other):
    client, controller = web
    from tests.test_ai_engine import snapshot
    s = snapshot()
    s.aircon.air_direction = None
    controller.aggregator.collect_snapshot = AsyncMock(return_value=s)
    response = client.post("/api/aircon/control", json={"air_direction": "horizontal", **other})
    assert response.status_code == 200
    assert response.json()["commands_applied"]["air_direction"] is None
    if other:
        controller.echonet_client.set_aircon_state.assert_called_once_with(
            "127.0.0.1", power="on", mode="cool", temp=26, volume="low", direction=None)
        assert controller.last_change_time is not None
    else:
        controller.echonet_client.set_aircon_state.assert_not_called()
        assert controller.last_change_time is None


def test_configured_change_interval(web, monkeypatch):
    monkeypatch.setattr(settings, "min_change_interval_seconds", 2400)
    assert build_interface_controller(mock_mode=True).safety_guard.min_change_interval_seconds == 2400


def test_device_failure_and_sensor_failure(web):
    client, controller = web
    controller.echonet_client.set_aircon_state.return_value = False
    assert client.post("/api/aircon/control", json={"power":"off"}).status_code == 503
    assert controller.last_change_time is None
    controller.aggregator.collect_snapshot = AsyncMock(side_effect=RuntimeError("offline"))
    controller.aggregator.collect_snapshots = AsyncMock(side_effect=RuntimeError("offline"))
    assert client.get("/api/status").status_code == 503
    assert client.post("/api/ai/tune").status_code == 503


def test_status_is_cached_to_protect_the_switchbot_quota(web):
    client, controller = web
    original = controller.aggregator.collect_snapshot
    controller.aggregator.collect_snapshot = AsyncMock(wraps=original)
    for _ in range(3):  # the UI polls every 3 s
        assert client.get("/api/status").status_code == 200
    assert controller.aggregator.collect_snapshot.await_count == 1
    assert client.post("/api/aircon/control", json={"power": "off"}).status_code == 200
    client.get("/api/status")  # a write invalidates the cache
    assert controller.aggregator.collect_snapshot.await_count == 3  # control itself collects once too


def test_failed_status_is_cached_too(web):
    client, controller = web
    controller.aggregator.collect_snapshot = AsyncMock(side_effect=RuntimeError("offline"))
    assert client.get("/api/status").status_code == 503
    assert client.get("/api/status").status_code == 503
    assert controller.aggregator.collect_snapshot.await_count == 1


def test_auto_tune_loop_runs_inside_the_web_process(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "layout_file_path", tmp_path / "layout.json")
    controller = build_interface_controller(mock_mode=True)
    started = {}

    async def fake_loop(interval, stop):
        started["interval"] = interval
        await stop.wait()
        started["stopped"] = True
    controller.start_loop = fake_loop
    with TestClient(create_app(controller, auto_interval_minutes=10)) as client:
        assert client.get("/api/status").status_code == 200
        assert started["interval"] == 10
    assert started["stopped"]


@pytest.mark.parametrize("interval", [-1, 0, float("nan"), float("inf")])
def test_invalid_auto_interval_fails_at_startup(tmp_path, monkeypatch, interval):
    monkeypatch.setattr(settings, "layout_file_path", tmp_path / "layout.json")
    with pytest.raises(ValueError, match="正の有限値"):
        create_app(build_interface_controller(mock_mode=True), auto_interval_minutes=interval)


def test_create_mock_without_injected_controller(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "layout_file_path", tmp_path / "layout.json")
    with TestClient(create_app(mock_mode=True)) as client:
        assert client.get("/api/status").status_code == 200


def test_status_with_offline_aircon_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "layout_file_path", tmp_path / "layout.json")
    controller = build_interface_controller(mock_mode=True)
    controller.echonet_client.get_aircon_state = Mock(side_effect=TimeoutError("UDP timeout"))
    with TestClient(create_app(controller)) as client:
        res = client.get("/api/status")
        assert res.status_code == 200
        data = res.json()
        assert data["snapshot"]["aircon"]["stale"] is True
        assert data["snapshot"]["aircon"]["is_on"] is False


def test_ai_control_pause_resume_and_manual_tune(web):
    client, controller = web
    assert client.get("/api/ai/control").json() == {"enabled": True}
    # Populate the snapshot cache before toggling: control state must stay fresh.
    assert client.get("/api/status").json()["auto_control_enabled"] is True
    for enabled in (False, True):
        response = client.post("/api/ai/control", json={"enabled": enabled})
        assert response.status_code == 200
        assert response.json() == {"success": True, "auto_control_enabled": enabled}
        assert controller.auto_control_enabled is enabled
        assert client.get("/api/ai/control").json() == {"enabled": enabled}
        assert client.get("/api/status").json()["auto_control_enabled"] is enabled
        if not enabled:
            controller.run_all = AsyncMock(wraps=controller.run_all)
            assert client.post("/api/ai/tune").status_code == 200
            controller.run_all.assert_awaited_once_with(force=True)
            assert controller.auto_control_enabled is False


@pytest.mark.parametrize("body", [{}, {"enabled": None}, {"enabled": "false"},
    {"enabled": 0}, {"enabled": []}])
def test_invalid_ai_control_preserves_state(web, body):
    client, controller = web
    assert client.post("/api/ai/control", json=body).status_code == 422
    assert controller.auto_control_enabled is True


def test_ai_control_available_when_devices_are_offline(web):
    client, controller = web
    controller.aggregator.collect_snapshot = AsyncMock(side_effect=RuntimeError("offline"))
    assert client.get("/api/status").status_code == 503
    assert client.post("/api/ai/control", json={"enabled": False}).status_code == 200
    assert client.get("/api/ai/control").json() == {"enabled": False}
