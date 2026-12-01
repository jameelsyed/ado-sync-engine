"""Time zone lookup that works on Windows, where Python has no built-in time zone database."""
from __future__ import annotations

from datetime import timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .errors import ConfigError


def get_zone(name: str) -> tzinfo:
    """UTC always works. Other names need the tzdata package on Windows (pip install tzdata)."""
    if (name or "").strip().upper() in ("UTC", "Z", "GMT"):
        return timezone.utc
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, KeyError) as exc:
        raise ConfigError(f"Time zone '{name}' could not be loaded. Check the spelling (for example America/New_York). "
                          "On Windows the zone database is a separate package: run  pip install tzdata") from exc
