from __future__ import annotations

from datetime import datetime, timezone

from .config import ClientConfig
from .models import parse_ts


def evaluate(cfg: ClientConfig, last: dict | None, now: datetime | None = None) -> tuple[bool, str]:
    """Return (healthy, reason). A silent stop is the failure this check exists to catch."""
    now = now or datetime.now(timezone.utc)
    if last is None:
        return False, "never run"
    age_hours = (now - parse_ts(last["finished_utc"] or last["started_utc"])).total_seconds() / 3600
    if last["status"] not in ("ok",):
        return False, f"last run status {last['status']} {last.get('message') or ''}".strip()
    if age_hours > cfg.max_age_hours:
        return False, f"last run {age_hours:.1f}h ago (limit {cfg.max_age_hours}h)"
    return True, f"last run {age_hours:.1f}h ago, mode {last['mode']}"
