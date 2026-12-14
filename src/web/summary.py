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
        last = max((t for t in (controller.last_cycle, controller.last_read_cycle) if t is not None), default=None)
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
    async def run(server):
        # uvicorn は起動に失敗すると SystemExit を投げる。タスクの外へ抜けないよう、通常の例外に変える。
        try:
            return await server.serve()
        except SystemExit as e:
            raise RuntimeError(f"待受の起動に失敗しました（終了コード {e.code}）") from e

    ui_task = asyncio.create_task(run(ui))
    summary_task = asyncio.create_task(run(summary))
    done, pending = set(), {ui_task, summary_task}
    normal_exit = False
    try:
        done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
        normal_exit = ui_task in done and summary_task not in done and ui.started and ui.should_exit
    finally:
        ui.should_exit = True
        summary.should_exit = True
        if pending:
            try:
                await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=10)
            except asyncio.TimeoutError:
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
            except asyncio.CancelledError:
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                raise
    for task in (summary_task, ui_task):
        if task in done and not task.cancelled() and (exc := task.exception()) is not None:
            raise exc
    if not normal_exit:
        raise RuntimeError("待受が終了しました")
