"""配備のときに VM で .env と間取りを HA 経由の形にする deploy/vm_config.py。"""
import importlib.util
import io
import json
from pathlib import Path

import pytest

from src.adapters.homeassistant.client import DOMAINS, HomeAssistantClient
from src.domain.layout import FloorMapLayout

DEPLOY = Path(__file__).resolve().parent.parent / "deploy"
spec = importlib.util.spec_from_file_location("vm_config", DEPLOY / "vm_config.py")
vm_config = importlib.util.module_from_spec(spec)
spec.loader.exec_module(vm_config)
ENTITIES = json.loads((DEPLOY / "ha_entities.json").read_text(encoding="utf-8"))


@pytest.fixture
def root(tmp_path, monkeypatch):
    (tmp_path / "data").mkdir()
    (tmp_path / "deploy").mkdir()
    (tmp_path / "deploy/ha_entities.json").write_text(json.dumps(ENTITIES), encoding="utf-8")
    (tmp_path / ".env").write_text("GEMINI_API_KEY=g=1\nHA_TOKEN=old\nDEVICE_BACKEND=echonet\n# メモ\n", encoding="utf-8")
    devices = [dict(id=k, type="sharp_air_purifier" if "fan" in v else "sharp_aircon", name=k, x=1, y=1,
                    ip_address=f"127.0.0.{i}") for i, (k, v) in enumerate(ENTITIES.items(), 1)]
    devices.append(dict(id="m", type="switchbot_meter", name="m", x=1, y=1, device_id="d"))
    (tmp_path / "data/layout.json").write_text(json.dumps(dict(devices=devices)), encoding="utf-8")
    return tmp_path


def run(root, monkeypatch, token=""):
    monkeypatch.setattr("sys.stdin", io.StringIO(token))
    assert vm_config.main([str(root), "http://ha", "192.0.2.1", "8001"]) == 0


def test_env_and_layout(root, monkeypatch, capsys):
    run(root, monkeypatch)
    run(root, monkeypatch)  # 何度行っても同じ
    assert (root / ".env").read_text(encoding="utf-8").splitlines() == [
        "GEMINI_API_KEY=g=1", "HA_TOKEN=old", "# メモ", "DEVICE_BACKEND=homeassistant", "HA_URL=http://ha",
        "WEB_SUMMARY_HOST=192.0.2.1", "WEB_SUMMARY_PORT=8001"]
    layout = FloorMapLayout.model_validate_json((root / "data/layout.json").read_text(encoding="utf-8"))
    assert len(HomeAssistantClient.build_table(layout)) == 3
    assert all(set(row) <= set(DOMAINS) for row in ENTITIES.values())
    run(root, monkeypatch, "new\n")
    assert (root / ".env").read_text(encoding="utf-8").count("HA_TOKEN=") == 1
    assert "HA_TOKEN=new" in (root / ".env").read_text(encoding="utf-8")
    assert "new" not in capsys.readouterr().out


def test_rejects_other_devices_and_bad_token(root, monkeypatch):
    with pytest.raises(SystemExit, match="空白"):
        run(root, monkeypatch, "a b")
    layout = json.loads((root / "data/layout.json").read_text(encoding="utf-8"))
    layout["devices"][0]["id"] = "other"
    (root / "data/layout.json").write_text(json.dumps(layout), encoding="utf-8")
    with pytest.raises(SystemExit, match="違います"):
        run(root, monkeypatch)


def test_report():
    def unit(key, **kw):
        return dict(dict(device_id=key, name=key, stale=False, is_on=True, operation_mode="heat",
                         target_temperature=21, internal_temperature=22), **kw)
    living, bedroom = unit("sharp_aircon_living"), unit("sharp_aircon_bedroom")
    purifier = dict(stale=False, is_on=True, temperature=23, humidity=40)

    def ok(*aircons, purifier=purifier):
        return vm_config.report(dict(aircons=list(aircons), air_purifier=purifier), ENTITIES)
    assert ok(living, bedroom)
    assert not ok(living) and not ok(living, living) and not ok()
    assert not ok(living, unit("sharp_aircon_bedroom", stale=True))
    assert not ok(living, bedroom, purifier=None) and not ok(living, bedroom, purifier=dict(purifier, stale=True))


def test_summary():
    def ok(alive=True, drop=0, **kw):
        units = [dict(dict(id=k, name=k, read_ok=True, is_on=None, mode=None, target=None, message=""), **kw) for k in ENTITIES]
        return vm_config.report_summary(dict(auto_control_enabled=True, loop_alive=alive, units=units[drop:]), ENTITIES)
    assert ok()
    assert not ok(alive=False) and not ok(drop=1) and not ok(read_ok=None) and not ok(read_ok=False)
