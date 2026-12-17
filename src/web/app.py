"""Launch: python -m src.web.app [--mock] [--host 127.0.0.1] [--port 8000] [--auto-interval 10]."""
import argparse
import asyncio
import logging
import math
import re
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Request
from pydantic import BaseModel, StrictBool
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.requests import ClientDisconnect

from src.adapters.weather.client import fetch_weather, lookup_postal_code, normalize_postal
from src.config import settings
from src.core.decision_log import MAX_LIMIT as MAX_DECISIONS, read_decisions
from src.core.interface_service import InterfaceService, build_interface_controller, layout_path
from src.core.scheduler import KNOWN_ERRORS, AutoAirconController
from src.domain.aircon import AirconControlCommand, UserFeedback
from src.domain.layout import FloorMapLayout
from src.web.alexa_verify import MAX_BODY_BYTES, AlexaVerificationError, AlexaVerifier

STATIC = Path(__file__).parent / "static"
# Older lines kept str(exc); pass on only our fixed messages (KNOWN_ERRORS) or a bare exception type name.
SAFE_TYPE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,60}(Error|error|Exception|Timeout)|Exception")
logger = logging.getLogger(__name__)


class TuneRequest(BaseModel):
    room: Optional[str] = None
    user_feedback: Optional[UserFeedback] = None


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
    app.state.alexa_verifier = AlexaVerifier(settings.alexa_skill_id)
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

    @app.get("/api/location/lookup")
    async def lookup_location(postal: str):
        """郵便番号から住所と座標を検索する（保存はレイアウト保存で行う）。"""
        if normalize_postal(postal) is None:
            raise ValueError("郵便番号は7桁の数字で入力してください（例: 100-0001）")
        found = await asyncio.to_thread(lookup_postal_code, postal)
        if found is None:
            return JSONResponse(status_code=404, content={"detail": "該当する住所を取得できませんでした。郵便番号と通信環境を確認してください"})
        return found

    @app.get("/api/weather")
    async def get_weather():
        """layout.location の座標における現在の外気・天気。未設定・取得失敗は weather: null。"""
        location = service.controller.aggregator.layout.location
        if location.latitude is None or location.longitude is None:
            return {"configured": False, "weather": None, "location": location}
        weather = await asyncio.to_thread(fetch_weather, location.latitude, location.longitude)
        if weather is not None:
            weather = replace(weather, location_name=f"{location.prefecture}{location.city}")
        return {"configured": True, "weather": weather, "location": location}

    @app.get("/api/status")
    async def status():
        return await service.status()

    @app.get("/api/decisions")
    async def decisions(limit: int = 50, device: Optional[str] = None):
        """自動制御の判断の記録（新しい順）と、レビューの状態（docs/ai_decision_spec.md 5.6）。"""
        controller = service.controller
        if device is not None and device not in {d.id for d in controller.aggregator.layout.devices}:
            raise ValueError("間取りにない機器です")
        if not 1 <= limit <= MAX_DECISIONS:
            raise ValueError(f"limit は 1〜{MAX_DECISIONS} で指定してください")
        records = await asyncio.to_thread(read_decisions, settings.decision_log_path, limit, device)
        for record in records:  # older lines may hold a raw exception text (addresses); keep only a plain label
            error = record.get("error")
            if isinstance(error, str) and error not in KNOWN_ERRORS and not SAFE_TYPE_NAME.fullmatch(error):
                record["error"] = "error"
        return {"records": records, "review": controller.review_status()}

    @app.post("/api/aircon/control")
    async def control(command: AirconControlCommand, device_id: Optional[str] = None):
        """device_id（クエリ）で対象のエアコンを指定する。1台だけなら省略できる。"""
        result = await service.control(command, device_id)
        if result["outcome"] == "failed":
            from fastapi.encoders import jsonable_encoder
            return JSONResponse(status_code=503, content=jsonable_encoder(dict(result, detail=result["message"])))
        return result

    @app.get("/api/ai/control")
    async def get_ai_control():
        return {"enabled": service.controller.auto_control_enabled}

    @app.post("/api/ai/control")
    async def set_ai_control(body: AIControlRequest):
        return service.set_auto_control(body.enabled)

    @app.post("/api/ai/tune")
    async def tune(body: Optional[TuneRequest] = None):
        return await service.tune(force=True, user_feedback=body.user_feedback.model_dump(exclude_unset=True) if body and body.user_feedback is not None else None, room=body.room if body else None)

    @app.post("/api/alexa/skill")
    async def alexa_skill(http_request: Request):
        # この受け口だけは Cloudflare Access のログインを通らずに外から届くので、ここで送り主を確かめる
        raw = bytearray()
        try:
            async for chunk in http_request.stream():
                raw.extend(chunk)
                if len(raw) > MAX_BODY_BYTES:
                    raise AlexaVerificationError("本文が大きすぎます")
            body = await http_request.app.state.alexa_verifier.verify(http_request.headers, bytes(raw))
        except (AlexaVerificationError, ClientDisconnect) as exc:
            logger.warning("Alexa の受け口で要求を拒みました: %s", str(exc) or type(exc).__name__)
            return JSONResponse(status_code=400, content={"detail": "Bad Request"})

        def response(text, end=True):
            return {"version": "1.0", "response": {
                "outputSpeech": {"type": "PlainText", "text": text}, "shouldEndSession": end}}

        request = body.get("request")
        if not isinstance(request, dict):
            return response("リクエストを確認できませんでした。")
        kind = request.get("type")
        if kind == "LaunchRequest":
            return response("空間コンフォート、おうちAIです。温度の確認や、寒い・暑いなどの体感を伝えてください。", False)
        if kind == "SessionEndedRequest":
            return {"version": "1.0", "response": {}}
        intent = request.get("intent") or {}
        if not isinstance(intent, dict):
            return response("操作を確認できませんでした。")
        name = intent.get("name")
        slots = intent.get("slots") or {}
        def slot(key):
            value = slots.get(key, {}) if isinstance(slots, dict) else {}
            value = value.get("value") if isinstance(value, dict) else None
            return value.strip() or None if isinstance(value, str) else None
        try:
            if name == "ComfortFeedbackIntent":
                feelings = {"寒い": "cold", "暑い": "hot", "蒸し暑い": "humid", "じめじめする": "humid",
                            "風が当たる": "breeze_annoying", "静かにして": "too_loud", "うるさい": "too_loud"}
                feeling = feelings.get(slot("feeling"))
                if not feeling:
                    return response("寒い、暑い、蒸し暑い、風が当たる、静かにして、のいずれかを伝えてください。", False)
                result = await service.tune(force=True, user_feedback=UserFeedback(feeling=feeling, room=slot("room")).model_dump())
                return response(("AI診断で設定に問題がありました。" if result["problem"] else "") + result["user_message"])
            if name in ("HumidifierIntent", "PlasmaclusterIntent"):
                action = {"つけて": "on", "オン": "on", "入れて": "on", "on": "on",
                          "消して": "off", "オフ": "off", "止めて": "off", "off": "off"}.get(slot("action"))
                if not action:
                    return response("つけて、または消して、と伝えてください。", False)
                field = "purifier_humidification" if name == "HumidifierIntent" else "plasmacluster"
                result = await service.control(AirconControlCommand(**{field: action}), room=slot("room"))
                if result["outcome"] != "written":
                    return response("操作できませんでした。" + result["message"])
                label = "加湿" if name == "HumidifierIntent" else "プラズマクラスター"
                return response(f"{slot('room') + 'の' if slot('room') else ''}{label}を{'オン' if action == 'on' else 'オフ'}にしました。")
            if name == "StatusIntent":
                snapshot = (await service.status())["snapshot"]
                room = slot("room")
                if room:
                    from src.core.scheduler import select_room_snapshots
                    async with service.controller._lock:
                        snapshots = await service.controller.aggregator.collect_snapshots()
                    snapshot = select_room_snapshots(snapshots, room)[0]
                modes = {"other": "おまかせ", "cool": "冷房", "heat": "暖房", "dry": "除湿", "fan": "送風", "auto": "自動"}
                units = [snapshot.aircon] if room else snapshot.aircons or [snapshot.aircon]
                state = "、".join(f"{u.name or u.device_id or 'エアコン'}は" +
                    (modes.get(u.operation_mode, u.operation_mode) if u.is_on else "停止中") +
                    ("（前回取得した状態）" if u.stale else "") for u in units)
                return response(f"{room + 'の' if room else ''}室温は{snapshot.human_zone_temp:.1f}度、湿度は{snapshot.human_zone_humidity:.0f}パーセントです。{state}です。")
            if name in ("AMAZON.StopIntent", "AMAZON.CancelIntent"):
                return response("空間コンフォートを終了します。")
            return response("温度の確認や、寒い・暑いなどの体感、加湿やプラズマクラスターの操作を伝えてください。", False)
        except (ValueError, RuntimeError, OSError) as exc:
            logger.warning("Alexa操作失敗: %s", exc)
            return response("操作できませんでした。機器の接続と対象の設定を確認してください。")

    return app


if __name__ == "__main__":
    from src.web.summary import serve
    parser = argparse.ArgumentParser(description="フロアマップUI")
    parser.add_argument("--mock", action="store_true")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--auto-interval", type=float, default=0,
                        help="通常時間帯の自動運転間隔（分）。就寝時間帯は SLEEP_AUTO_TUNE_INTERVAL_MINUTES を使用。0 なら自動運転しない")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    app = create_app(mock_mode=args.mock, auto_interval_minutes=args.auto_interval or None)
    asyncio.run(serve(app, args.host, args.port))
