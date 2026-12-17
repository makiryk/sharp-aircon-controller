import copy
import json
from unittest.mock import AsyncMock, Mock

import pytest
from src.core.write_result import WriteResult
from fastapi.testclient import TestClient

from src.config import settings
from src.core.interface_service import build_interface_controller
from src.web.app import create_app


@pytest.fixture
def web(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "layout_file_path", tmp_path / "layout.json")
    controller = build_interface_controller(mock_mode=True)
    controller.echonet_client.set_aircon_state = Mock(wraps=controller.echonet_client.set_aircon_state)
    controller.echonet_client.set_air_purifier_state = Mock(wraps=controller.echonet_client.set_air_purifier_state)
    app = create_app(controller)
    app.state.alexa_verifier = PassVerifier()
    with TestClient(app) as client:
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


def test_tune_feedback_reaches_engine_and_device(web):
    client, controller = web
    controller.ai_engine.evaluate_climate = AsyncMock(wraps=controller.ai_engine.evaluate_climate)
    feedback = {"feeling": "cold", "comment": "寒い"}
    response = client.post("/api/ai/tune", json={"user_feedback": feedback})
    assert response.status_code == 200
    assert controller.ai_engine.evaluate_climate.call_args.kwargs["user_preference"] == feedback
    assert "ユーザーフィードバック" in response.json()["reasoning"]
    current = controller.ai_engine.evaluate_climate.call_args.args[0].aircon.target_temperature
    assert controller.echonet_client.set_aircon_state.call_args.kwargs["temp"] == current + 1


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
    controller.echonet_client.set_aircon_state.return_value = WriteResult(failed=["power"])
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


@pytest.mark.parametrize("feedback", [
    {"feeling": "invalid"}, {"feeling": 1}, {"comment": 1},
    {"comment": "x" * 201}, {"extra": True}, [], "cold",
])
def test_invalid_feedback_never_reaches_control(web, feedback):
    client, controller = web
    controller.run_all = AsyncMock()
    assert client.post("/api/ai/tune", json={"user_feedback": feedback}).status_code == 422
    controller.run_all.assert_not_awaited()
    controller.echonet_client.set_aircon_state.assert_not_called()


@pytest.mark.parametrize("feeling", ["clear", "cold", "hot", "humid", "breeze_annoying", "too_loud", "breeze", "quiet", None])
def test_feedback_allowed_values_and_comment_boundary(web, feeling):
    client, _ = web
    assert client.post("/api/ai/tune", json={"user_feedback": {
        "feeling": feeling, "comment": "x" * 200}}).status_code == 200


class PassVerifier:
    """署名の確認を飛ばす。確認そのものは test_alexa_verify.py で試す。"""
    async def verify(self, headers, body):
        return json.loads(body)


def alexa(client, kind="IntentRequest", name=None, **slots):
    return client.post("/api/alexa/skill", json={"version": "1.0", "request": {
        "type": kind, "intent": {"name": name, "slots": {k: {"value": v} for k, v in slots.items()}}}})


def test_alexa_launch_status_and_session(web):
    client, _ = web
    assert "空間コンフォート" in alexa(client, "LaunchRequest").json()["response"]["outputSpeech"]["text"]
    result = alexa(client, name="StatusIntent").json()
    assert result["version"] == "1.0"
    assert "湿度" in result["response"]["outputSpeech"]["text"]
    assert alexa(client, "SessionEndedRequest").json()["response"] == {}


@pytest.mark.parametrize("feeling,mapped", [("寒い", "cold"), ("暑い", "hot"), ("蒸し暑い", "humid"),
    ("風が当たる", "breeze_annoying"), ("静かにして", "too_loud")])
def test_alexa_feedback(web, feeling, mapped):
    client, controller = web
    controller.run_all = AsyncMock(wraps=controller.run_all)
    result = alexa(client, name="ComfortFeedbackIntent", feeling=feeling)
    assert result.status_code == 200
    assert controller.run_all.call_args.kwargs["user_feedback"]["feeling"] == mapped
    assert controller.run_all.call_args.kwargs["force"] is True
    assert result.json()["response"]["outputSpeech"]["text"]


@pytest.mark.parametrize("intent,field", [("HumidifierIntent", "humidification"), ("PlasmaclusterIntent", "plasmacluster")])
@pytest.mark.parametrize("action,value", [("つけて", "on"), ("消して", "off")])
def test_alexa_controls(web, intent, field, action, value):
    client, controller = web
    result = alexa(client, name=intent, action=action)
    assert result.status_code == 200
    mock = controller.echonet_client.set_air_purifier_state if field == "humidification" else controller.echonet_client.set_aircon_state
    assert mock.call_args.kwargs[field] == value
    assert result.json()["response"]["shouldEndSession"] is True


def test_alexa_invalid_action_and_failure(web):
    client, controller = web
    assert alexa(client, name="HumidifierIntent", action="invalid").json()["response"]["shouldEndSession"] is False
    controller.echonet_client.set_air_purifier_state.assert_not_called()
    controller.echonet_client.set_aircon_state.return_value = WriteResult(failed=["power"])
    assert "操作できません" in alexa(client, name="PlasmaclusterIntent", action="つけて").json()["response"]["outputSpeech"]["text"]


@pytest.mark.parametrize("command", [{"plasmacluster": "invalid"}, {"purifier_humidification": "invalid"}, {"purifier_mode": "invalid"}])
def test_invalid_new_controls_never_write(web, command):
    client, controller = web
    assert client.post("/api/aircon/control", json=command).status_code == 422
    controller.echonet_client.set_aircon_state.assert_not_called()
    controller.echonet_client.set_air_purifier_state.assert_not_called()


def test_new_scheduler_commands(web):
    client, controller = web
    from src.domain.aircon import AIControlDecision, AirconControlCommand
    controller.ai_engine.evaluate_climate = AsyncMock(return_value=AIControlDecision(should_change=True,
        commands=AirconControlCommand(plasmacluster="on", purifier_humidification="on", purifier_mode="effective"),
        reasoning="test", user_message_ja="適用"))
    assert client.post("/api/ai/tune").status_code == 200
    assert controller.echonet_client.set_aircon_state.call_args.kwargs["plasmacluster"] == "on"
    assert controller.echonet_client.set_air_purifier_state.call_args.kwargs["mode"] == "effective"
    assert controller.echonet_client.set_air_purifier_state.call_args.kwargs["humidification"] == "on"


@pytest.mark.parametrize("entry", ["web", "alexa"])
def test_room_feedback_targets_only_bedroom(web, entry):
    from tests.test_multi_aircon import two_unit_controller
    from tests.test_safety_guard import decision
    client, ctl = web
    two = two_unit_controller()
    snapshots = two.aggregator.collect_snapshots.return_value
    for i, zone in enumerate(("living", "bedroom")):
        snapshots[i].zone = zone
        two.aggregator.layout.devices[i].zone = zone
    ctl.aggregator = two.aggregator
    ctl.ai_engine.evaluate_climate = AsyncMock(side_effect=lambda *a, **kw: decision(air_volume="low"))
    if entry == "web":
        response = client.post("/api/ai/tune", json={"room": "寝室", "user_feedback": {"feeling": "cold"}})
        assert "寝室" in response.json()["user_message"]
        assert [u["device_id"] for u in response.json()["units"]] == ["ac_b"]
    else:
        response = alexa(client, name="ComfortFeedbackIntent", room="寝室", feeling="寒い")
        assert "寝室" in response.json()["response"]["outputSpeech"]["text"]
    assert response.status_code == 200
    assert ctl.echonet_client.set_aircon_state.call_count == 1
    assert ctl.echonet_client.set_aircon_state.call_args.args[0] == "10.9.0.4"


def test_unknown_room_feedback_never_writes(web):
    client, ctl = web
    response = client.post("/api/ai/tune", json={"room": "存在しない部屋"})
    assert response.status_code == 422
    ctl.echonet_client.set_aircon_state.assert_not_called()
    ctl.echonet_client.set_air_purifier_state.assert_not_called()


def test_alexa_room_status_and_plasmacluster(web):
    from tests.test_multi_aircon import two_unit_controller
    client, ctl = web
    two = two_unit_controller()
    snapshots = two.aggregator.collect_snapshots.return_value
    for i, zone in enumerate(("living", "bedroom")):
        snapshots[i].zone = zone
        two.aggregator.layout.devices[i].zone = zone
    snapshots[1].human_zone_temp = 28
    snapshots[1].human_zone_humidity = 61
    ctl.aggregator = two.aggregator
    text = alexa(client, name="StatusIntent", room="寝室").json()["response"]["outputSpeech"]["text"]
    assert "寝室の室温は28.0度" in text
    assert "61パーセント" in text
    text = alexa(client, name="PlasmaclusterIntent", room="寝室", action="つけて").json()["response"]["outputSpeech"]["text"]
    assert "寝室のプラズマクラスター" in text
    assert ctl.echonet_client.set_aircon_state.call_args.args[0] == "10.9.0.4"


def test_alexa_humidifier_unknown_room_never_writes(web):
    client, ctl = web
    text = alexa(client, name="HumidifierIntent", room="存在しない部屋", action="つけて").json()["response"]["outputSpeech"]["text"]
    assert "操作できません" in text
    ctl.echonet_client.set_air_purifier_state.assert_not_called()


@pytest.mark.parametrize("available", [True, False])
def test_alexa_humidifier_only_writes_selected_room(web, available):
    from tests.test_multi_aircon import two_unit_controller
    from src.domain.layout import DeviceItem
    from src.domain.climate import AirPurifierState
    client, ctl = web
    two = two_unit_controller()
    snapshots = two.aggregator.collect_snapshots.return_value
    for i, zone in enumerate(("living", "bedroom")):
        two.aggregator.layout.devices[i].zone = snapshots[i].zone = zone
        two.aggregator.layout.devices.append(DeviceItem(id=f"purifier_{zone}", name=zone,
            type="sharp_air_purifier", zone=zone, x=0, y=0, ip_address=f"10.9.0.{10+i}"))
        snapshots[i].air_purifier = AirPurifierState(is_on=True, air_volume="auto",
            temperature=25, humidity=50, ip_address=f"10.9.0.{10+i}")
    if not available:
        snapshots[1].air_purifier = None
    ctl.aggregator = two.aggregator
    text = alexa(client, name="HumidifierIntent", room="寝室", action="つけて").json()["response"]["outputSpeech"]["text"]
    if available:
        assert "寝室の加湿をオン" in text
        ctl.echonet_client.set_air_purifier_state.assert_called_once_with(
            "10.9.0.11", volume=None, humidification="on")
    else:
        assert "操作できません" in text
        ctl.echonet_client.set_air_purifier_state.assert_not_called()
    ctl.echonet_client.set_aircon_state.assert_not_called()


def test_decisions_api_reads_the_log_newest_first(web, tmp_path, monkeypatch):
    import json
    client, controller = web
    log = tmp_path / "decisions.jsonl"
    monkeypatch.setattr(settings, "decision_log_path", str(log))
    device = next(d.id for d in controller.aggregator.layout.devices if d.type == "sharp_aircon")
    log.with_name("decisions.jsonl.1").write_text(json.dumps({"ts": "old", "device": device}) + "\n", encoding="utf-8")
    log.write_text("".join(json.dumps({"ts": str(i), "device": device}) + "\n" for i in range(3)) + "{broken\n",
                   encoding="utf-8")
    data = client.get("/api/decisions", params={"limit": 3}).json()
    assert [r["ts"] for r in data["records"]] == ["2", "1", "0"]
    assert [r["ts"] for r in client.get("/api/decisions", params={"device": device}).json()["records"]][-1] == "old"
    assert set(data["review"]) >= {"enabled", "configured", "remaining_today"}
    assert "key" not in json.dumps(data["review"]).lower()
    with log.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": "9", "device": device, "error": "[Errno 113] 192.168.10.5 unreachable"}) + "\n")
        f.write(json.dumps({"ts": "10", "device": device, "error": "Failed for token secret"}) + "\n")
        f.write(json.dumps({"ts": "11", "device": device, "error": "gaierror"}) + "\n")
        f.write(json.dumps({"ts": "12", "device": device, "error": "Aircon command rejected"}) + "\n")
    errors = [r.get("error") for r in client.get("/api/decisions", params={"limit": 4}).json()["records"]]
    # only our fixed messages and bare type names are passed on; any other old exception text is not
    assert errors == ["Aircon command rejected", "gaierror", "error", "error"]
    assert client.get("/api/decisions", params={"device": "../../etc"}).status_code == 422
    assert client.get("/api/decisions", params={"limit": 501}).status_code == 422
