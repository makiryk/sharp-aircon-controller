"""Run with python -m src.cli [--mock] status|eval|tune|daemon."""
import argparse
import asyncio
import json
import logging
import sys
from pathlib import Path

# UTF-8 出力とモジュールパス解決
if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
project_root = Path(__file__).resolve().parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

from dataclasses import asdict
from src.config import settings
from src.domain.layout import FloorMapLayout
from src.core.interface_service import device_client
from src.adapters.switchbot.client import SwitchBotClient
from src.core.aggregator import ClimateAggregator
from src.core.ai_engine import GeminiDecisionEngine
from src.core.review_engine import GeminiReviewEngine, log_review_setup
from src.core.safety_guard import SafetyGuard
from src.core.scheduler import AutoAirconController


def build_controller(mock_mode=False, layout_path=None):
    mock_mode = mock_mode or settings.mock_mode
    path = layout_path or settings.layout_file_path
    if mock_mode and not path.exists():
        path = settings.layout_example_path
    layout = FloorMapLayout.model_validate_json(path.read_text(encoding="utf-8"))
    # SwitchBotClient otherwise silently substitutes mock readings without credentials.
    if not mock_mode and any(d.type == "switchbot_meter" for d in layout.devices):
        if not (settings.switchbot_token and settings.switchbot_secret):
            raise ValueError("SwitchBot認証情報が必要です。デモ実行には--mockを指定してください")
    echonet = device_client(layout, mock_mode)
    aggregator = ClimateAggregator(layout, echonet, SwitchBotClient(mock_mode=mock_mode))
    log_review_setup(mock_mode)
    return AutoAirconController(aggregator, GeminiDecisionEngine(mock_mode=mock_mode), SafetyGuard(), echonet,
                                review_engine=GeminiReviewEngine(mock_mode=mock_mode))


async def run(args):
    controller = build_controller(args.mock)
    if args.command == "status":
        snapshot = await controller.aggregator.collect_snapshot()
        print(json.dumps(asdict(snapshot), default=str, ensure_ascii=False, indent=2))
    elif args.command == "control":
        from src.core.interface_service import InterfaceService
        from src.domain.aircon import AirconControlCommand
        result = await InterfaceService(controller).control(AirconControlCommand(
            power=args.power, mode=args.mode, target_temperature=args.temp, air_volume=args.volume,
            air_purifier_airflow=args.purifier_volume, plasmacluster=args.plasmacluster, purifier_humidification=args.humidification,
            purifier_mode=args.purifier_mode), args.device_id)
        print(json.dumps(result, default=lambda o: o.model_dump(), ensure_ascii=False, indent=2))
        if result.get("problem"):
            raise SystemExit(1)
    elif args.command == "daemon":
        await controller.start_loop(args.interval)
    else:
        results = await controller.run_all(force=getattr(args, "force", False), dry_run=args.command == "eval",
            user_feedback={"feeling": {"breeze": "breeze_annoying", "quiet": "too_loud"}.get(getattr(args, "feeling", None), getattr(args, "feeling", None)), "comment": getattr(args, "comment", None), "room": getattr(args, "room", None)})
        print(json.dumps([{"device_id": s.aircon.device_id, "name": s.aircon.name, "zone": s.zone,
                           **d.model_dump(), "result": report, "executed": report["written"] is True}
                          for (s, d), report in zip(results, results.reports, strict=True)], ensure_ascii=False, indent=2))
        if any(report["problem"] for report in results.reports):
            raise SystemExit(1)


def main(argv=None):
    parser = argparse.ArgumentParser(description="空間温湿度に基づくエアコン自動制御")
    parser.add_argument("--mock", action="store_true", help="機器とAIをモックで実行")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="センサー・エアコン・SI・DIを表示")
    sub.add_parser("eval", help="診断のみ（適用なし）")
    tune = sub.add_parser("tune", help="診断して適用")
    tune.add_argument("--force", action="store_true", help="インターバル制限を無視")
    tune.add_argument("--feeling", choices=["hot", "cold", "humid", "breeze", "quiet"])
    tune.add_argument("--comment")
    tune.add_argument("--room", "--zone", help="対象の部屋・機器名・機器ID")
    control = sub.add_parser("control", help="エアコン・空気清浄機を操作")
    control.add_argument("--power", choices=["on", "off"])
    control.add_argument("--mode", help="HA で停止中は --power on も指定")
    control.add_argument("--temp", type=int)
    control.add_argument("--volume")
    control.add_argument("--purifier-volume")
    control.add_argument("--device-id")
    control.add_argument("--plasmacluster", choices=["on", "off"])
    control.add_argument("--humidification", choices=["on", "off"])
    control.add_argument("--purifier-mode", choices=["auto", "sleep", "pollen", "quiet", "medium", "high", "effective"])
    daemon = sub.add_parser("daemon", help="自動運転を継続")
    daemon.add_argument("--interval", type=float, default=10, help="実行間隔（分）")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        pass
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"実行エラー: {exc}\n")


if __name__ == "__main__":
    main()
