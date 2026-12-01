"""A booking request ("scenario"): what to ask for, constraints, and what may be shared.

In phase 1 these come from TOML files in scenarios/. Later the control plane builds the
same object from a WhatsApp / PWA request.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from pathlib import Path

RELATIVE = re.compile(r"^\s*(today|tomorrow|\+\s*(\d+)\s*([dw]?))\s*$", re.I)


def resolve_day(value, today: date) -> date | None:
    """A window day: a date, "YYYY-MM-DD", or relative to today: "today", "tomorrow", "+3" (days), "+2w"."""
    if value is None or isinstance(value, date):
        return value
    m = RELATIVE.match(str(value))
    if not m:
        return date.fromisoformat(str(value).strip())
    word = m.group(1).lower()
    if word == "today":
        return today
    if word == "tomorrow":
        return today + timedelta(days=1)
    n = int(m.group(2))
    return today + timedelta(weeks=n) if (m.group(3) or "").lower() == "w" else today + timedelta(days=n)


@dataclass(frozen=True)
class Scenario:
    id: str
    task_type: str  # "appointment" | "reservation" | "support"
    business_name: str
    goal: str  # free text in the call's language, e.g. "marcar uma limpeza dentária"
    language: str = "pt"  # "pt" | "it": sets speech recognition, cloned voice and the agent's prompt
    # The business's time zone. Times in the call (and window/hours below) are in this zone;
    # the calendar converts them. Default: your TIMEZONE from .env.
    timezone: str | None = None
    duration_minutes: int = 60
    # Earliest / latest acceptable day: "2026-11-09", or relative to today ("tomorrow", "+1", "+10", "+2w")
    # for requests against the real calendar. Relative values are turned into dates by resolved().
    window_start: date | str | None = None
    window_end: date | str | None = None
    earliest_hour: int = 9
    latest_hour: int = 19  # appointments must END by this hour; reservations must START by it
    # "end": the whole appointment fits between earliest and latest (dentist, technician visit).
    # "start": only the start time must fall in the window (restaurant: 21:30 is fine for a 2 h dinner).
    # Default: "start" for reservations, "end" otherwise.
    hours_limit: str | None = None
    # The first thing we say when a person answers, after the AI disclosure. Written by you (or the
    # control plane), not the model, so it asks for ONE concrete thing. Optional.
    opening: str = ""
    # Voice engine for this scenario: "pocket" | "elevenlabs" | None (= TTS_PROVIDER in .env).
    # A --tts flag on the command line still wins.
    tts: str | None = None
    allow_weekends: bool = False
    # Which calendar: "mock" (practice: fixed dates, practice clock) | "google" | None (= CALENDAR in .env).
    calendar: str | None = None
    party_size: int | None = None  # restaurants
    preferences: str = ""  # e.g. "de preferência de manhã"
    # Only these facts may be told to the business. Anything else -> escalate.
    allowed_details: dict[str, str] = field(default_factory=dict)
    notes: str = ""  # extra context for the agent (not to be read out verbatim)

    @classmethod
    def from_file(cls, path: str | Path, resolve: bool = True) -> "Scenario":
        """resolve=False keeps relative days ("+3") until the clock is set (see agent.calendars.prepare)."""
        data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
        sc = cls(**data)
        from .languages import get

        get(sc.language)  # fail early on an unsupported language
        if sc.calendar not in (None, "mock", "google"):
            raise ValueError(f"{path}: calendar must be 'mock' or 'google', got {sc.calendar!r}")
        return sc.resolved() if resolve else sc

    def resolved(self, today: date | None = None) -> "Scenario":
        from . import clock

        today = today or clock.today(self.timezone)
        return replace(self, window_start=resolve_day(self.window_start, today),
                       window_end=resolve_day(self.window_end, today))

    # What the app lets you change per call (Call > Request). Everything else comes from the file.
    EDITABLE = ("opening", "window_start", "window_end", "earliest_hour", "latest_hour", "allow_weekends",
                "duration_minutes", "party_size", "preferences", "notes")

    def with_overrides(self, overrides: dict | None) -> "Scenario":
        """Per-call changes from the app, e.g. {"window_start": "+3", "latest_hour": "20", "notes": "..."}.
        Empty values keep the scenario's own."""
        if not overrides:
            return self
        changes: dict = {}
        for key, raw in overrides.items():
            if key not in self.EDITABLE or raw is None:
                continue
            if isinstance(raw, str):
                raw = raw.strip()
                if raw == "" and key not in ("preferences", "notes", "opening"):
                    continue
            if key in ("earliest_hour", "latest_hour", "duration_minutes", "party_size"):
                if raw == "":
                    continue
                v = int(raw)
                if key.endswith("_hour") and not 0 <= v <= 23:
                    raise ValueError(f"{key} must be 0-23, got {v}")
                changes[key] = v
            elif key == "allow_weekends":
                changes[key] = raw if isinstance(raw, bool) else str(raw).lower() in ("1", "true", "yes", "on")
            elif key in ("window_start", "window_end"):
                resolve_day(raw, date.today())  # validate ("+3", "tomorrow", "2026-11-20")
                changes[key] = raw
            else:
                changes[key] = str(raw)
        return replace(self, **changes)

    @property
    def is_relative(self) -> bool:
        return any(isinstance(v, str) for v in (self.window_start, self.window_end))

    @property
    def limit_start(self) -> bool:
        return (self.hours_limit or ("start" if self.task_type == "reservation" else "end")) == "start"

    def needs_calendar(self) -> bool:
        return self.task_type in ("appointment", "reservation")
