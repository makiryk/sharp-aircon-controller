from typing import Optional
from pydantic import BaseModel

class AirconControlCommand(BaseModel):
    power: Optional[str] = None          # "on" / "off" / "keep"
    mode: Optional[str] = None           # "cool" / "heat" / "dry" / "fan" / "auto" / "keep"
    target_temperature: Optional[float] = None # 18.0〜30.0
    air_volume: Optional[str] = None     # "auto" / "low" / "med" / "high" / "silent" / "keep"
    air_direction: Optional[str] = None  # "auto" / "horizontal" / "upper" / "lower" / "keep"
    air_purifier_airflow: Optional[str] = None # "auto" / "low" / "med" / "high" / "keep"

class AIControlDecision(BaseModel):
    should_change: bool
    commands: AirconControlCommand
    reasoning: str
    user_message_ja: str
