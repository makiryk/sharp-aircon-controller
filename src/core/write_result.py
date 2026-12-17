"""機器の受付結果と、判断ログ・要約で共有する分類。"""
from dataclasses import asdict, dataclass, field

STOPPED = "自動制御が停止された"
CANCELLED = "処理が取り消された"
PREVIOUS = "前の項目の失敗"


@dataclass
class WriteResult:
    applied: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)
    dropped: dict[str, str] = field(default_factory=dict)
    confirmed: bool | None = None

    def __bool__(self):
        raise TypeError("WriteResult は真偽値で判定できません")

    def merge(self, other, prefix=""):
        for key in ("applied", "failed", "unknown"):
            getattr(self, key).extend(prefix + name for name in getattr(other, key))
        self.dropped.update({prefix + k: v for k, v in other.dropped.items()})
        if other.confirmed is not None and self.confirmed is not False:
            self.confirmed = other.confirmed

    def report(self):
        outcome, written, problem = classify(self)
        return dict(asdict(self), outcome=outcome, written=written, problem=problem)


def classify(result: WriteResult):
    stopped = any(reason in (STOPPED, CANCELLED) for reason in result.dropped.values())
    if result.unknown:
        return "unknown", "unknown", True
    if not result.applied:
        if result.failed:
            return "failed", False, True
        return ("skipped" if stopped else "no_change"), False, False
    if result.failed:
        return "partial", "partial", True
    if result.confirmed is False:
        return "unconfirmed", True, True
    if stopped:
        return "interrupted", "partial", False
    return "written", True, False
