import asyncio
import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi.testclient import TestClient

from src import cli
from src.adapters.homeassistant.client import HomeAssistantClient
from src.config import settings
from src.core.aggregator import ClimateAggregator
from src.core.ai_engine import GeminiDecisionEngine
from src.core.interface_service import InterfaceService, device_client
from src.core.review_engine import ReviewOutcome
from src.core.safety_guard import SafetyGuard
from src.core.scheduler import AutoAirconController
from src.core.write_result import PREVIOUS, STOPPED, WriteResult, classify
from src.domain.aircon import AirconControlCommand
from src.domain.layout import FloorMapLayout
from src.web import summary as summary_mod
from src.web.app import create_app
from src.web.summary import create_summary_app
from tests.test_review import fake_review
from tests.test_safety_guard import decision
from tests.test_season import run_with, winter


def stamp(seconds=0):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


class HA:
    def __init__(self, path, token="secret"):
        self.path = path
        self.token = token
        self.layout = FloorMapLayout(devices=[
            dict(id="ac", type="sharp_aircon", name="居間", x=1, y=1, ip_address="127.0.0.1",
                 ha_entities=dict(climate="climate.a", outdoor_temperature="sensor.out", plasmacluster="switch.p")),
            dict(id="ap", type="sharp_air_purifier", name="空清", x=2, y=1, ip_address="127.0.0.2",
                 ha_entities=dict(fan="fan.a", temperature="sensor.t", humidity="sensor.h",
                                  air_pollution="binary_sensor.d"))])
        now = stamp()
        self.data = {
            key: dict(entity_id=key, state=value, last_changed=now, last_updated=now, last_reported=now,
                      attributes={}, context=dict(id="ctx1", parent_id=None, user_id=None))
            for key, value in
            {"climate.a": "off", "fan.a": "on", "sensor.t": "24", "sensor.h": "45",
             "sensor.out": "10", "switch.p": "off", "binary_sensor.d": "off"}.items()
        }
        self.ac = self.data["climate.a"]
        self.ac["attributes"] = dict(current_temperature=24, temperature=21, fan_mode="level_4")
        self.posts = []
        self.gets = []
        self.responses = []
        self.get_responses = []
        self.last_post_body = None
        self.reflect = True
        self.client = self.connect()
        self.agg = ClimateAggregator(self.layout, self.client, Mock())
        self.ai = Mock(evaluate_climate=AsyncMock(return_value=decision()))
        self.ctl = AutoAirconController(self.agg, self.ai, None, self.client)
        self.service = InterfaceService(self.ctl)

    def connect(self, url="http://test", token=None, **kwargs):
        kwargs.setdefault("poll_interval", 0.001)
        kwargs.setdefault("retry_delay", 0.001)
        return HomeAssistantClient(self.layout, url, self.token if token is None else token,
                                   transport=httpx.MockTransport(self.handle), modes_path=self.path, **kwargs)

    def handle(self, request):
        assert request.headers["authorization"] == f"Bearer {self.token}"
        path = request.url.path
        if request.method == "GET":
            assert path.startswith("/api/states/")
            key = path.split("/")[-1]
            self.gets.append((key, request.extensions.get("timeout")))
            if self.get_responses:
                resp = self.get_responses.pop(0)
                if isinstance(resp, Exception):
                    raise resp
                if isinstance(resp, httpx.Response):
                    return resp
                return httpx.Response(resp, json=self.data[key] if resp == 200 and key in self.data else {})
            return httpx.Response(200, json=self.data[key]) if key in self.data else httpx.Response(404)
        body = json.loads(request.content)
        service = path.removeprefix("/api/services/")
        self.posts.append((service, body))
        code = self.responses.pop(0) if self.responses else 200
        if isinstance(code, Exception):
            raise code
        if isinstance(code, httpx.Response):
            return code
        changed = []
        if self.reflect and code == 200:
            entity = body.get("entity_id")
            if service in ("climate/set_hvac_mode", "climate/turn_off") and entity in self.data:
                self.data[entity]["state"] = body.get("hvac_mode", "off")
                self.data[entity]["last_reported"] = stamp()
                changed.append(self.data[entity])
            elif service == "climate/set_temperature" and entity in self.data:
                self.data[entity]["attributes"]["temperature"] = body["temperature"]
                self.data[entity]["last_reported"] = stamp()
                changed.append(self.data[entity])
            elif service == "climate/set_fan_mode" and entity in self.data:
                self.data[entity]["attributes"]["fan_mode"] = body["fan_mode"]
                self.data[entity]["last_reported"] = stamp()
                changed.append(self.data[entity])
            elif service in ("switch/turn_on", "switch/turn_off") and entity in self.data:
                self.data[entity]["state"] = "on" if service.endswith("on") else "off"
                self.data[entity]["last_reported"] = stamp()
                changed.append(self.data[entity])
            elif service in ("fan/turn_on", "fan/set_percentage", "fan/set_preset_mode") and entity in self.data:
                fan = self.data[entity]
                if service == "fan/turn_on":
                    fan["state"] = "on"
                if "percentage" in body:
                    fan["attributes"]["percentage"] = body["percentage"]
                    fan["attributes"]["preset_mode"] = None
                if "preset_mode" in body:
                    fan["attributes"]["preset_mode"] = body["preset_mode"]
                fan["last_reported"] = stamp()
                changed.append(fan)
        self.last_post_body = changed if code == 200 else None
        return httpx.Response(code, json=changed if code == 200 else {})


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
    # 統合は値が変わったときしか書かない。何時間も変わっていなくても、読めていれば今の値
    for key in ("last_changed", "last_updated", "last_reported"):
        ha.ac[key] = stamp(-40000)
    before = datetime.now(timezone.utc)
    state = ha.client.get_aircon_state(AC)
    assert not state.stale and state.plasmacluster is None and state.outdoor_temperature is None
    assert state.air_volume == "med" and state.ip_address == AC
    assert before <= state.timestamp <= datetime.now(timezone.utc)
    # 機器と通信できないと、統合が unavailable にする
    for value in ("unavailable", "unknown"):
        ha.ac["state"] = value
        with pytest.raises(ValueError):
            ha.client.get_aircon_state(AC)


async def test_unchanged_for_hours_stays_controllable(ha):
    for row in ha.data.values():
        row.update(last_changed=stamp(-40000), last_updated=stamp(-40000), last_reported=stamp(-40000))
    for device in ha.layout.devices:
        value = (await ha.agg._collect(device))[1]
        assert not value.stale
    assert value.temperature == 24 and value.humidity == 45 and value.air_quality == "clean"


async def test_unavailable_goes_stale(ha, monkeypatch):
    readings = {d.id: await ha.agg._collect(d) for d in ha.layout.devices}
    ha.ac["state"] = ha.data["fan.a"]["state"] = "unavailable"
    for device in ha.layout.devices:
        row = await ha.agg._collect(device)
        assert row[1].stale and row[4] == readings[device.id][4]  # キャッシュの時刻は延びない
    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(minutes=15)
    monkeypatch.setattr("src.core.aggregator.datetime", Later)
    for device in ha.layout.devices:
        assert await ha.agg._collect(device) is None


@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.ConnectTimeout, httpx.ConnectError,
                                   httpx.RemoteProtocolError])
async def test_required_read_retried_once(ha, monkeypatch, error):
    waits = []
    monkeypatch.setattr("src.adapters.homeassistant.client.time.sleep", waits.append)
    assert HomeAssistantClient(ha.layout, "http://test", "secret", modes_path=ha.path,
                               transport=httpx.MockTransport(ha.handle)).retry_delay == 5
    for device, entity in zip(ha.layout.devices, ("climate.a", "fan.a")):
        ha.gets, ha.get_responses = [], [error("timed out")]
        assert not (await ha.agg._collect(device))[1].stale
        assert [key for key, _ in ha.gets[:3]].count(entity) == 2
        ha.gets, ha.get_responses = [], [error("timed out")] * 2
        assert (await ha.agg._collect(device))[1].stale  # 2回目も失敗なら今までどおりキャッシュ
        assert [key for key, _ in ha.gets] == [entity] * 2
    assert waits == [ha.client.retry_delay] * 4


async def test_answered_or_auxiliary_reads_not_retried(ha, monkeypatch):
    sleep = Mock()
    monkeypatch.setattr("src.adapters.homeassistant.client.time.sleep", sleep)
    for code in (401, 404, 500, 503):
        ha.gets, ha.get_responses = [], [code]
        with pytest.raises(httpx.HTTPStatusError):
            ha.client.get_aircon_state(AC)
        assert len(ha.gets) == 1
    ha.ac["state"], ha.gets = "unavailable", []
    with pytest.raises(ValueError):
        ha.client.get_aircon_state(AC)
    assert len(ha.gets) == 1
    ha.ac["state"], ha.gets = "heat", []
    ha.get_responses = [200, httpx.ReadTimeout("timed out"), httpx.ReadTimeout("timed out")]
    value = ha.client.get_aircon_state(AC)
    assert value.is_on and value.outdoor_temperature is None and value.plasmacluster is None
    assert len(ha.gets) == 3
    ha.gets, ha.get_responses = [], [httpx.ReadTimeout("timed out")]
    result = ha.client.set_air_purifier_state(AP, "low")  # 風量を送る前の確かめは今までどおり1回だけ
    assert result.failed == ["volume"] and len(ha.gets) == 1 and not ha.posts
    sleep.assert_not_called()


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
        assert isinstance(ha.last_post_body, list) and ha.last_post_body[0]["entity_id"] == "fan.a"
        assert ha.client.get_air_purifier_state(AP).air_volume == volume
        assert ha.client.set_air_purifier_state(AP, volume).confirmed is None
        assert ha.posts[-1][0] == "fan/set_" + field
        assert ha.client.get_air_purifier_state(AP).air_volume == volume
    fan["attributes"] = {"preset_mode": "auto", "percentage": 62.5}
    assert ha.client.get_air_purifier_state(AP).air_volume == "auto"
    for percentage in (0, None, 101):
        fan["attributes"] = {"preset_mode": None, "percentage": percentage}
        assert ha.client.get_air_purifier_state(AP).air_volume == "auto"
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
    assert ha.ctl.units["ac"]["outcome"] == "partial" and ha.ctl.units["ac"]["problem"] is True
    assert ha.ctl.units["ap"]["outcome"] == "error" and ha.ctl.units["ap"]["problem"] is True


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


def test_connect_timeout_retried_and_failed_while_post_timeouts_unknown(ha):
    ha.responses = [httpx.ConnectTimeout("接続遅延"), 200]
    res = ha.client.set_aircon_state(AC, temp=23)
    assert res.applied == ["temp"] and not res.failed and not res.unknown and len(ha.posts) == 2

    ha.posts.clear()
    ha.responses = [httpx.ConnectTimeout("接続遅延")] * 2
    res = ha.client.set_aircon_state(AC, temp=23)
    assert res.failed == ["temp"] and not res.unknown and len(ha.posts) == 2

    for exc in (httpx.ReadTimeout("応答遅延"), httpx.WriteTimeout("送信遅延")):
        ha.posts.clear()
        ha.responses = [exc]
        res = ha.client.set_aircon_state(AC, temp=23)
        assert res.unknown == ["temp"] and not res.failed and len(ha.posts) == 1


def test_confirm_polls_six_times_with_read_timeout_floor(ha):
    default_client = HomeAssistantClient(ha.layout, "http://test", "secret",
                                         transport=httpx.MockTransport(ha.handle), modes_path=ha.path)
    assert default_client.poll_interval == 5 and default_client.confirm_attempts == 6
    assert default_client.read_timeout == 5

    client = ha.connect(poll_interval=0.001, read_timeout=0.05)
    ha.reflect = False
    ha.gets.clear()
    res = client.set_aircon_state(AC, mode="heat")
    assert res.confirmed is False
    assert len(ha.gets) == 6
    for entity, timeout in ha.gets:
        assert entity == "climate.a"
        assert timeout["read"] >= 5 and timeout["connect"] >= 5


def test_401_non_json_body(ha, caplog):
    ha.get_responses = [httpx.Response(401, text="401: Unauthorized", headers={"content-type": "text/plain"})]
    with caplog.at_level("WARNING", logger="src.adapters.homeassistant.client"):
        with pytest.raises(httpx.HTTPStatusError):
            ha.client.get_aircon_state(AC)
    assert "トークンが無効" in caplog.text

    caplog.clear()
    ha.responses = [httpx.Response(401, text="401: Unauthorized", headers={"content-type": "text/plain"})]
    with caplog.at_level("WARNING", logger="src.adapters.homeassistant.client"):
        res = ha.client.set_aircon_state(AC, temp=23)
    assert res.failed == ["temp"]
    assert "トークンが無効" in caplog.text


def test_summary_loop_alive_uses_newer_of_cycle_and_read_cycle(ha):
    client = TestClient(create_summary_app(ha.ctl))
    now = datetime.now(timezone.utc)
    stale = now - timedelta(minutes=2 * ha.ctl.cycle_minutes + 1)

    ha.ctl.set_auto_control(True)
    ha.ctl.last_cycle, ha.ctl.last_read_cycle = now, None
    ha.ctl.set_auto_control(False)
    assert client.get("/api/summary").json()["loop_alive"] is True

    ha.ctl.last_cycle, ha.ctl.last_read_cycle = stale, now
    ha.ctl.set_auto_control(True)
    assert client.get("/api/summary").json()["loop_alive"] is True

    ha.ctl.last_cycle, ha.ctl.last_read_cycle = stale, stale
    assert client.get("/api/summary").json()["loop_alive"] is False


async def test_problem_clears_on_healthy_cycle_and_preserves_same_cycle_problem(ha, monkeypatch):
    monkeypatch.setattr(settings, "review_enabled", False)
    ha.ac["state"] = "heat"

    ha.ai.evaluate_climate.return_value = decision(air_volume="high", air_purifier_airflow="med")
    orig_set_purifier = ha.client.set_air_purifier_state
    ha.client.set_air_purifier_state = Mock(side_effect=OSError("通信失敗"))
    with pytest.raises(OSError):
        await ha.ctl.run_once(force=True)
    assert ha.ctl.units["ap"]["outcome"] == "error" and ha.ctl.units["ap"]["problem"] is True
    assert ha.ctl.units["ac"]["outcome"] == "partial" and ha.ctl.units["ac"]["problem"] is True

    ha.client.set_air_purifier_state = orig_set_purifier
    no_change = decision()
    no_change.should_change = False
    ha.ai.evaluate_climate.return_value = no_change
    await ha.ctl.run_once(force=True)
    assert ha.ctl.units["ap"]["problem"] is False
    assert ha.ctl.units["ac"]["problem"] is False

    ha.ai.evaluate_climate.return_value = decision(air_purifier_airflow="high")
    ha.responses = [400]
    await ha.ctl.run_once(force=True)
    assert ha.ctl.units["ap"]["outcome"] == "failed" and ha.ctl.units["ap"]["problem"] is True
    assert ha.ctl.units["ac"]["outcome"] == "failed" and ha.ctl.units["ac"]["problem"] is True

    ha.ctl.set_auto_control(False)
    stop = asyncio.Event()

    async def stop_after_one(awaitable, timeout):
        awaitable.close()
        stop.set()

    monkeypatch.setattr("src.core.scheduler.asyncio.wait_for", stop_after_one)
    await ha.ctl.start_loop(1, stop)
    assert ha.ctl.units["ap"]["problem"] is False
    assert ha.ctl.units["ac"]["problem"] is False


async def test_write_exception_not_overwritten_by_decision_error_in_review(ha, monkeypatch):
    monkeypatch.setattr(settings, "review_enabled", True)
    ha.ac["state"] = "heat"
    ha.ai.evaluate_climate.return_value = decision(air_volume="high", air_purifier_airflow="med")
    ha.ctl.review_engine = fake_review()
    ha.client.set_air_purifier_state = Mock(side_effect=OSError("通信失敗"))
    with pytest.raises(OSError):
        await ha.ctl.run_once(automatic=True)
    assert ha.ctl.units["ac"]["outcome"] == "partial" and ha.ctl.units["ac"]["problem"] is True
    assert ha.ctl.units["ap"]["outcome"] == "error" and ha.ctl.units["ap"]["problem"] is True


async def test_summary_serve_stops_other_and_raises(ha, monkeypatch):
    app = create_app(ha.ctl)

    def make_server(behavior):
        class FakeServer:
            instances = []

            def __init__(self, config):
                self.config = config
                self.started = False
                self.should_exit = False
                self.exited = False
                FakeServer.instances.append(self)

            async def serve(self):
                try:
                    return await behavior(self)
                finally:
                    self.exited = True

        return FakeServer

    async def wait_exit(self):
        self.started = True
        while not self.should_exit:
            await asyncio.sleep(0.005)

    async def fail_bind(self):
        raise OSError("port 8001 in use")

    ui_cls, sum_cls = make_server(wait_exit), make_server(fail_bind)
    monkeypatch.setattr(summary_mod.uvicorn, "Server", ui_cls)
    monkeypatch.setattr(summary_mod, "SummaryServer", sum_cls)
    with pytest.raises(OSError, match="8001"):
        await summary_mod.serve(app, "127.0.0.1", 8000)
    assert ui_cls.instances[-1].should_exit and ui_cls.instances[-1].exited

    async def exit_early(self):
        return None

    ui_cls, sum_cls = make_server(wait_exit), make_server(exit_early)
    monkeypatch.setattr(summary_mod.uvicorn, "Server", ui_cls)
    monkeypatch.setattr(summary_mod, "SummaryServer", sum_cls)
    with pytest.raises(RuntimeError):
        await summary_mod.serve(app, "127.0.0.1", 8000)
    assert ui_cls.instances[-1].should_exit and ui_cls.instances[-1].exited

    async def fail_ui(self):
        raise SystemExit(1)

    ui_cls, sum_cls = make_server(fail_ui), make_server(wait_exit)
    monkeypatch.setattr(summary_mod.uvicorn, "Server", ui_cls)
    monkeypatch.setattr(summary_mod, "SummaryServer", sum_cls)
    with pytest.raises(RuntimeError, match="起動に失敗"):
        await summary_mod.serve(app, "127.0.0.1", 8000)
    assert sum_cls.instances[-1].should_exit and sum_cls.instances[-1].exited

    async def graceful_ui(self):
        self.started = True
        await asyncio.sleep(0.01)
        self.should_exit = True

    ui_cls, sum_cls = make_server(graceful_ui), make_server(wait_exit)
    monkeypatch.setattr(summary_mod.uvicorn, "Server", ui_cls)
    monkeypatch.setattr(summary_mod, "SummaryServer", sum_cls)
    await summary_mod.serve(app, "127.0.0.1", 8000)
    assert sum_cls.instances[-1].should_exit and sum_cls.instances[-1].exited


async def test_decision_log_records_unknown_mode_when_mode_unknown(ha, monkeypatch):
    monkeypatch.setattr(settings, "review_enabled", False)
    no_change = decision()
    no_change.should_change = False
    ha.ai.evaluate_climate.return_value = no_change
    await ha.ctl.run_once()
    record = json.loads((ha.path.parent / "log").read_text(encoding="utf-8"))
    assert record["state"]["mode"] == "unknown"


@pytest.mark.parametrize("mode", [None, "keep"])
def test_safety_guard_blocks_temp_when_mode_unknown(ha, mode):
    state = ha.client.get_aircon_state(AC)
    assert not state.mode_known
    result = SafetyGuard().filter_decision(decision(mode=mode, target_temperature=22), state, None, force=True)
    assert result.commands.target_temperature is None
    assert not result.should_change
    assert "運転モードが不明" in result.reasoning

    explicit = SafetyGuard().filter_decision(decision(mode="heat", target_temperature=30), state, None, force=True)
    assert explicit.commands.mode == "heat" and explicit.commands.target_temperature == 24
    assert explicit.should_change


async def test_scheduler_guard_delegates_unknown_mode_temp_to_safety_guard(ha):
    snap = (await ha.agg.collect_snapshots())[0]
    snap.aircon.is_on = True
    assert not snap.aircon.mode_known
    guarded, _ = ha.ctl._guard(decision(target_temperature=22), snap, "ac", force=True)
    assert guarded.commands.target_temperature is None
    assert not guarded.should_change
    assert "運転モードが不明" in guarded.reasoning


async def test_review_outcomes_in_log_and_summary(ha, monkeypatch):
    monkeypatch.setattr(settings, "review_enabled", True)
    monkeypatch.setattr("src.core.scheduler.is_sleep_time", lambda dt=None: False)
    ha.ctl.safety_guard.min_change_interval_seconds = 0
    ha.ctl.safety_guard.min_mode_change_interval_seconds = 0
    summary_client = TestClient(create_summary_app(ha.ctl))
    log_path = ha.path.parent / "log"

    def last_record():
        return json.loads(log_path.read_text(encoding="utf-8").splitlines()[-1])

    def summary_ac():
        return summary_client.get("/api/summary").json()["units"][0]

    # 1. partial
    ha.ac["state"] = "heat"
    ha.data["sensor.out"]["state"] = "28"
    ha.ai.evaluate_climate.return_value = decision(mode="cool", target_temperature=25, air_volume="low")
    ha.ctl.review_engine = fake_review()
    ha.responses = [200, 400]
    await ha.ctl.run_once(automatic=True)
    rec, unit = last_record(), summary_ac()
    assert rec["outcome"] == "partial" and rec["written"] == "partial"
    assert rec["applied"] == ["mode"] and rec["failed"] == ["temp"] and rec["dropped"] == {"volume": PREVIOUS}
    assert unit["outcome"] == "partial" and unit["problem"] is True

    # 2. unknown
    ha.ctl._last_control_snapshots.clear()
    ha.ac["state"] = "heat"
    ha.ai.evaluate_climate.return_value = decision(target_temperature=22)
    ha.ctl.review_engine = fake_review()
    ha.responses = [httpx.ReadTimeout("遅延")]
    await ha.ctl.run_once(automatic=True)
    rec, unit = last_record(), summary_ac()
    assert rec["outcome"] == "unknown" and rec["written"] == "unknown" and rec["unknown"] == ["temp"]
    assert unit["outcome"] == "unknown" and unit["problem"] is True

    # 3. skipped (stopped inside set_aircon_state before first POST)
    ha.ctl._last_control_snapshots.clear()
    ha.ac["state"] = "heat"
    ha.ai.evaluate_climate.return_value = decision(target_temperature=22, air_volume="low")
    ha.ctl.review_engine = fake_review(ReviewOutcome(status="ok", verdict="approve", model="m",
                                                    reasoning="22℃弱風にします", user_message_ja="22℃弱風にします"))
    orig_set_ac = ha.client.set_aircon_state

    def stop_before_first_post(ip, **kwargs):
        ha.ctl.set_auto_control(False)
        return orig_set_ac(ip, **kwargs)

    ha.client.set_aircon_state = stop_before_first_post
    ha.posts.clear()
    await ha.ctl.run_once(automatic=True)
    ha.client.set_aircon_state = orig_set_ac
    ha.ctl.set_auto_control(True)
    rec, unit = last_record(), summary_ac()
    assert not ha.posts
    assert rec["outcome"] == "skipped" and rec["written"] is False and rec["should_change"] is False
    assert rec["commands"] == {} and rec["message_ja"] == "自動運転が止められたため、操作しません"
    assert unit["outcome"] == "skipped" and unit["problem"] is False

    # 4. interrupted (stopped inside set_aircon_state after first POST)
    ha.ctl._last_control_snapshots.clear()
    ha.ac["state"] = "heat"
    ha.ac["attributes"]["temperature"] = 21
    ha.ac["attributes"]["fan_mode"] = "level_4"
    ha.ai.evaluate_climate.return_value = decision(mode="cool", target_temperature=25, air_volume="low")
    ha.ctl.review_engine = fake_review(ReviewOutcome(status="ok", verdict="approve", model="m",
                                                    reasoning="冷房25℃弱風にします", user_message_ja="冷房25℃弱風にします"))
    orig_post = ha.client.http.post

    def stop_after_first_post(*args, **kwargs):
        resp = orig_post(*args, **kwargs)
        ha.ctl.set_auto_control(False)
        return resp

    ha.client.http.post = stop_after_first_post
    ha.posts.clear()
    _, res_decision = await ha.ctl.run_once(automatic=True)
    ha.client.http.post = orig_post
    rec, unit = last_record(), summary_ac()
    assert len(ha.posts) == 1
    assert rec["outcome"] == "interrupted" and rec["written"] == "partial"
    assert rec["applied"] == ["mode"] and rec["dropped"] == {"temp": STOPPED, "volume": STOPPED}
    assert rec["commands"] == {"mode": "cool"}
    assert res_decision.commands.target_temperature is None and res_decision.commands.air_volume is None
    assert "25" not in rec["message_ja"] and "弱風" not in rec["message_ja"] and "中断" in rec["message_ja"]
    assert "25" not in rec["reasoning"] and "弱風" not in rec["reasoning"]
    assert unit["outcome"] == "interrupted" and unit["problem"] is False


async def test_interrupted_without_review(ha, monkeypatch):
    # レビューの無い経路でも、途中で止めたときは送っていない項目を判断の記録に残さない
    monkeypatch.setattr(settings, "review_enabled", False)
    monkeypatch.setattr("src.core.scheduler.is_sleep_time", lambda dt=None: False)
    ha.ctl.safety_guard.min_change_interval_seconds = 0
    ha.ctl.safety_guard.min_mode_change_interval_seconds = 0
    log_path = ha.path.parent / "log"
    ha.ac["state"] = "heat"
    ha.ac["attributes"]["temperature"] = 21
    ha.ac["attributes"]["fan_mode"] = "level_4"
    ha.data["sensor.out"]["state"] = "28"
    ha.ai.evaluate_climate.return_value = decision(mode="cool", target_temperature=25, air_volume="low")
    orig_post = ha.client.http.post

    def stop_after_first_post(*args, **kwargs):
        resp = orig_post(*args, **kwargs)
        ha.ctl.set_auto_control(False)
        return resp

    ha.client.http.post = stop_after_first_post
    ha.posts.clear()
    _, res = await ha.ctl.run_once(automatic=True)
    ha.client.http.post = orig_post
    rec = json.loads(log_path.read_text(encoding="utf-8").splitlines()[-1])
    assert len(ha.posts) == 1
    assert rec["outcome"] == "interrupted" and rec["commands"] == {"mode": "cool"}
    assert "中断" in rec["reasoning"] and "25" not in rec["reasoning"]
    assert res.commands.target_temperature is None and res.commands.air_volume is None
    assert ha.ctl.last_decisions[next(iter(ha.ctl.last_decisions))].commands.target_temperature is None


async def test_remember_reads_preserves_room_temp_on_empty_snapshots(ha):
    ha.layout.devices[1].is_primary_human_point = True
    ha.ac["attributes"]["current_temperature"] = 28.5
    ha.data["sensor.t"]["state"] = "22.5"
    await ha.ctl._snapshots()
    assert ha.ctl.units["ac"]["room_temp"] == 22.5
    await ha.service.status()
    assert ha.ctl.units["ac"]["room_temp"] == 22.5


async def test_ha_no_default_ip_fallback_and_strips_url_token(ha, monkeypatch):
    client = ha.connect(url="  http://test/  ", token="  secret\n ")
    assert client.get_aircon_state(AC).ip_address == AC

    monkeypatch.setattr(settings, "sharp_aircon_ip", AC)
    monkeypatch.setattr(settings, "sharp_air_purifier_ip", AP)
    no_ip_ac = ha.layout.devices[0].model_copy(update={"id": "ac_no_ip", "ip_address": None})
    no_ip_ap = ha.layout.devices[1].model_copy(update={"id": "ap_no_ip", "ip_address": ""})
    assert await ha.agg._collect(no_ip_ac) is None
    assert await ha.agg._collect(no_ip_ap) is None

    snap = (await ha.agg.collect_snapshots())[0]
    snap.aircon.ip_address = None
    assert await ha.ctl._device_unchanged(snap) is False


async def test_cancel_during_readback(ha, monkeypatch):
    ha.ac["state"] = "heat"
    ha.ai.evaluate_climate.return_value = decision(power="off")
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    confirm = ha.client._confirm

    def blocked_confirm(*args):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return confirm(*args)

    monkeypatch.setattr(ha.client, "_confirm", blocked_confirm)
    task = asyncio.create_task(ha.ctl.run_once(force=True))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert len(ha.posts) == 1
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
            assert ha.ctl._lock.locked() and not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not ha.ctl._lock.locked()
    assert "ac" in ha.ctl.last_change_times and "ac" in ha.ctl.last_mode_change_times
    assert ha.ctl.cache_generation == 1 and "ac" not in ha.agg._cache
    record = json.loads((ha.path.parent / "log").read_text(encoding="utf-8"))
    assert record["applied"] == ["power"] and record["confirmed"] is None
    assert ha.ctl.units["ac"]["outcome"] == "written"


@pytest.mark.parametrize("codes,outcome", [([400], "failed"), ([500], "unknown"), ([200, 400], "partial")])
async def test_tune_reports_result(ha, codes, outcome):
    ha.ac["state"] = "heat"
    ha.responses = codes.copy()
    ha.ai.evaluate_climate.return_value = decision(target_temperature=22, air_volume="high")
    answer = await ha.service.tune(force=True)
    assert answer["problem"] and answer["executed"] is False
    assert answer["commands_proposed"].air_volume == "high"
    assert answer["commands_applied"] == ({"target_temperature": 22} if outcome == "partial" else None)
    assert answer["result"] == answer["units"][0]["result"]
    assert answer["result"]["outcome"] == outcome == ha.ctl.units["ac"]["outcome"]
    assert answer["user_message"] != answer["decision"].user_message_ja


@pytest.mark.parametrize("adapter", [False, True])
async def test_purifier_stopped_before_post(ha, adapter, monkeypatch):
    monkeypatch.setattr(settings, "review_enabled", False)
    ha.ac["state"] = "heat"
    ha.ai.evaluate_climate.return_value = decision(air_volume="high", air_purifier_airflow="med")
    ac, fan = ha.client.set_aircon_state, ha.client.set_air_purifier_state

    def stop_after_ac(*args, **kwargs):
        result = ac(*args, **kwargs)
        if not adapter:
            ha.ctl.set_auto_control(False)
        return result

    def stop_in_fan(*args, **kwargs):
        ha.ctl.set_auto_control(False)
        return fan(*args, **kwargs)

    ha.client.set_aircon_state = stop_after_ac
    ha.client.set_air_purifier_state = stop_in_fan
    await ha.ctl.run_once(automatic=True)
    unit = ha.ctl.units["ap"]
    assert unit["decided_at"] and unit["outcome"] == "skipped" and not unit["problem"]
    assert len(ha.posts) == 1 and ha.ctl.units["ac"]["outcome"] == "interrupted"


@pytest.mark.parametrize("current,target,expected", [(22.5, 24, 23), (21.5, 19, 21), (17.5, 19, 19)])
async def test_fractional_temperature_step(ha, current, target, expected):
    ha.ac["state"] = "heat"
    ha.ac["attributes"]["temperature"] = current
    ha.ai.evaluate_climate.return_value = decision(target_temperature=target)
    await ha.ctl.run_once(force=True)
    assert ha.posts[0][1]["temperature"] == expected


def test_cli_tune_reports_failure(ha, monkeypatch, capsys):
    monkeypatch.setattr(cli, "build_controller", lambda mock: ha.ctl)
    ha.ac["state"] = "heat"
    ha.ai.evaluate_climate.return_value = decision(air_volume="high")
    ha.responses = [400]
    with pytest.raises(SystemExit) as exc:
        cli.main(["tune"])
    assert exc.value.code == 1
    assert json.loads(capsys.readouterr().out)[0]["result"]["outcome"] == "failed"


def test_app_js_unknown_mode_hint_and_outcome_labels():
    js = (Path(__file__).parents[1] / "src/web/static/app.js").read_text(encoding="utf-8")
    assert "JSON.stringify(units.map(a=>[a.device_id,a.name,a.ip_address,a.stale]))" in js
    assert "if(!result.problem){document.querySelector('input[name=feeling][value=clear]').checked=true;$('feedback-comment').value='';}" in js
    assert "notice(result.problem?result.user_message" in js
    assert "a.mode_known===false?'不明'" in js
    assert "createElement('small')" in js and "mode-stop-hint" in js
    assert "form.querySelector('.fields').append(hint)" in js
    for outcome in ("partial", "unknown", "unconfirmed", "interrupted", "failed"):
        assert f"{outcome}:" in js
    assert "OUTCOME_LABELS[r.outcome]" in js


def test_cli_control_exits_nonzero_on_problem(ha, monkeypatch, capsys):
    ha.ac["state"] = "heat"
    monkeypatch.setattr(cli, "build_controller", lambda mock_mode=False, layout_path=None: ha.ctl)

    cli.main(["control", "--temp", "22"])
    out = json.loads(capsys.readouterr().out)
    assert out["outcome"] == "written" and out["problem"] is False

    ha.responses = [400]
    with pytest.raises(SystemExit) as exc:
        cli.main(["control", "--temp", "23"])
    assert exc.value.code == 1
    out = json.loads(capsys.readouterr().out)
    assert out["outcome"] == "failed" and out["problem"] is True


def test_ha_token_never_leaks(tmp_path, monkeypatch, caplog):
    token = "ha-secret-token-never-leak-98765"
    log_path = tmp_path / "decisions.jsonl"
    monkeypatch.setattr(settings, "decision_log_path", str(log_path))
    monkeypatch.setattr(settings, "layout_file_path", tmp_path / "layout.json")
    monkeypatch.setattr(settings, "review_enabled", False)
    env = HA(tmp_path / "modes.json", token=token)
    env.ac["state"] = "heat"

    with caplog.at_level("DEBUG"):
        env.get_responses = [httpx.Response(401, text="Unauthorized")]
        with pytest.raises(httpx.HTTPStatusError):
            env.client.get_aircon_state(AC)

        with TestClient(create_app(env.ctl)) as web:
            env.responses = [httpx.Response(401, text="Unauthorized"), 500]
            r1 = web.post("/api/aircon/control", json=dict(target_temperature=23))
            r2 = web.post("/api/aircon/control", json=dict(target_temperature=23))
            env.ai.evaluate_climate.return_value = decision(target_temperature=22)
            env.responses = [httpx.ConnectTimeout("timeout")] * 2
            r3 = web.post("/api/ai/tune")
            r4 = web.get("/api/status")
            r5 = web.get("/api/decisions")
        summary_resp = TestClient(create_summary_app(env.ctl)).get("/api/summary")

    assert token not in caplog.text
    for resp in (r1, r2, r3, r4, r5, summary_resp):
        assert token not in resp.text
    assert log_path.exists()
    assert token not in log_path.read_text(encoding="utf-8")


def test_default_interval_matches_config():
    root = Path(__file__).parents[1]
    assert "AUTO_TUNE_INTERVAL_MINUTES=30" in (root / ".env.example").read_text(encoding="utf-8")
    assert "${AUTO_TUNE_INTERVAL_MINUTES:-30}" in (root / "entrypoint.sh").read_text(encoding="utf-8")


@pytest.mark.parametrize("mode,current,target,expected", [
    # 範囲の中: 向きを守り今の値から 1℃ 以内の整数。変えないほうが target に近い（同じ）なら変えない
    ("heat", 22.5, 22.5, None), ("heat", 22.5, 22.7, None), ("heat", 22.2, 22.1, None),
    ("heat", 22.5, 22.3, None), ("heat", 22.5, 23, 23), ("heat", 22.5, 22, 22),
    ("heat", 22.2, 23.5, 23), ("heat", 22.8, 22.0, 22), ("heat", 22.8, 22.4, None), ("cool", 28.5, 29, None), ("cool", 28.5, 27, 28),
    # 今の値が整数（ECHONET と同じ）
    ("heat", 22, 22.3, None), ("heat", 22, 22.7, 23), ("heat", 22, 25, 23),
    # 範囲の外: 1℃ 以内で範囲に入れるならそれ、届かなければ範囲の端
    ("heat", 18.5, 19.5, 19), ("heat", 18.6, 19.6, 19), ("cool", 23.6, 24.6, 24), ("heat", 17.5, 19, 19),
    ("heat", 25, 22, 24), ("heat", 25.7, 22, 24),
    # 今の値が分からないときは、切り替えでなければ変えない
    ("heat", None, 22.7, None), ("heat", float("nan"), 22.7, None),
    # cool から heat への切り替え: 新しいモードの絶対値（範囲の中の整数）
    ("cool", 26, 22.3, 22), ("cool", 26, 22.5, 23),
])
async def test_guard_integer_temperature(ha, monkeypatch, mode, current, target, expected):
    monkeypatch.setattr("src.core.scheduler.is_cold_season", lambda snapshot: False)
    ha.ac["state"] = mode
    snap = (await ha.agg.collect_snapshots())[0]
    snap.aircon.target_temperature = current
    switch = "heat" if mode == "cool" and target < 24 else None
    result, _ = ha.ctl._guard(decision(mode=switch, target_temperature=target), snap, "ac", True)
    assert result.commands.target_temperature == expected
    assert result.should_change == (expected is not None)


@pytest.mark.parametrize("failure", [False, True])
async def test_shutdown_during_post(ha, monkeypatch, failure):
    ha.ac["state"] = "heat"
    ha.ai.evaluate_climate.return_value = decision(air_volume="low", air_purifier_airflow="med")
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    post = ha.client.http.post

    def blocked(*args, **kwargs):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        if failure:
            raise RuntimeError("private")
        return post(*args, **kwargs)

    monkeypatch.setattr(ha.client.http, "post", blocked)
    before = asyncio.all_tasks()
    task = asyncio.create_task(ha.ctl.run_once(force=True))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        for pending in asyncio.all_tasks() - before:
            pending.cancel()
        await asyncio.sleep(0)
        assert ha.ctl._lock.locked()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    record = json.loads((ha.path.parent / "log").read_text(encoding="utf-8"))
    assert "purifier.volume" in record["dropped"]
    # 取り消しで送らなかった空清の項目は、判断の記録の commands にも残さない
    assert "air_purifier_airflow" not in (record.get("commands") or {})
    if not failure:
        assert ha.ctl.last_decisions["ac"].commands.air_purifier_airflow is None
    if failure:
        assert record["error"] == "RuntimeError" and "ac" not in ha.ctl.last_decisions
    else:
        assert record["applied"] == ["volume"] and record["outcome"] == "interrupted"
        assert "ac" in ha.ctl.last_change_times and len(ha.posts) == 1


@pytest.mark.parametrize("review", [False, True])
async def test_cancel_after_stop(ha, monkeypatch, review):
    monkeypatch.setattr(settings, "review_enabled", review)
    monkeypatch.setattr("src.core.scheduler.is_sleep_time", lambda dt=None: False)
    ha.ac["state"] = "heat"
    ha.data["sensor.out"]["state"] = "28"
    ha.ai.evaluate_climate.return_value = decision(mode="cool", target_temperature=25)
    ha.ctl.review_engine = fake_review(ReviewOutcome(status="ok", verdict="approve", model="m"))
    post, confirm = ha.client.http.post, ha.client._confirm
    loop, entered = asyncio.get_running_loop(), asyncio.Event()

    def stop(*args, **kwargs):
        response = post(*args, **kwargs)
        ha.ctl.set_auto_control(False)
        return response

    def signal(*args):
        loop.call_soon_threadsafe(entered.set)
        return confirm(*args)

    ha.client.poll_interval = 4
    monkeypatch.setattr(ha.client.http, "post", stop)
    monkeypatch.setattr(ha.client, "_confirm", signal)
    task = asyncio.create_task(ha.ctl.run_once(automatic=True))
    await asyncio.wait_for(entered.wait(), 3)
    task.cancel()
    done, _ = await asyncio.wait({task}, timeout=1)
    assert task in done and task.cancelled()
    record = json.loads((ha.path.parent / "log").read_text(encoding="utf-8"))
    assert record["commands"] == {"mode": "cool"} and record["confirmed"] is None
    assert ha.ctl.last_decisions["ac"].commands.target_temperature is None
    if review:
        assert "中断" in record["message_ja"]
