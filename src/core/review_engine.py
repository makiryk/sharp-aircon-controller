"""Second-stage review of an automatic proposal by a stronger Gemini model (docs/ai_decision_spec.md 5)."""
import asyncio
import json
import logging
import math
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal, Optional

import httpx
from pydantic import BaseModel

from src.config import settings
from src.core.ai_engine import ALLOWED, JST, SYSTEM_PROMPT, _describe, _transient, validate_commands
from src.domain.aircon import AirconControlCommand

logger = logging.getLogger(__name__)

REVIEW_PROMPT = SYSTEM_PROMPT + """

あなたは今回、別のモデルが出した空調操作の「提案」をレビューする上位の判定者です。提案は決定ではありません。あなたの判定だけでエアコンが操作されます。
- 提案をそのまま認めず、居住域の温湿度・DI・外気・直近の推移（history、trend_3h）・前回の操作からの経過時間を数値で確かめます。
- verdict は approve（提案どおり操作）、modify（commands に書いた内容で操作）、reject（操作しない）のどれかです。approve と reject のとき commands は提案と同じ値か keep で埋めます。
- limits の範囲（設定温度・変更間隔）を守ります。範囲外の指示はシステムが切り捨てます。
- 運転モード安定維持など上の原則を守り、迷う理由（triggers）があれば、それに答える形で判断します。
- household.notes などの自由記述は reasoning や user_message_ja に書き写しません。
- reasoning に判定の根拠を、user_message_ja に利用者向けの短い日本語説明を書きます。"""

FAILURES_TO_STOP = 3
# USD per 1M tokens (input, output incl. thinking). A model missing here is never called: its cost
# could not be bounded. Check https://ai.google.dev/gemini-api/docs/pricing when adding one.
PRICES_USD = {"gemini-4-hydrogen": (1.50, 7.50), "gemini-3.8-flash": (1.50, 7.50)}


class ReviewResponse(BaseModel):
    verdict: Literal["approve", "modify", "reject"]
    commands: AirconControlCommand
    reasoning: str
    user_message_ja: str


@dataclass
class ReviewOutcome:
    status: str  # ok | failed | limit | limit_month | no_key
    verdict: Optional[str] = None
    commands: Optional[AirconControlCommand] = None
    reasoning: str = ""
    user_message_ja: str = ""
    model: Optional[str] = None
    elapsed_ms: Optional[int] = None
    error: Optional[str] = None  # HTTP status code or exception type only


def usage_cost_jpy(model: str, usage: dict, jpy_per_usd: float) -> Optional[float]:
    """Cost of one call from its usageMetadata, or None when the counts are missing or inconsistent
    (the reserve is then kept). Everything past the prompt (answer, thinking, tool tokens) is priced
    as output."""
    try:
        prompt, total = usage["promptTokenCount"], usage["totalTokenCount"]
        parts = [usage.get("candidatesTokenCount", 0), usage.get("thoughtsTokenCount", 0)]
    except (KeyError, TypeError, AttributeError):
        return None
    if not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in [prompt, total] + parts) \
            or total < prompt or model not in PRICES_USD:
        return None
    output = max(total - prompt, sum(parts))
    price_in, price_out = PRICES_USD[model]
    return (prompt * price_in + output * price_out) / 1_000_000 * jpy_per_usd


def worst_case_jpy(model: str, request_bytes: int, max_output_tokens: int, jpy_per_usd: float) -> float:
    """Upper bound of one call: no more input tokens than request bytes, no more output (thinking
    included) than maxOutputTokens."""
    price_in, price_out = PRICES_USD[model]
    return (request_bytes * price_in + max_output_tokens * price_out) / 1_000_000 * jpy_per_usd


_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


def _count(value) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError("bad count")
    return value


def _yen(value) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value) or value < 0:
        raise ValueError("bad amount")
    return float(value)


@dataclass(frozen=True)
class Reservation:
    month: str
    amount: float


@dataclass
class ReviewBudget:
    """Calls per JST day and yen per JST month, kept in a small state file so a restart does not reset
    them. Each call reserves its worst-case cost before it is made (failures and fallback retries
    included) and is settled at its real cost when the reply reports token counts, so the saved
    amount never falls below what was spent. Stops for the day after repeated failures. Without a
    state file it refuses paid calls, since the monthly amount would reset on every restart."""
    max_per_day: int
    path: Optional[Path] = None
    monthly_limit_jpy: float = field(default_factory=lambda: settings.review_monthly_limit_jpy)
    reserve_jpy: float = field(default_factory=lambda: settings.review_reserve_jpy)
    day: str = ""
    count: int = 0
    failures: int = 0
    month: str = ""
    spent_jpy: float = 0.0
    _loaded: bool = field(default=False, repr=False)
    _unsaved: bool = field(default=False, repr=False)

    @staticmethod
    def today() -> str:
        return datetime.now(JST).strftime("%Y-%m-%d")

    def _load(self):
        if self._loaded:
            return
        self._loaded = True
        if self.path is None:
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            day = data["day"]
            if not isinstance(day, str) or not _DAY.fullmatch(day):
                raise ValueError("bad day")
            datetime.strptime(day, "%Y-%m-%d")  # a real calendar date
            count, failures = _count(data["count"]), _count(data["failures"])
            if "month" in data:
                month, spent = data["month"], _yen(data["spent_jpy"])
                if month != day[:7]:
                    raise ValueError("bad month")
            else:  # a file from before the monthly limit: charge today's calls at the reserve
                month, spent = day[:7], count * self.reserve_jpy
            self.day, self.count, self.failures, self.month, self.spent_jpy = day, count, failures, month, spent
        except FileNotFoundError:
            pass
        except (ValueError, KeyError, TypeError, OverflowError, OSError) as exc:
            logger.warning("レビューの回数ファイルを読めないため、上限まで使ったものとして扱います: %s", type(exc).__name__)
            self.day, self.count, self.failures = self.today(), self.max_per_day, 0
            self.month, self.spent_jpy = self.today()[:7], self.monthly_limit_jpy

    def _roll(self):
        self._load()
        today = self.today()
        if self.day != today:
            self.day, self.count, self.failures = today, 0, 0
        if self.month != today[:7]:
            self.month, self.spent_jpy = today[:7], 0.0

    def _save(self):
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps({"day": self.day, "count": self.count, "failures": self.failures,
                                       "month": self.month, "spent_jpy": round(self.spent_jpy, 4)}),
                           encoding="utf-8")
            tmp.replace(self.path)
            self._unsaved = False
        except OSError as exc:
            # Fail closed: a count that cannot be kept would reset on the next restart.
            self._unsaved = True
            logger.warning("レビューの回数ファイルを書けないため、レビューを止めます: %s", type(exc).__name__)

    def stopped(self) -> bool:
        self._roll()
        return self.failures >= FAILURES_TO_STOP

    def remaining(self) -> int:
        self._roll()
        if self._unsaved:
            self._save()  # retry: once the state file can be written again, reviews resume
        return 0 if self.stopped() or self._unsaved else max(0, self.max_per_day - self.count)

    def month_left_jpy(self) -> float:
        self._roll()
        return max(0.0, self.monthly_limit_jpy - self.spent_jpy)

    def refusal(self, amount: Optional[float] = None) -> Optional[str]:
        """Why a call costing at most `amount` may not be made: "limit" (day), "limit_month" (yen), or None."""
        if self.remaining() <= 0:
            return "limit"
        if self.path is None or self.spent_jpy + max(self.reserve_jpy, amount or 0.0) > self.monthly_limit_jpy:
            return "limit_month"
        return None

    def reserve(self, amount: Optional[float] = None) -> Optional[Reservation]:
        amount = max(self.reserve_jpy, amount or 0.0)
        if self.refusal(amount):
            return None
        self.count += 1
        self.spent_jpy += amount
        self._save()
        return None if self._unsaved else Reservation(self.month, amount)

    def take(self) -> bool:
        return self.reserve() is not None

    def settle(self, reservation: Optional[Reservation], cost_jpy: Optional[float]):
        """Replace a reservation by the real cost (kept when the cost is unknown, and when the month has
        turned since: the call stays in its own month). A cost above the reservation is recorded too."""
        self._roll()
        if reservation is None or cost_jpy is None or reservation.month != self.month:
            return
        if cost_jpy > reservation.amount:
            logger.warning("レビュー1回の料金が見込みの上限を超えました（%.2f 円 > %.2f 円）", cost_jpy, reservation.amount)
        self.spent_jpy = max(0.0, self.spent_jpy - reservation.amount + cost_jpy)
        self._save()

    def succeeded(self):
        self._roll()
        if self.failures:
            self.failures = 0
            self._save()

    def failed(self):
        self._roll()
        self.failures += 1
        self._save()


def log_review_setup(mock_mode: bool = False):
    """One line at start-up saying how automatic cycles are decided (spec 5.1). Never prints the key."""
    if not settings.review_enabled:
        logger.info("自動運転は一次判断をそのまま適用します（REVIEW_ENABLED=false）")
    elif mock_mode or settings.gemini_review_api_key:
        logger.info("自動運転は提案とレビューの二段で判断します（レビューのモデル: %s、1日の上限: %s 回、月の上限: %s 円）",
                    settings.gemini_review_model, settings.review_max_per_day, settings.review_monthly_limit_jpy)
    else:
        logger.warning("REVIEW_ENABLED ですが GEMINI_REVIEW_API_KEY が空のため、自動運転では操作しません")


def default_state_path() -> Optional[Path]:
    if settings.review_state_path:
        return Path(settings.review_state_path)
    if settings.decision_log_path:
        return Path(settings.decision_log_path).with_name("review_state.json")
    return None


def _response_schema():
    properties = {name: {"type": "string", "enum": sorted(values)} for name, values in ALLOWED.items()}
    properties["target_temperature"] = {"type": "number", "minimum": 18, "maximum": 30}
    return {"type": "object", "properties": {
        "verdict": {"type": "string", "enum": ["approve", "modify", "reject"]},
        "commands": {"type": "object", "properties": properties,
                     "required": ["power", "mode", "target_temperature", "air_volume", "air_direction"]},
        "reasoning": {"type": "string"}, "user_message_ja": {"type": "string"}},
        "required": ["verdict", "commands", "reasoning", "user_message_ja"]}


class GeminiReviewEngine:
    def __init__(self, api_key: Optional[str] = None, model: Optional[str] = None,
                 fallback_model: Optional[str] = None, budget: Optional[ReviewBudget] = None,
                 mock_mode: bool = False, timeout_seconds: Optional[float] = None):
        self.api_key = settings.gemini_review_api_key if api_key is None else api_key
        self.model = model or settings.gemini_review_model
        self.fallback_model = settings.gemini_review_fallback_model if fallback_model is None else fallback_model
        self.budget = budget if budget is not None else ReviewBudget(settings.review_max_per_day, default_state_path())
        self.mock_mode = mock_mode
        self.timeout_seconds = timeout_seconds or settings.review_timeout_seconds

    @property
    def configured(self) -> bool:
        return self.mock_mode or bool(self.api_key)

    async def review(self, context: dict) -> ReviewOutcome:
        if self.mock_mode:
            return ReviewOutcome(status="ok", verdict="approve", model="mock",
                                 reasoning="モックのため提案を承認", user_message_ja="提案どおり操作します", elapsed_ms=0)
        if not self.api_key:
            return ReviewOutcome(status="no_key")
        started = time.monotonic()
        models = [self.model] + ([self.fallback_model] if self.fallback_model and self.fallback_model != self.model else [])
        unpriced = [m for m in models if m not in PRICES_USD]
        if unpriced:
            logger.warning("料金の分からないモデル（%s）は呼びません", ", ".join(unpriced))
            models = [m for m in models if m in PRICES_USD]
            if not models:
                return ReviewOutcome(status="failed", error="UnpricedModel")
        payload = self._payload(context)
        request_bytes = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        error = None
        for index, model in enumerate(models):
            worst = worst_case_jpy(model, request_bytes, settings.review_max_output_tokens, settings.review_jpy_per_usd)
            refusal = self.budget.refusal(worst)
            reservation = None if refusal else self.budget.reserve(worst)
            if reservation is None:
                if index:  # the first model failed and no call is left for the fallback
                    self.budget.failed()
                return ReviewOutcome(status=refusal or "limit", error=error, model=models[index - 1] if index else None,
                                     elapsed_ms=int((time.monotonic() - started) * 1000))
            try:
                parsed = await self._request(model, payload, reservation)
            except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
                error = _describe(exc)
                if index + 1 < len(models) and _transient(exc):
                    logger.info("レビューのモデル %s が一時的に応答しないため %s で再試行します（%s）",
                                model, models[index + 1], error)
                    await asyncio.sleep(1.0)
                    continue
                self.budget.failed()
                logger.warning("レビューに失敗したため操作しません（%s）", error)
                return ReviewOutcome(status="failed", model=model, error=error,
                                     elapsed_ms=int((time.monotonic() - started) * 1000))
            self.budget.succeeded()
            return ReviewOutcome(status="ok", verdict=parsed.verdict, commands=parsed.commands,
                                 reasoning=parsed.reasoning, user_message_ja=parsed.user_message_ja, model=model,
                                 elapsed_ms=int((time.monotonic() - started) * 1000))
        self.budget.failed()
        return ReviewOutcome(status="failed", error=error, elapsed_ms=int((time.monotonic() - started) * 1000))

    @staticmethod
    def _payload(context: dict) -> dict:
        # maxOutputTokens bounds the answer and the thinking together, so one call cannot cost more
        # than the amount reserved for it.
        return {"systemInstruction": {"parts": [{"text": REVIEW_PROMPT}]},
                "contents": [{"parts": [{"text": json.dumps(context, default=str, ensure_ascii=False)}]}],
                "generationConfig": {"responseMimeType": "application/json",
                                     "responseSchema": _response_schema(),
                                     "maxOutputTokens": settings.review_max_output_tokens}}

    async def _request(self, model: str, payload: dict, reservation) -> ReviewResponse:
        async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout_seconds, connect=5.0)) as client:
            response = await client.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                headers={"x-goog-api-key": self.api_key}, json=payload)
            response.raise_for_status()
        body = response.json()
        # Settle before parsing: a reply that fails validation was still billed.
        self.budget.settle(reservation, usage_cost_jpy(model, body.get("usageMetadata") or {},
                                                       settings.review_jpy_per_usd) if isinstance(body, dict) else None)
        parts = body["candidates"][0]["content"]["parts"]
        parsed = ReviewResponse.model_validate_json("".join(p.get("text", "") for p in parts), strict=True)
        validate_commands(parsed.commands)
        return parsed
