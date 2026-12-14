import json
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp.exceptions import ToolError

from src.config import settings
from src.core.interface_service import build_interface_controller
from src.mcp.server import create_server


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "layout_file_path", tmp_path / "layout.json")
    controller = build_interface_controller(mock_mode=True)
    controller.echonet_client.set_aircon_state = Mock(wraps=controller.echonet_client.set_aircon_state)
    return create_server(controller), controller


def structured(result):
    if isinstance(result, dict):
        return result
    if isinstance(result, tuple):
        return result[1]
    return json.loads(result[0].text)


async def test_tool_discovery_and_schemas(server):
    mcp, _ = server
    tools = {t.name: t for t in await mcp.list_tools()}
    assert set(tools) == {"get_climate_metrics", "get_aircon_state", "set_aircon_mode", "get_floor_map", "run_ai_auto_tune", "diagnose_and_tune", "aircon_plasmacluster", "purifier_humidify", "purifier_mode"}
    assert set(tools["set_aircon_mode"].inputSchema["properties"]) == {"power", "mode", "temperature", "air_volume", "air_direction", "device_id"}
    assert tools["run_ai_auto_tune"].inputSchema["properties"]["force"]["default"] is False


async def test_all_tools(server):
    mcp, controller = server
    metrics = structured(await mcp.call_tool("get_climate_metrics", {}))
    assert len(metrics["sensors"]) == 3
    assert metrics["summary"]
    assert metrics["vertical_temp_diff"] > 0
    assert metrics["sensors"][0]["discomfort_index"] > 0
    state = structured(await mcp.call_tool("get_aircon_state", {}))
    assert state["operation_mode"] == "cool"
    assert state["power"] == "on"
    assert state["air_purifier"]["humidity"] == 55
    layout = structured(await mcp.call_tool("get_floor_map", {}))
    assert layout == controller.aggregator.layout.model_dump()
    result = structured(await mcp.call_tool("set_aircon_mode", {"power":"off", "temperature":26}))
    assert result["success"]
    controller.echonet_client.set_aircon_state.assert_called_once_with(
        "", power="off", mode=None, temp=26, volume=None, direction=None)
    controller.run_all = AsyncMock(wraps=controller.run_all)
    tune = structured(await mcp.call_tool("run_ai_auto_tune", {}))
    controller.run_all.assert_awaited_once_with(force=False)
    assert tune["reasoning"]
    assert tune["user_message"]
    await mcp.call_tool("run_ai_auto_tune", {"force":True})
    assert controller.run_all.call_args.kwargs == {"force":True}


async def test_mcp_feedback_alias(server):
    mcp, controller = server
    controller.ai_engine.evaluate_climate = AsyncMock(wraps=controller.ai_engine.evaluate_climate)
    result = structured(await mcp.call_tool("diagnose_and_tune", {"feeling": "cold", "comment": "寒い"}))
    assert controller.ai_engine.evaluate_climate.call_args.kwargs["user_preference"] == {
        "feeling": "cold", "comment": "寒い"}
    assert "ユーザーフィードバック" in result["reasoning"]


@pytest.mark.parametrize("values", [{"mode":"invalid"}, {"temperature":26.5}, {"temperature":100}])
async def test_rejected_control(server, values):
    mcp, controller = server
    with pytest.raises(ToolError, match="Invalid|整数"):
        await mcp.call_tool("set_aircon_mode", values)
    controller.echonet_client.set_aircon_state.assert_not_called()


@pytest.mark.parametrize("entry", [["-m", "src.mcp.server"], ["src/mcp/server.py"]])
async def test_stdio_real_client_handshake(entry, tmp_path):
    root = Path(__file__).resolve().parents[1]
    # 実データの data/layout.json（部屋の数は利用者が変える）ではなく、同梱の見本の間取りで動かす
    env = {**os.environ, "LAYOUT_FILE_PATH": str(tmp_path / "layout.json")}
    params = StdioServerParameters(command=sys.executable, args=[*entry,"--mock"], cwd=str(root), env=env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            assert len(tools.tools) == 9
            result = await session.call_tool("get_climate_metrics", {})
            assert not result.isError
            assert len(json.loads(result.content[0].text)["sensors"]) == 3


@pytest.mark.parametrize("tool,args,field,value", [
    ("aircon_plasmacluster", {"action": "on"}, "plasmacluster", "on"),
    ("purifier_humidify", {"action": "off"}, "humidification", "off"),
    ("purifier_mode", {"mode": "effective"}, "mode", "effective")])
async def test_new_control_tools(server, tool, args, field, value):
    mcp, controller = server
    controller.echonet_client.set_air_purifier_state = Mock(wraps=controller.echonet_client.set_air_purifier_state)
    result = structured(await mcp.call_tool(tool, args))
    assert result["success"]
    mock = controller.echonet_client.set_aircon_state if tool == "aircon_plasmacluster" else controller.echonet_client.set_air_purifier_state
    assert mock.call_args.kwargs[field] == value
