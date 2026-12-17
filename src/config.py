import os
from pathlib import Path
from pydantic import BaseModel
from dotenv import load_dotenv

# プロジェクトルートの .env をロード
PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

class Settings(BaseModel):
    device_backend: str = os.getenv("DEVICE_BACKEND", "echonet")
    ha_url: str = os.getenv("HA_URL", "")
    ha_token: str = os.getenv("HA_TOKEN", "")
    web_summary_host: str = os.getenv("WEB_SUMMARY_HOST", "127.0.0.1")
    web_summary_port: int = int(os.getenv("WEB_SUMMARY_PORT", "8001"))
    mock_mode: bool = os.getenv("MOCK_MODE", "").lower() in ("1", "true", "yes", "on")
    gemini_api_key: str = os.getenv("GEMINI_API_KEY", "")
    # 無料枠: flash-lite は 1 日 500 回（Flash は 20 回）。エアコン2台×10分間隔で約 288 回/日。
    # gemini-2.5-* は新規ユーザーには 404。上限（429）時はルールベース推論に切り替わる。
    gemini_model: str = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
    switchbot_token: str = os.getenv("SWITCHBOT_TOKEN", "")
    switchbot_secret: str = os.getenv("SWITCHBOT_SECRET", "")
    sharp_aircon_ip: str = os.getenv("SHARP_AIRCON_IP", "")
    sharp_air_purifier_ip: str = os.getenv("SHARP_AIR_PURIFIER_IP", "")
    
    # Alexa スキルの ID（amzn1.ask.skill. で始まる）。空なら /api/alexa/skill はすべて拒む（src/web/alexa_verify.py）
    alexa_skill_id: str = os.getenv("ALEXA_SKILL_ID", "")

    web_host: str = os.getenv("WEB_HOST", "127.0.0.1")
    web_port: int = int(os.getenv("WEB_PORT", "8000"))
    min_change_interval_seconds: int = int(os.getenv("MIN_CHANGE_INTERVAL_SECONDS", "2400"))
    # 運転モード（冷房/暖房/除湿/送風）変更と電源ON/OFFの最小バッファ間隔
    min_mode_change_interval_seconds: int = int(os.getenv("MIN_MODE_CHANGE_INTERVAL_SECONDS", "3600"))
    deadband_temp: float = float(os.getenv("DEADBAND_TEMP", "0.6"))
    auto_tune_interval_minutes: int = int(os.getenv("AUTO_TUNE_INTERVAL_MINUTES", "30"))
    sleep_auto_tune_interval_minutes: int = int(os.getenv("SLEEP_AUTO_TUNE_INTERVAL_MINUTES", "60"))
    sleep_min_change_interval_seconds: int = int(os.getenv("SLEEP_MIN_CHANGE_INTERVAL_SECONDS", "3600"))
    sleep_start_hour: int = int(os.getenv("SLEEP_START_HOUR", "23"))
    sleep_end_hour: int = int(os.getenv("SLEEP_END_HOUR", "6"))
    # 寒い季節の判定: 本日の最高気温がこれ未満（最高気温が取れなければ外気温が COLD_SEASON_OUTDOOR_TEMP 未満）。
    # 寒い季節は自動制御で冷房・除湿へ切り替えず、冷房・除湿中に居住域が冷えていれば暖房へ戻す。
    cold_season_max_temp: float = float(os.getenv("COLD_SEASON_MAX_TEMP", "20"))
    cold_season_outdoor_temp: float = float(os.getenv("COLD_SEASON_OUTDOOR_TEMP", "16"))
    # 冷房・除湿から暖房へ戻す居住域の温度（これ未満）と、そのときの暖房の設定温度
    winter_heat_below_temp: float = float(os.getenv("WINTER_HEAT_BELOW_TEMP", "23"))
    winter_heat_target_temp: int = int(os.getenv("WINTER_HEAT_TARGET_TEMP", "21"))
    # 自動制御の判断を1行ずつ JSON で残すファイル。空なら残さない（compose で data/decisions.jsonl を指定）
    decision_log_path: str = os.getenv("DECISION_LOG_PATH", "")
    decision_log_max_bytes: int = int(os.getenv("DECISION_LOG_MAX_BYTES", str(5 * 1024 * 1024)))

    # 提案とレビュー（docs/ai_decision_spec.md 5章）。true のとき、自動運転の周は一次判断を提案にとどめ、
    # 上位モデルのレビューで決まったときだけ操作する。レビューは一次判断と別のプロジェクト（有料枠）のキーを使う。
    review_enabled: bool = os.getenv("REVIEW_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
    gemini_review_api_key: str = os.getenv("GEMINI_REVIEW_API_KEY", "")
    # 空の行（GEMINI_REVIEW_MODEL=）でも既定のモデルにする
    gemini_review_model: str = os.getenv("GEMINI_REVIEW_MODEL") or "gemini-4-hydrogen"
    gemini_review_fallback_model: str = os.getenv("GEMINI_REVIEW_FALLBACK_MODEL") or "gemini-3.8-flash"
    review_max_per_day: int = int(os.getenv("REVIEW_MAX_PER_DAY", "48"))
    # 月の料金の上限（円、JST の月）。1回ごとに実際のトークン数から料金を計算し、達したらその月はレビューしない
    review_monthly_limit_jpy: float = float(os.getenv("REVIEW_MONTHLY_LIMIT_JPY", "1200"))
    # 1回の呼び出しの前に仮に引いておく額の下限（円。実際は入力の大きさと出力の上限から求めた最悪の額を引く）、
    # 出力（思考を含む）のトークンの上限、料金の換算に使うレート（円/ドル。高めにしておく）
    review_reserve_jpy: float = float(os.getenv("REVIEW_RESERVE_JPY", "10"))
    review_max_output_tokens: int = int(os.getenv("REVIEW_MAX_OUTPUT_TOKENS", "8192"))
    review_jpy_per_usd: float = float(os.getenv("REVIEW_JPY_PER_USD", "170"))
    review_timeout_seconds: float = float(os.getenv("REVIEW_TIMEOUT_SECONDS", "30"))
    review_history_records: int = int(os.getenv("REVIEW_HISTORY_RECORDS", "12"))
    # 1日の回数を残すファイル。空なら判断ログと同じフォルダの review_state.json（判断ログも空ならメモリだけ）
    review_state_path: str = os.getenv("REVIEW_STATE_PATH", "")

    # 間取りファイル。無ければ layout_example_path を使う（テストは LAYOUT_FILE_PATH で実データから切り離す）
    layout_file_path: Path = Path(os.getenv("LAYOUT_FILE_PATH") or PROJECT_ROOT / "data" / "layout.json")
    layout_example_path: Path = PROJECT_ROOT / "data" / "layout.example.json"

settings = Settings()
