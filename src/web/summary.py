"""HA から参照する読み取り専用の待受。"""
import asyncio
from contextlib import nullcontext
from datetime import datetime, timedelta

import uvicorn
from fastapi import FastAPI

from src.config import settings
from src.core.scheduler import JST


def create_summary_app(controller):
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, redirect_slashes=False)
    controller.summary_review = controller.review_status()

    @app.get("/api/summary")
    async def summary():
        now = datetime.now(JST)
        enabled = controller.auto_control_enabled
        last = controller.last_cycle if enabled else controller.last_read_cycle
        alive = last is not None and now - last < timedelta(minutes=2 * controller.cycle_minutes)
        units = []
        for device in controller.aggregator.layout.devices:
            if device.type not in ("sharp_aircon", "sharp_air_purifier"):
                continue
            row = controller.units.get(device.id, {})
            units.append(dict(id=device.id, name=device.name, read_at=row.get("read_at"),
                              read_ok=row.get("read_ok"), is_on=row.get("is_on"), mode=row.get("mode"),
                              target=row.get("target"), room_temp=row.get("room_temp"),
                              decided_at=row.get("decided_at"), outcome=row.get("outcome"),
                              problem=row.get("problem", False) or row.get("read_ok") is False,
                              message=row.get("message", "")))
        review = controller.summary_review
        return dict(generated_at=now, auto_control_enabled=enabled, loop_alive=alive, units=units,
                    review={k: review[k] for k in ("remaining_today", "month_left_jpy")})

    return app


class SummaryServer(uvicorn.Server):
    # 終了シグナルは UI 側がまとめて受ける。
    def capture_signals(self):
        return nullcontext()

    def install_signal_handlers(self):
        pass


async def serve(app, host, port):
    ui = uvicorn.Server(uvicorn.Config(app, host=host, port=port))
    summary = SummaryServer(uvicorn.Config(create_summary_app(app.state.controller),
                                           host=settings.web_summary_host, port=settings.web_summary_port))
    task = asyncio.create_task(summary.serve())
    try:
        await ui.serve()
    finally:
        summary.should_exit = True
        await task
