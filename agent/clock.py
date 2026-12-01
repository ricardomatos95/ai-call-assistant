"""One clock for the whole agent.

The practice scenarios and scripts are written for the week of 9 Nov 2026, so while we use the
practice calendar PRACTICE_NOW pins "now" to a fixed moment and they never expire
(PRACTICE_NOW=off in .env uses the real clock). The real Google Calendar always uses the real clock:
agent.calendars calls use_real() before anything asks for the time.
"""

from __future__ import annotations

import os
from datetime import date, datetime, tzinfo
from zoneinfo import ZoneInfo

DEFAULT_PRACTICE_NOW = "2026-11-05T10:00"
# The practice calendar and the pinned clock are in Lisbon time, whatever TIMEZONE says.
PRACTICE_TZ = "Europe/Lisbon"

_mode: str | None = None  # None = follow PRACTICE_NOW | "real" | "practice"


def use_real() -> None:
    global _mode
    _mode = "real"


def use_practice() -> None:
    global _mode
    _mode = "practice"


def reset() -> None:
    global _mode
    _mode = None


def is_real() -> bool:
    return _practice() is None


def _practice() -> datetime | None:
    if _mode == "real":
        return None
    raw = (os.getenv("PRACTICE_NOW") or "").strip() or DEFAULT_PRACTICE_NOW
    if _mode == "practice" and raw.lower() in ("off", "real", "none", "false", "0"):
        raw = DEFAULT_PRACTICE_NOW
    if raw.lower() in ("off", "real", "none", "false", "0"):
        return None
    return datetime.fromisoformat(raw)


def now(tz: tzinfo | str | None = None) -> datetime:
    tz = ZoneInfo(tz) if isinstance(tz, str) else tz
    fixed = _practice()
    if fixed is None:
        return datetime.now(tz)
    fixed = fixed if fixed.tzinfo else fixed.replace(tzinfo=ZoneInfo(PRACTICE_TZ))
    return fixed.astimezone(tz) if tz else fixed


def today(tz: tzinfo | str | None = None) -> date:
    return now(tz).date()
