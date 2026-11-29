from typing import Literal, Optional
from pydantic import BaseModel, ConfigDict, Field

class UserFeedback(BaseModel):
    model_config = ConfigDict(extra="forbid")

    room: Optional[str] = Field(default=None, min_length=1, max_length=100)
    feeling: Optional[Literal["clear", "cold", "hot", "humid", "breeze_annoying", "too_loud", "breeze", "quiet"]] = None
    comment: Optional[str] = Field(default=None, max_length=200)


class AirconControlCommand(BaseModel):
    plasmacluster: Optional[Literal["on", "off", "keep"]] = None
    purifier_humidification: Optional[Literal["on", "off"]] = None
    purifier_mode: Optional[Literal["auto", "sleep", "pollen", "quiet", "medium", "high", "effective"]] = None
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
    # 判断に迷うとき true（自動運転の周でレビューを呼ぶ条件の一つ。docs/ai_decision_spec.md 5.2）
    uncertain: bool = False
    # 判断元（gemini / rule）。Gemini の応答スキーマには含めず、受け取った後で付ける
    source: Optional[str] = None
