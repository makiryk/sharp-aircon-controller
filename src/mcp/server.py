"""stdio MCP server: python -m src.mcp.server [--mock]."""
import argparse
import sys
from pathlib import Path
from typing import Optional

if __package__ in (None, ""):
    # Remove the script directory to avoid shadowing the official `mcp` package.
    sys.path.pop(0)
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from fastapi.encoders import jsonable_encoder
from mcp.server.fastmcp import FastMCP
from src.config import settings
from src.core.interface_service import InterfaceService, build_interface_controller
from src.domain.aircon import AirconControlCommand


def create_server(controller=None, mock_mode=False) -> FastMCP:
    server = FastMCP("sharp-aircon-controller")
    # Defer initialization until a tool is invoked; discovery needs no device credentials.
    service = None

    def operations():
        nonlocal service
        if service is None:
            service = InterfaceService(controller if controller is not None else build_interface_controller(mock_mode))
        return service

    @server.tool()
    async def get_climate_metrics() -> dict:
        """全センサーの温湿度、居住域温湿度・DI、成層化度を取得します。"""
        snapshot = (await operations().status())["snapshot"]
        data = jsonable_encoder(snapshot)
        for key in ("aircon", "aircons", "air_purifier"):
            data.pop(key, None)
        data["summary"] = f"居住域 {snapshot.human_zone_temp:.1f}℃ / {snapshot.human_zone_humidity:.0f}% / DI {snapshot.human_zone_di:.1f}"
        for sensor in data["sensors"]:
            sensor.update(id=sensor["device_id"], discomfort_index=sensor["heat_index"],
                          is_human_zone=sensor["is_human_point"], location=f'{sensor["height_level"]} ({sensor["height_meters"]}m)')
        return data

    @server.tool()
    async def get_aircon_state() -> dict:
        """エアコン（複数台は aircons）と空気清浄機の現在の運転状態を取得します。"""
        snapshot = (await operations().status())["snapshot"]
        units = [{**jsonable_encoder(a), "power": "on" if a.is_on else "off"}
                 for a in (snapshot.aircons or [snapshot.aircon])]
        return {**units[0], "aircons": units, "air_purifier": jsonable_encoder(snapshot.air_purifier)}

    @server.tool()
    async def set_aircon_mode(power: Optional[str] = None, mode: Optional[str] = None,
                              temperature: Optional[float] = None, air_volume: Optional[str] = None,
                              air_direction: Optional[str] = None, device_id: Optional[str] = None) -> dict:
        """エアコンを設定。複数台あるときは device_id（get_aircon_state の aircons[].device_id）が必須。
        HA 経由で停止中にモードを指定するときは power="on" も指定してください。温度は18〜30℃の整数、upperはhorizontalに変換します。"""
        command = AirconControlCommand(power=power, mode=mode, target_temperature=temperature,
                                       air_volume=air_volume, air_direction=air_direction)
        return jsonable_encoder(await operations().control(command, device_id))

    @server.tool()
    async def get_floor_map() -> dict:
        """現在の部屋サイズ、家具・機器配置を取得します。"""
        return operations().controller.aggregator.layout.model_dump(mode="json")

    @server.tool()
    async def run_ai_auto_tune(force: bool = False, feeling: Optional[str] = None,
                               comment: Optional[str] = None, room: Optional[str] = None) -> dict:
        """AIによる診断と最適化制御を実行。forceは変更間隔制限を省略します。提案はcommands_proposed、受付結果はunitsごとのresultを参照。problemが真なら問題あり。"""
        return jsonable_encoder(await operations().tune(force=force, user_feedback=
            {"feeling": feeling, "comment": comment} if feeling or comment else None, room=room))

    @server.tool()
    async def aircon_plasmacluster(action: str, device_id: Optional[str] = None) -> dict:
        """プラズマクラスターをon/offに設定。複数台はdevice_id必須。"""
        return jsonable_encoder(await operations().control(AirconControlCommand(plasmacluster=action), device_id))

    @server.tool()
    async def purifier_humidify(action: str) -> dict:
        """空気清浄機の加湿をon/offに設定します。"""
        return jsonable_encoder(await operations().control(AirconControlCommand(purifier_humidification=action)))

    @server.tool()
    async def purifier_mode(mode: str) -> dict:
        """空気清浄機のauto/sleep/pollen/quiet/medium/high/effectiveモードを設定します。"""
        return jsonable_encoder(await operations().control(AirconControlCommand(purifier_mode=mode)))

    server.tool(name="diagnose_and_tune")(run_ai_auto_tune)
    return server


mcp = create_server()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="SHARP MCP stdioサーバー")
    parser.add_argument("--mock", action="store_true")
    args = parser.parse_args()
    controller = None
    if settings.device_backend == "homeassistant" and not (args.mock or settings.mock_mode):
        controller = build_interface_controller()
    create_server(controller=controller, mock_mode=args.mock).run(transport="stdio")
