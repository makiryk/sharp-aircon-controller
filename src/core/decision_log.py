"""Read back the decision log (data/decisions.jsonl and its rotated .1), newest first."""
import json
import logging
from pathlib import Path
from typing import List, Optional

logger = logging.getLogger(__name__)
MAX_LIMIT = 500


def _lines(file: Path) -> List[str]:
    """Decode line by line: a line cut in the middle of a character (a crash while writing) is skipped."""
    try:
        data = file.read_bytes()
    except FileNotFoundError:
        return []
    except OSError as exc:
        logger.warning("判断ログを読めませんでした: %s", type(exc).__name__)
        return []
    lines = []
    for raw in data.splitlines():
        try:
            lines.append(raw.decode("utf-8"))
        except UnicodeDecodeError:
            continue
    return lines


def read_decisions(path: str, limit: int = 50, device: Optional[str] = None) -> List[dict]:
    """Newest first. A broken line (e.g. cut by a crash) is skipped, never raised."""
    if not path:
        return []
    limit = max(1, min(int(limit), MAX_LIMIT))
    file = Path(path)
    records: List[dict] = []
    for source in (file, file.with_name(file.name + ".1")):
        for line in reversed(_lines(source)):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, dict) or (device is not None and record.get("device") != device):
                continue
            records.append(record)
            if len(records) >= limit:
                return records
    return records
