"""Your real Google Calendar, behind the same methods as the practice calendar.

Reads busy times from one or more calendars (GOOGLE_CALENDAR_IDS, default "primary") and books on
GOOGLE_BOOK_CALENDAR. While GOOGLE_CALENDAR_WRITE is false (the default) bookings are only logged:
the agent reads your real availability but nothing is written, which is how to test it safely.

Connect once with:  python -m agent.gcal connect
"""

from __future__ import annotations

import time as _time
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import clock
from .calendar_mock import BaseCalendar, Busy

SCOPES = [
    "https://www.googleapis.com/auth/calendar.events",  # read events, create the bookings
    "https://www.googleapis.com/auth/calendar.calendarlist.readonly",  # list your calendars (to pick them)
]
# Google event types that don't make you busy.
IGNORED_TYPES = {"workingLocation", "birthday", "fromGmail"}


class GoogleNotConnected(RuntimeError):
    pass


# ----------------------------------------------------------------------------- auth
def load_credentials(client_file: Path, token_file: Path, interactive: bool = False):
    """Saved token -> refreshed token -> (interactive only) browser sign-in."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    creds = None
    if token_file.exists():
        try:
            creds = Credentials.from_authorized_user_file(str(token_file), SCOPES)
        except ValueError:
            creds = None
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            _save(creds, token_file)
            return creds
        except Exception as e:  # revoked, or expired after 7 days while the Google app is in "Testing"
            if not interactive:
                raise GoogleNotConnected(
                    f"Google sign-in expired ({e.__class__.__name__}). Reconnect: python -m agent.gcal connect"
                ) from e
    if not interactive:
        raise GoogleNotConnected("Google Calendar isn't connected yet. Run: python -m agent.gcal connect")
    if not client_file.exists():
        raise GoogleNotConnected(
            f"Missing {client_file}. Download your OAuth client (Desktop app) JSON from Google Cloud Console "
            "and save it there. See README > Google Calendar."
        )
    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_secrets_file(str(client_file), SCOPES)
    creds = flow.run_local_server(port=0, open_browser=True, prompt="consent",
                                  success_message="AI Call Assistant is connected to Google Calendar. You can close this tab.")
    _save(creds, token_file)
    return creds


def _save(creds, token_file: Path) -> None:
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text(creds.to_json(), encoding="utf-8")
    try:
        token_file.chmod(0o600)
    except OSError:
        pass


def build_service(creds):
    from googleapiclient.discovery import build

    return build("calendar", "v3", credentials=creds, cache_discovery=False)


def _with_retries(fn, tries: int = 3):
    """Network hiccups (a dropped TLS handshake, a reset) shouldn't cancel a call: try again twice."""
    import ssl

    for i in range(tries):
        try:
            return fn()
        except (ssl.SSLError, ConnectionError, TimeoutError, OSError):
            if i == tries - 1:
                raise
            _time.sleep(1.0 * (i + 1))


# ----------------------------------------------------------------------------- calendar
class GoogleCalendar(BaseCalendar):
    kind = "google"

    def __init__(
        self,
        service,
        tz: str,
        calendar_ids: list[str] | tuple[str, ...] = ("primary",),
        book_calendar: str = "primary",
        write: bool = False,
        horizon_days: int = 120,
        cache_secs: float = 20.0,
    ):
        self.svc = service
        self.tz = ZoneInfo(tz)
        self.calendar_ids = list(calendar_ids) or ["primary"]
        self.book_calendar = book_calendar or "primary"
        self.write = write
        self.horizon = timedelta(days=horizon_days)
        self.cache_secs = cache_secs
        self._cache: tuple[float, list[Busy]] | None = None

    @classmethod
    def from_config(cls, cfg, interactive: bool = False) -> "GoogleCalendar":
        creds = load_credentials(cfg.google_client_file, cfg.google_token_file, interactive=interactive)
        return cls(
            build_service(creds), cfg.timezone, cfg.google_calendar_ids, cfg.google_book_calendar, cfg.google_write,
        )

    # ---------- reading ----------
    def refresh(self) -> None:
        self._cache = None

    def _busy(self) -> list[Busy]:
        if self._cache and _time.monotonic() - self._cache[0] < self.cache_secs:
            return self._cache[1]
        now = clock.now(self.tz)
        lo, hi = now - timedelta(days=1), now + self.horizon
        busy: list[Busy] = []
        for cal_id in self.calendar_ids:
            for ev in self._list(cal_id, lo, hi):
                b = self._to_busy(ev)
                if b:
                    busy.append(b)
        busy.sort(key=lambda b: b.start)
        self._cache = (_time.monotonic(), busy)
        return busy

    def _list(self, cal_id: str, lo: datetime, hi: datetime):
        token = None
        while True:
            req = self.svc.events().list(
                calendarId=cal_id, timeMin=lo.isoformat(), timeMax=hi.isoformat(), singleEvents=True,
                orderBy="startTime", maxResults=250, pageToken=token,
            )
            resp = _with_retries(req.execute)
            yield from resp.get("items", [])
            token = resp.get("nextPageToken")
            if not token:
                return

    def _to_busy(self, ev: dict) -> Busy | None:
        if ev.get("status") == "cancelled" or ev.get("transparency") == "transparent":
            return None  # "Show as: Free" (all-day events are Free by default)
        if ev.get("eventType") in IGNORED_TYPES:
            return None
        if any(a.get("self") and a.get("responseStatus") == "declined" for a in ev.get("attendees", [])):
            return None
        start, end = self._when(ev.get("start", {})), self._when(ev.get("end", {}))
        if not start or not end or end <= start:
            return None
        mine = ((ev.get("extendedProperties") or {}).get("private") or {}).get("callagent") == "1"
        return Busy(start, end, ev.get("summary") or "(busy)", booked=mine)

    def _when(self, d: dict) -> datetime | None:
        if d.get("dateTime"):
            return datetime.fromisoformat(d["dateTime"].replace("Z", "+00:00"))
        if d.get("date"):  # all-day, marked Busy: blocks the whole day
            return datetime.combine(date.fromisoformat(d["date"]), time(0), self.tz)
        return None

    def calendars(self) -> list[dict]:
        resp = _with_retries(self.svc.calendarList().list().execute)
        return [
            {"id": c["id"], "name": c.get("summaryOverride") or c.get("summary", c["id"]),
             "primary": bool(c.get("primary")), "access": c.get("accessRole", ""), "timezone": c.get("timeZone", "")}
            for c in resp.get("items", [])
        ]

    # ---------- writing ----------
    def book(self, start: datetime, minutes: int, title: str, location: str = "", notes: str = "") -> dict:
        end = start + timedelta(minutes=minutes)
        self.refresh()  # re-read: you may have added something during the call
        if self._overlaps(start, end):
            raise ValueError("slot is no longer free")
        event = {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "title": title,
            "location": location,
            "notes": notes,
            "created_by": "callagent",
            "calendar": "google",
        }
        if not self.write:
            event["dry_run"] = True
            print(f"\n  [Google Calendar] dry run, NOT saved: {title} {start:%a %d %b %H:%M}"
                  " (set GOOGLE_CALENDAR_WRITE=true to save bookings)\n")
            return event
        body = {
            "summary": title,
            "location": location,
            "description": "\n".join(x for x in [notes, "Booked by phone by AI Call Assistant."] if x),
            "start": {"dateTime": start.isoformat(), "timeZone": str(start.tzinfo or self.tz)},
            "end": {"dateTime": end.isoformat(), "timeZone": str(start.tzinfo or self.tz)},
            "reminders": {"useDefault": True},
            "extendedProperties": {"private": {"callagent": "1"}},
        }
        created = _with_retries(self.svc.events().insert(calendarId=self.book_calendar, body=body).execute)
        self.refresh()
        event.update(id=created.get("id"), link=created.get("htmlLink"))
        return event
