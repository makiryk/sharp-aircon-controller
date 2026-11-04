"""Launch: python -m src.web.app [--mock] [--host 127.0.0.1] [--port 8000] [--auto-interval 10]."""
import argparse
import asyncio
import logging
import math
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Request
from pydantic import BaseModel, StrictBool
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from src.core.interface_service import InterfaceService, build_interface_controller, layout_path
from src.core.scheduler import AutoAirconController
from src.domain.aircon import AirconControlCommand
from src.domain.layout import FloorMapLayout

STATIC = Path(__file__).parent / "static"
logger = logging.getLogger(__name__)


class AIControlRequest(BaseModel):
    enabled: StrictBool


def create_app(controller: Optional[AutoAirconController] = None, mock_mode: bool = False,
               auto_interval_minutes: Optional[float] = None) -> FastAPI:
    """auto_interval_minutes を指定すると、自動運転ループをこのプロセス内で動かす。

    手動操作と自動運転を同じプロセス・同じコントローラーに置くことで、変更履歴（チャタリング防止）、
    制御の排他、UDP 3610 の利用、レイアウトの更新が一つにまとまる。別プロセスの daemon と併用しない。
    """
    if auto_interval_minutes is not None and not (math.isfinite(auto_interval_minutes) and auto_interval_minutes > 0):
        # Fail at startup: otherwise the web UI would run while auto control silently never starts.
        raise ValueError("自動運転の間隔は正の有限値（分）で指定してください（0 で無効）")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        stop, task = asyncio.Event(), None
        if auto_interval_minutes:
            logger.info("自動運転ループを開始します（%s 分間隔）", auto_interval_minutes)
            task = asyncio.create_task(app.state.controller.start_loop(auto_interval_minutes, stop))
        yield
        if task:
            stop.set()
            await task

    app = FastAPI(title="SHARP 空間コンフォート", lifespan=lifespan)
    app.state.controller = controller if controller is not None else build_interface_controller(mock_mode)
    service = InterfaceService(app.state.controller)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.exception_handler(ValueError)
    async def invalid_request(request: Request, exc: ValueError):
        return JSONResponse(status_code=422, content={"detail": str(exc)})

    @app.exception_handler(RuntimeError)
    @app.exception_handler(OSError)
    async def unavailable(request: Request, exc: Exception):
        logger.exception("機器・サービス処理に失敗しました")
        return JSONResponse(status_code=503, content={"detail": "機器・サービスに接続できません。設定と接続を確認してください"})

    @app.get("/")
    async def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/api/layout")
    async def get_layout():
        return FloorMapLayout.model_validate_json(layout_path().read_text(encoding="utf-8"))

    @app.post("/api/layout")
    async def save_layout(layout: FloorMapLayout):
        return await service.save_layout(layout)

    @app.get("/api/status")
    async def status():
        return await service.status()

    @app.post("/api/aircon/control")
    async def control(command: AirconControlCommand, device_id: Optional[str] = None):
        """device_id（クエリ）で対象のエアコンを指定する。1台だけなら省略できる。"""
        return await service.control(command, device_id)

    @app.get("/api/ai/control")
    async def get_ai_control():
        return {"enabled": service.controller.auto_control_enabled}

    @app.post("/api/ai/control")
    async def set_ai_control(body: AIControlRequest):
        return service.set_auto_control(body.enabled)

    @app.post("/api/ai/tune")
    async def tune():
        return await service.tune(force=True)

    return app


if __name__ == "__main__":
    import uvicorn
    parser = argparse.ArgumentParser(description="フロアマップUI")
    parser.add_argument("--mock", action="store_true")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--auto-interval", type=float, default=0,
                        help="通常時間帯の自動運転間隔（分）。就寝時間帯は SLEEP_AUTO_TUNE_INTERVAL_MINUTES を使用。0 なら自動運転しない")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    uvicorn.run(create_app(mock_mode=args.mock,
                           auto_interval_minutes=None if args.auto_interval == 0 else args.auto_interval),
                host=args.host, port=args.port)
