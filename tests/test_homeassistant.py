import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi.testclient import TestClient

from src.adapters.homeassistant.client import HomeAssistantClient
from src.config import settings
from src.core.aggregator import ClimateAggregator
from src.core.ai_engine import GeminiDecisionEngine
from src.core.interface_service import InterfaceService, device_client
from src.core.scheduler import AutoAirconController
from src.core.write_result import PREVIOUS, STOPPED, WriteResult, classify
from src.domain.aircon import AirconControlCommand
from src.domain.layout import FloorMapLayout
from src.web.app import create_app
from src.web.summary import create_summary_app
from tests.test_safety_guard import decision
from tests.test_season import run_with, winter


def stamp(seconds=0):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


class HA:
    def __init__(self, path):
        self.path = path
        self.layout = FloorMapLayout(devices=[
            dict(id="ac", type="sharp_aircon", name="居間", x=1, y=1, ip_address="127.0.0.1",
                 ha_entities=dict(climate="climate.a", outdoor_temperature="sensor.out", plasmacluster="switch.p")),
            dict(id="ap", type="sharp_air_purifier", name="空清", x=2, y=1, ip_address="127.0.0.2",
                 ha_entities=dict(fan="fan.a", temperature="sensor.t", humidity="sensor.h",
                                  air_pollution="binary_sensor.d"))])
        self.data = {key: dict(state=value, last_reported=stamp(), attributes={}) for key, value in
                     {"climate.a": "off", "fan.a": "on", "sensor.t": "24", "sensor.h": "45",
                      "sensor.out": "10", "switch.p": "off", "binary_sensor.d": "off"}.items()}
        self.ac = self.data["climate.a"]
        self.ac["attributes"] = dict(current_temperature=24, temperature=21, fan_mode="level_4")
        self.posts = []
        self.responses = []
        self.reflect = True
        self.client = self.connect()
        self.agg = ClimateAggregator(self.layout, self.client, Mock())
        self.ai = Mock(evaluate_climate=AsyncMock(return_value=decision()))
        self.ctl = AutoAirconController(self.agg, self.ai, None, self.client)
        self.service = InterfaceService(self.ctl)

    def connect(self):
        return HomeAssistantClient(self.layout, "http://test", "secret", transport=httpx.MockTransport(self.handle),
                                   modes_path=self.path, poll_interval=0.001, confirm_timeout=0.02)

    def handle(self, request):
        assert request.headers["authorization"] == "Bearer secret"
        path = request.url.path
        if request.method == "GET":
            assert path.startswith("/api/states/")
            key = path.split("/")[-1]
            return httpx.Response(200, json=self.data[key]) if key in self.data else httpx.Response(404)
        body = json.loads(request.content)
        service = path.removeprefix("/api/services/")
        self.posts.append((service, body))
        code = self.responses.pop(0) if self.responses else 200
        if isinstance(code, Exception):
            raise code
        if self.reflect and code == 200:
            if service.startswith("climate/") and service in ("climate/set_hvac_mode", "climate/turn_off"):
                self.ac["state"] = body.get("hvac_mode", "off")
            if service == "fan/turn_on":
                self.data["fan.a"]["state"] = "on"
        return httpx.Response(code, json=[])


@pytest.fixture
def ha(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "decision_log_path", str(tmp_path / "log"))
    monkeypatch.setattr(settings, "layout_file_path", tmp_path / "layout.json")
    return HA(tmp_path / "modes.json")


AC, AP = "127.0.0.1", "127.0.0.2"


@pytest.mark.parametrize("values,outcome,written,problem", [
    (dict(failed=["power"]), "failed", False, True),
    (dict(dropped={"direction": "非対応"}), "no_change", False, False),
    (dict(dropped={"power": STOPPED}), "skipped", False, False),
    (dict(applied=["mode"], unknown=["temp"]), "unknown", "unknown", True),
    (dict(applied=["mode"], failed=["temp"], confirmed=False), "partial", "partial", True),
    (dict(applied=["mode"], dropped={"temp": STOPPED}, confirmed=False), "unconfirmed", True, True),
    (dict(applied=["mode"], dropped={"temp": STOPPED}), "interrupted", "partial", False),
    (dict(applied=["mode"], dropped={"direction": "非対応"}), "written", True, False),
])
def test_classification(values, outcome, written, problem):
    result = WriteResult(**values)
    assert classify(result) == (outcome, written, problem)
    with pytest.raises(TypeError):
        bool(result)


@pytest.mark.parametrize("mode,temp,start", [("cool", 20, False), ("dry", 20, False), ("heat", 25, False),
                                             ("heat", 20, True), (None, 20, False)])
async def test_winter(ha, mode, temp, start):
    if mode:
        ha.ac["state"] = mode
        ha.client.get_aircon_state(AC)
        assert json.loads(ha.path.read_text()) == {"climate.a": mode}
    ha.ac["state"] = "off"
    client = ha.connect()
    s = winter(temp=temp)
    s.aircon = client.get_aircon_state(AC)
    assert s.aircon.mode_known == bool(mode)
    assert s.aircon.operation_mode == (mode or "other")
    ctl = run_with(s, decision(power="on"))
    ctl.echonet_client = client
    await ctl.run_once()
    assert bool(ha.posts) == start
    if start:
        assert ha.posts == [("climate/set_hvac_mode", dict(entity_id="climate.a", hvac_mode="heat"))]
    if not mode:
        with pytest.raises(ValueError, match="停止前"):
            client.set_aircon_state(AC, power="on")


@pytest.mark.parametrize("status,key", [(400, "failed"), (401, "failed"), (500, "unknown"),
                                        (httpx.ReadTimeout("遅延"), "unknown"), (httpx.ReadError("切断"), "unknown")])
def test_partial(ha, status, key):
    ha.responses = [200, status]
    result = ha.client.set_aircon_state(AC, power="on", mode="heat", temp=23, volume="med")
    assert result.applied == ["power", "mode"] and getattr(result, key) == ["temp"]
    assert result.dropped == {"volume": PREVIOUS} and result.confirmed
    assert len(ha.posts) == 2


def test_retry_and_interrupt(ha):
    ha.responses = [httpx.ConnectError("接続不可")] * 2
    assert ha.client.set_aircon_state(AC, temp=23).failed == ["temp"]
    assert len(ha.posts) == 2
    result = ha.client.set_aircon_state(AC, mode="fan", temp=22, still_ok=iter([True, False]).__next__)
    assert result.dropped == {"temp": STOPPED} and result.confirmed
    assert ha.posts[-1][1]["hvac_mode"] == "fan_only" and len(ha.posts) == 3
    assert ha.client.set_aircon_state(AC, power="off", temp=21).confirmed
    ha.reflect = False
    assert ha.client.set_aircon_state(AC, mode="heat").confirmed is False
    assert ha.client.set_aircon_state(AC, volume="silent").confirmed is None


@pytest.mark.parametrize("bad", [dict(temp=22.5), dict(mode="other"), dict(volume="bad"), dict(plasmacluster="bad")])
def test_validate_before_post(ha, bad):
    with pytest.raises(ValueError):
        ha.client.set_aircon_state(AC, power="off", **bad)
    assert not ha.posts


def test_freshness(ha):
    del ha.data["sensor.out"]
    ha.data["switch.p"]["state"] = "unknown"
    state = ha.client.get_aircon_state(AC)
    assert not state.stale and state.plasmacluster is None and state.outdoor_temperature is None
    assert state.air_volume == "med" and state.ip_address == AC
    for seconds in (-900, 61):
        ha.ac["last_reported"] = stamp(seconds)
        with pytest.raises(ValueError):
            ha.client.get_aircon_state(AC)
    del ha.ac["last_reported"]
    with pytest.raises(ValueError, match="last_reported"):
        ha.connect()


async def test_aux_cache(ha, monkeypatch):
    old = ha.data["sensor.t"]["last_reported"] = stamp(-840)
    ha.data["binary_sensor.d"]["state"] = "unavailable"
    device = ha.layout.devices[1]
    state = (await ha.agg._collect(device))[1]
    assert state.timestamp.isoformat() == old and state.air_quality is None and not state.stale
    del ha.data["fan.a"]
    assert (await ha.agg._collect(device))[1].stale
    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(seconds=61)
    monkeypatch.setattr("src.core.aggregator.datetime", Later)
    assert await ha.agg._collect(device) is None


def test_fan(ha):
    fan = ha.data["fan.a"]
    for i, expected in enumerate(["silent", "low", "med", "med", "high", "high", "high", "high"], 1):
        fan["attributes"]["percentage"] = i * 12.5
        assert ha.client.get_air_purifier_state(AP).air_volume == expected
    for volume, value in [("low", 25), ("med", 37.5), ("high", 62.5), ("auto", "auto")]:
        fan["state"] = "off"
        assert ha.client.set_air_purifier_state(AP, volume).confirmed
        field = "preset_mode" if volume == "auto" else "percentage"
        assert ha.posts[-1] == ("fan/turn_on", {"entity_id": "fan.a", field: value})
        assert ha.client.set_air_purifier_state(AP, volume).confirmed is None
        assert ha.posts[-1][0] == "fan/set_" + field
    for kw in [dict(mode="auto"), dict(humidification="on"), dict(volume="silent")]:
        with pytest.raises(ValueError):
            ha.client.set_air_purifier_state(AP, **kw)


async def test_mapping(ha):
    with pytest.raises(ValueError):
        ha.client.get_aircon_state("absent")
    for ip, entity in [(AC, "climate.b"), ("127.0.0.3", "climate.a")]:
        layout = ha.layout.model_copy(deep=True)
        layout.devices.append(layout.devices[0].model_copy(update=dict(id="b", ip_address=ip,
                                                                       ha_entities={"climate": entity})))
        with pytest.raises(ValueError):
            await ha.service.save_layout(layout)
    assert not settings.layout_file_path.exists()
    layout = ha.layout.model_copy(deep=True)
    layout.devices[0].ip_address = "127.0.0.3"
    await ha.service.save_layout(layout)
    assert ha.client.get_aircon_state("127.0.0.3").ip_address == "127.0.0.3"
    with pytest.raises(ValueError):
        ha.client.get_aircon_state(AC)


async def test_layout_api_cannot_change_entities(ha):
    # 画面から任意のエンティティを指させない（VM のトークンで別の機器を操作させないため）
    layout = ha.layout.model_copy(deep=True)
    layout.devices[0].ha_entities = {**layout.devices[0].ha_entities, "climate": "climate.heater_plug"}
    with pytest.raises(ValueError, match="画面から変更できません"):
        await ha.service.save_layout(layout)
    layout = ha.layout.model_copy(deep=True)
    layout.devices.append(layout.devices[0].model_copy(update=dict(id="new", ip_address="127.0.0.9",
                                                                   ha_entities={"climate": "climate.z"})))
    with pytest.raises(ValueError, match="画面から変更できません"):
        await ha.service.save_layout(layout)
    assert not settings.layout_file_path.exists()
    stored = ha.layout.devices[0].ha_entities
    layout = ha.layout.model_copy(deep=True)
    layout.devices[0].ha_entities = None
    await ha.service.save_layout(layout)
    assert ha.service.controller.aggregator.layout.devices[0].ha_entities == stored


async def test_manual_stop(ha):
    with pytest.raises(ValueError, match="停止中"):
        await ha.service.control(AirconControlCommand(mode="heat"))
    assert not ha.posts
    ha.ac["state"] = "heat"
    await ha.agg.collect_snapshot()
    ha.data.clear()
    assert (await ha.agg.collect_snapshot()).aircon.stale
    ha.agg.collect_snapshot = AsyncMock(side_effect=RuntimeError("全滅"))
    result = await ha.service.control(AirconControlCommand(power="off"))
    ha.agg.collect_snapshot.assert_not_called()
    assert ha.posts == [("climate/turn_off", {"entity_id": "climate.a"})]
    assert result["outcome"] == "unconfirmed" and result["confirmed"] is False


async def test_manual_times(ha):
    ha.ac["state"] = "heat"
    ha.responses = [400]
    result = await ha.service.control(AirconControlCommand(target_temperature=23))
    assert result["failed"] == ["temp"] and not ha.ctl.last_change_times
    ha.responses = [500]
    result = await ha.service.control(AirconControlCommand(target_temperature=23))
    assert result["unknown"] == ["temp"] and "ac" in ha.ctl.last_change_times
    assert not ha.ctl.last_mode_change_times and "ac" not in ha.agg._cache
    ha.responses = [200, 400]
    result = await ha.service.control(AirconControlCommand(mode="cool", target_temperature=23))
    assert result["outcome"] == "partial" and "ac" in ha.ctl.last_mode_change_times


async def test_purifier_exception(ha):
    ha.ac["state"] = "heat"
    ha.ai.evaluate_climate.return_value = decision(air_volume="high", air_purifier_airflow="med")
    ha.client.set_air_purifier_state = Mock(side_effect=OSError("通信失敗"))
    with pytest.raises(OSError):
        await ha.ctl.run_once(force=True)
    record = json.loads((ha.path.parent / "log").read_text(encoding="utf-8"))
    assert record["applied"] == ["volume"] and record["written"] == "partial"
    assert record["failed"] == ["purifier.volume"]
    assert "ac" in ha.ctl.last_change_times and not ha.ctl.last_mode_change_times


async def test_summary(ha):
    client = TestClient(create_summary_app(ha.ctl))
    def read():
        return client.get("/api/summary").json()

    assert len(client.app.routes) == 1
    assert client.post("/api/summary").status_code == 405
    assert client.get("/api/status").status_code == 404
    assert read()["units"][0]["read_at"] is None
    assert not read()["loop_alive"]
    ha.ai.evaluate_climate.return_value.user_message_ja = "あ" * 220
    await ha.ctl.run_once()
    ha.ctl.last_cycle = datetime.now(timezone.utc)
    data = read()
    assert set(data) == {"generated_at", "auto_control_enabled", "loop_alive", "units", "review"}
    assert set(data["review"]) == {"remaining_today", "month_left_jpy"}
    assert data["loop_alive"]
    row = data["units"][0]
    assert set(row) == {"id", "name", "read_at", "read_ok", "is_on", "mode", "target", "room_temp",
                        "decided_at", "outcome", "problem", "message"}
    assert row["read_ok"] and len(row["message"]) == 200 and row["outcome"] == "no_change"
    ha.ctl.last_cycle -= timedelta(minutes=2 * ha.ctl.cycle_minutes)
    assert not read()["loop_alive"]
    ha.ai.evaluate_climate.side_effect = ValueError("判断失敗")
    with pytest.raises(ValueError):
        await ha.ctl.run_once()
    ha.ctl.set_auto_control(False)
    ha.ctl.last_read_cycle = datetime.now(timezone.utc)
    ha.client.http.request = Mock(side_effect=AssertionError)
    ha.ctl.review_status = Mock(side_effect=AssertionError)
    ha.ai.evaluate_climate.reset_mock()
    data = read()
    assert data["loop_alive"] and not data["auto_control_enabled"]
    assert data["units"][0]["problem"] and data["units"][0]["outcome"] == "error"
    ha.client.http.request.assert_not_called()
    ha.agg.switchbot_client.get_meter_status.assert_not_called()
    ha.ai.evaluate_climate.assert_not_called()


def test_settings(ha, monkeypatch):
    monkeypatch.setattr(settings, "device_backend", "homeassistant")
    monkeypatch.setattr(settings, "ha_url", "")
    with pytest.raises(ValueError, match="HA_URL"):
        device_client(ha.layout, False)
    assert device_client(ha.layout, True).mock_mode


async def test_stop_restart_between_posts(ha, monkeypatch):
    monkeypatch.setattr(settings, "review_enabled", False)
    ha.ac["state"] = "heat"
    ha.ai.evaluate_climate.return_value = decision(target_temperature=22, air_volume="high")
    post = ha.client.http.post

    def stop_restart(*args, **kwargs):
        response = post(*args, **kwargs)
        ha.ctl.set_auto_control(False)
        ha.ctl.set_auto_control(True)
        return response

    ha.client.http.post = stop_restart
    await ha.ctl.run_once(automatic=True)
    record = json.loads((ha.path.parent / "log").read_text(encoding="utf-8"))
    assert record["outcome"] == "interrupted" and record["written"] == "partial"
    assert record["applied"] == ["temp"] and record["dropped"] == {"volume": STOPPED}
    assert len(ha.posts) == 1 and not ha.ctl.units["ac"]["problem"]
    assert "ac" in ha.ctl.last_change_times and not ha.ctl.last_mode_change_times


async def test_unknown_input(ha, monkeypatch):
    snap = await ha.agg.collect_snapshot()

    def respond(request):
        body = json.loads(request.content)
        data = json.loads(body["contents"][0]["parts"][0]["text"])["snapshot"]
        assert data["aircon"]["operation_mode"] == data["aircons"][0]["operation_mode"] == "unknown"
        assert "必ずモードを指定" in body["systemInstruction"]["parts"][0]["text"]
        part = {"text": decision(power="on", mode="heat").model_dump_json()}
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [part]}}]})

    factory = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: factory(**kw, transport=httpx.MockTransport(respond)))
    await GeminiDecisionEngine(api_key="test")._request(snap, None)
    assert snap.aircon.operation_mode == "other"


async def test_missing_entities(ha, caplog):
    del ha.data["climate.a"]
    del ha.data["sensor.t"]
    ha.agg.echonet_client = ha.connect()
    assert "climate.a" in caplog.text and "sensor.t" in caplog.text
    with pytest.raises(RuntimeError):
        await ha.ctl.run_once()
    assert not ha.ctl.units["ac"]["read_ok"] and ha.ctl.units["ac"]["problem"]
    assert ha.ctl.units["ap"]["read_ok"]
    assert not ha.posts


def test_web_response(ha):
    ha.ac["state"] = "heat"
    ha.responses = [200, 400, 500, 401]
    with TestClient(create_app(ha.ctl)) as web:
        path = "/api/aircon/control"
        data = web.post(path, json=dict(mode="cool", target_temperature=24, air_volume="high")).json()
        assert data["outcome"] == "partial" and data["confirmed"] and data["failed"] == ["temp"]
        assert data["dropped"] == {"volume": PREVIOUS} and not data["success"]
        data = web.post(path, json=dict(target_temperature=24)).json()
        assert data["outcome"] == "unknown" and data["unknown"] == ["temp"]
        response = web.post(path, json=dict(power="off"))
        assert response.status_code == 503 and response.json()["failed"] == ["power"]


def test_off_drops_settings_but_keeps_switch(ha):
    result = ha.client.set_aircon_state(AC, power="off", mode="heat", temp=21, volume="med",
                                        direction="lower", plasmacluster="on")
    assert result.applied == ["power", "plasmacluster"]
    assert set(result.dropped) == {"mode", "temp", "volume", "direction"}
    assert [s for s, body in ha.posts] == ["climate/turn_off", "switch/turn_on"]
    assert classify(result) == ("written", True, False)


def test_retry_rechecks_still_ok(ha):
    ha.responses = [httpx.ConnectError("接続不可")]
    result = ha.client.set_aircon_state(AC, temp=23, volume="med", still_ok=iter([True, False]).__next__)
    assert result.dropped == {"temp": STOPPED, "volume": STOPPED}
    assert len(ha.posts) == 1 and classify(result) == ("skipped", False, False)
