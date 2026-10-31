"""Launch: python -m src.web.app [--mock] [--host 127.0.0.1] [--port 8000]."""
import argparse
import logging
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from src.core.interface_service import InterfaceService, build_interface_controller, layout_path
from src.core.scheduler import AutoAirconController
from src.domain.aircon import AirconControlCommand
from src.domain.layout import FloorMapLayout

STATIC = Path(__file__).parent / "static"
logger = logging.getLogger(__name__)


def create_app(controller: Optional[AutoAirconController] = None, mock_mode: bool = False) -> FastAPI:
    app = FastAPI(title="SHARP 空間コンフォート")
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
    args = parser.parse_args()
    uvicorn.run(create_app(mock_mode=args.mock), host=args.host, port=args.port)
