import os
from pathlib import Path
from pydantic import BaseModel
from dotenv import load_dotenv

# プロジェクトルートの .env をロード
PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

class Settings(BaseModel):
    gemini_api_key: str = os.getenv("GEMINI_API_KEY", "")
    # 無料枠: flash-lite は 1 日 500 回（Flash は 20 回）。エアコン2台×10分間隔で約 288 回/日。
    # gemini-2.5-* は新規ユーザーには 404。上限（429）時はルールベース推論に切り替わる。
    gemini_model: str = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
    switchbot_token: str = os.getenv("SWITCHBOT_TOKEN", "")
    switchbot_secret: str = os.getenv("SWITCHBOT_SECRET", "")
    sharp_aircon_ip: str = os.getenv("SHARP_AIRCON_IP", "")
    sharp_air_purifier_ip: str = os.getenv("SHARP_AIR_PURIFIER_IP", "")
    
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
    
    layout_file_path: Path = PROJECT_ROOT / "data" / "layout.json"
    layout_example_path: Path = PROJECT_ROOT / "data" / "layout.example.json"

settings = Settings()
