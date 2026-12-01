"""Calendars the agent can use, all with the same surface:

  free_windows(day_from, day_to, ...) -> {day: ["09:00-12:30", ...]}
  check_slot(start, minutes, ...)     -> (ok, reason)
  book(start, minutes, title, ...)    -> event dict
  events(day_from, day_to)            -> [{"start", "end", "title", ...}] for the app

BaseCalendar holds all the availability logic and only needs `_busy()` (busy intervals) and `book()`.
MockCalendar is the file-backed practice calendar; agent.calendar_google.GoogleCalendar is the real one.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import clock

STEP = timedelta(minutes=15)


@dataclass
class Busy:
    start: datetime
    end: datetime
    title: str
    booked: bool = False  # made by callagent


class BaseCalendar:
    kind = "base"
    tz: ZoneInfo

    # ---------- what a backend provides ----------
    def _busy(self) -> list[Busy]:  # pragma: no cover - abstract
        raise NotImplementedError

    def book(self, start: datetime, minutes: int, title: str, location: str = "", notes: str = "") -> dict:
        raise NotImplementedError  # pragma: no cover

    def events(self, day_from: date, day_to: date) -> list[dict]:
        """Busy items between two days, for display."""
        lo = datetime.combine(day_from, time(0), self.tz)
        hi = datetime.combine(day_to + timedelta(days=1), time(0), self.tz)
        return [
            {"start": b.start.astimezone(self.tz).isoformat(), "end": b.end.astimezone(self.tz).isoformat(),
             "title": b.title, **({"created_by": "callagent"} if b.booked else {})}
            for b in self._busy() if b.end > lo and b.start < hi
        ]

    def _overlaps(self, start: datetime, end: datetime) -> Busy | None:
        for b in self._busy():
            if start < b.end and b.start < end:
                return b
        return None

    # ---------- queries ----------
    def free_windows(
        self,
        day_from: date,
        day_to: date,
        *,
        min_minutes: int = 30,
        earliest_hour: int = 9,
        latest_hour: int = 19,
        allow_weekends: bool = False,
        now: datetime | None = None,
        tz: ZoneInfo | None = None,
        limit_start: bool = False,
    ) -> dict[str, list[str]]:
        """Free time ranges per day, merged, each at least `min_minutes` long.

        `tz` is the frame the caller speaks in (the business's local time); days, hour limits and the
        returned ranges are in that zone, while busy events are compared as absolute instants.
        """
        tz = tz or self.tz
        now = now or clock.now(tz)
        out: dict[str, list[str]] = {}
        day = day_from
        while day <= day_to:
            if allow_weekends or day.weekday() < 5:
                if limit_start:
                    ranges = self._start_ranges(day, min_minutes, earliest_hour, latest_hour, now, tz)
                else:
                    ranges = self._free_on(day, min_minutes, earliest_hour, latest_hour, now, tz)
                if ranges:
                    out[day.isoformat()] = ranges
            day += timedelta(days=1)
        return out

    def _free_on(
        self, day: date, min_minutes: int, eh: int, lh: int, now: datetime, tz: ZoneInfo,
        end_override: datetime | None = None,
    ) -> list[str]:
        start = datetime.combine(day, time(eh), tz)
        end_of_day = end_override or datetime.combine(day, time(lh), tz)
        if start < now:
            # round "now" up to the next quarter hour
            start = max(start, now.replace(second=0, microsecond=0) + timedelta(minutes=(15 - now.minute % 15) % 15))
        cursor = start
        ranges: list[str] = []
        for b in self._busy():
            if b.end <= cursor or b.start >= end_of_day:
                continue
            if b.start > cursor and (b.start - cursor) >= timedelta(minutes=min_minutes):
                ranges.append(f"{cursor.astimezone(tz):%H:%M}-{min(b.start, end_of_day).astimezone(tz):%H:%M}")
            cursor = max(cursor, b.end)
        if end_of_day - cursor >= timedelta(minutes=min_minutes):
            ranges.append(f"{cursor.astimezone(tz):%H:%M}-{end_of_day:%H:%M}")
        return ranges

    def _start_ranges(self, day: date, minutes: int, eh: int, lh: int, now: datetime, tz: ZoneInfo) -> list[str]:
        """Ranges of possible START times when only the start must be within [eh, lh]."""
        out = []
        dur = timedelta(minutes=minutes)
        latest = datetime.combine(day, time(lh), tz)
        # free intervals up to latest start + duration, each long enough for the whole thing
        for r in self._free_on(day, minutes, eh, 0, now, tz, end_override=latest + dur):
            a, b = (datetime.combine(day, time.fromisoformat(x), tz) for x in r.split("-"))
            if b <= a:  # interval runs past midnight
                b += timedelta(days=1)
            last_start = min(b - dur, latest)
            if last_start > a:
                out.append(f"{a:%H:%M}-{last_start:%H:%M}")
            elif last_start == a:
                out.append(f"{a:%H:%M}")
        return out

    def check_slot(
        self,
        start: datetime,
        minutes: int,
        *,
        window_start: date | None = None,
        window_end: date | None = None,
        earliest_hour: int = 9,
        latest_hour: int = 19,
        allow_weekends: bool = False,
        limit_start: bool = False,
    ) -> tuple[bool, str]:
        tz = start.tzinfo or self.tz  # hour limits apply in the caller's (business's) local time
        end = start + timedelta(minutes=minutes)
        if start < clock.now(self.tz):
            return False, "that time is in the past"
        if window_start and start.date() < window_start:
            return False, f"before the requested window ({window_start.isoformat()})"
        if window_end and start.date() > window_end:
            return False, f"after the latest acceptable date ({window_end.isoformat()})"
        if not allow_weekends and start.weekday() >= 5:
            return False, "weekend"
        if start.time() < time(earliest_hour):
            return False, f"too early: must start at {earliest_hour}:00 or later"
        if limit_start and start > datetime.combine(start.date(), time(latest_hour), tz):
            return False, f"too late: must start by {latest_hour}:00"
        if not limit_start and end > datetime.combine(start.date(), time(latest_hour), tz):
            return False, f"too late: with {minutes} min it would end at {end:%H:%M}, after the {latest_hour}:00 limit"
        clash = self._overlaps(start, end)
        if clash:
            return False, (
                f"owner is busy {clash.start.astimezone(tz):%H:%M}-{clash.end.astimezone(tz):%H:%M}"
            )
        return True, "free"


class MockCalendar(BaseCalendar):
    """The practice calendar: a JSON file seeded from mock_calendar.seed.json (Lisbon time)."""

    kind = "mock"

    def __init__(self, path: Path, tz: str = clock.PRACTICE_TZ):
        self.path = Path(path)
        self.tz = ZoneInfo(tz)
        self.events_list: list[dict] = []
        seed = self.path.with_name(self.path.stem + ".seed.json")
        if not self.path.exists() and seed.exists():
            # First run (or after `rm data/mock_calendar.json`): start from the seed calendar.
            self.path.write_text(seed.read_text(encoding="utf-8"), encoding="utf-8")
        if self.path.exists():
            self.events_list = json.loads(self.path.read_text(encoding="utf-8"))

    def _parse(self, s: str) -> datetime:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=self.tz)

    def _busy(self) -> list[Busy]:
        return sorted(
            (Busy(self._parse(e["start"]), self._parse(e["end"]), e.get("title", ""), e.get("created_by") == "callagent")
             for e in self.events_list),
            key=lambda b: b.start,
        )

    def book(self, start: datetime, minutes: int, title: str, location: str = "", notes: str = "") -> dict:
        end = start + timedelta(minutes=minutes)
        if self._overlaps(start, end):
            raise ValueError("slot is no longer free")
        event = {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "title": title,
            "location": location,
            "notes": notes,
            "created_by": "callagent",
        }
        self.events_list.append(event)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.events_list, indent=2, ensure_ascii=False), encoding="utf-8")
        return event
