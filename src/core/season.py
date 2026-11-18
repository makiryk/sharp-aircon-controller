"""Cold/warm season judgement shared by the AI prompt, the rule engine and the scheduler guard."""
import math
from datetime import datetime
from typing import Optional
from src.adapters.weather.client import today_high
from src.config import settings

COLD_MONTHS = (12, 1, 2)


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def is_cold_season(snapshot, now: Optional[datetime] = None) -> bool:
    """Today's forecast high first (the latest one fetched today if the API is failing now),
    then the current outdoor temperature, then the calendar."""
    weather = getattr(snapshot, "outdoor_weather", None)
    if weather is not None and _finite(weather.temp_max):
        return weather.temp_max < settings.cold_season_max_temp
    if now is None:
        from src.core import ai_engine  # lazy: ai_engine imports this module; share its (patchable) clock
        now = ai_engine.current_time_jst()
    # While the weather API is failing, today's forecast high (unchanged within the day) keeps the
    # judgement stable instead of following the unit's outdoor sensor through the day.
    from src.core.ai_engine import JST
    high = today_high((now.astimezone(JST) if now.tzinfo else now).date())
    if _finite(high):
        return high < settings.cold_season_max_temp
    for outdoor in (weather.temperature if weather is not None else None,
                    getattr(snapshot, "outdoor_temperature", None)):
        if _finite(outdoor):
            return outdoor < settings.cold_season_outdoor_temp
    return (now.astimezone(JST) if now.tzinfo else now).month in COLD_MONTHS


def season_label(snapshot, now: Optional[datetime] = None) -> str:
    return "cold" if is_cold_season(snapshot, now) else "warm"
