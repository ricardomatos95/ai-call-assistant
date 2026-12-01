"""Pick and open the calendar for a call: the practice file or your real Google Calendar.

Order: --calendar on the command line, then the scenario's `calendar`, then CALENDAR in .env.
The practice calendar runs on the practice clock (PRACTICE_NOW); Google always uses the real clock.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from . import clock
from .calendar_mock import BaseCalendar, MockCalendar
from .config import Config
from .scenario import Scenario

BACKENDS = ("mock", "google")


def choose(cfg: Config, scenario: Scenario | None = None, override: str | None = None) -> str:
    backend = (override or (scenario.calendar if scenario else None) or cfg.calendar_backend or "mock").lower()
    if backend not in BACKENDS:
        raise ValueError(f"calendar must be one of {BACKENDS}, got {backend!r}")
    return backend


def open_calendar(cfg: Config, backend: str, reset: bool = False) -> BaseCalendar:
    if backend == "google":
        clock.use_real()
        from .calendar_google import GoogleCalendar

        return GoogleCalendar.from_config(cfg)
    if reset:
        cfg.calendar_file.unlink(missing_ok=True)
    return MockCalendar(cfg.calendar_file)


def prepare(cfg: Config, scenario_path: str | Path, override: str | None = None,
            reset: bool = False) -> tuple[Scenario, BaseCalendar]:
    """Scenario (with relative days resolved against the right clock) + its calendar."""
    sc = Scenario.from_file(scenario_path, resolve=False)
    # Per-call changes made in the app (Call > Request) arrive as JSON in this variable.
    raw = os.getenv("CALLAGENT_OVERRIDES")
    if raw:
        sc = sc.with_overrides(json.loads(raw))
    backend = choose(cfg, sc, override)
    if backend == "google":
        clock.use_real()
    cal = open_calendar(cfg, backend, reset=reset)
    sc = sc.resolved()
    if backend == "google" and sc.window_end and sc.window_end < clock.today(sc.timezone):
        raise SystemExit(
            f"{Path(scenario_path).name}: its dates ({sc.window_start} to {sc.window_end}) are in the past. "
            "Practice scenarios belong on the practice calendar (calendar = \"mock\"); for the real calendar "
            "use relative days like window_start = \"+1\", window_end = \"+10\"."
        )
    return sc, cal


def describe(cal: BaseCalendar) -> str:
    if cal.kind == "google":
        mode = "saves bookings" if getattr(cal, "write", False) else "dry run, bookings not saved"
        return f"Google Calendar ({', '.join(cal.calendar_ids)}; {mode})"
    return "practice calendar" + ("" if clock.is_real() else f" (practice clock {clock.now(cal.tz):%a %d %b %H:%M})")
