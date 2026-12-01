"""Google Calendar helper.

    python -m agent.gcal connect      # sign in once (opens your browser), saves secrets/google_token.json
    python -m agent.gcal status       # are we connected? which calendars? what's coming up?
    python -m agent.gcal free         # your free time for the next 7 days, as the agent sees it
    python -m agent.gcal disconnect   # forget the saved sign-in
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import timedelta

from . import clock
from .calendar_google import GoogleCalendar, GoogleNotConnected
from .config import Config


def status(cfg: Config, as_json: bool = False) -> dict:
    out: dict = {
        "client_file": cfg.google_client_file.exists(),
        "token": cfg.google_token_file.exists(),
        "connected": False,
        "calendars": [],
        "upcoming": [],
        "busy_from": list(cfg.google_calendar_ids),
        "book_on": cfg.google_book_calendar,
        "write": cfg.google_write,
        "timezone": cfg.timezone,
    }
    try:
        cal = GoogleCalendar.from_config(cfg)
        out["calendars"] = cal.calendars()
        clock.use_real()
        today = clock.today(cal.tz)
        out["upcoming"] = cal.events(today, today + timedelta(days=14))[:40]
        out["connected"] = True
    except GoogleNotConnected as e:
        out["error"] = str(e)
    except Exception as e:  # network, API disabled, wrong calendar id...
        out["error"] = f"{e.__class__.__name__}: {e}"[:400]
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=["connect", "status", "free", "disconnect"])
    ap.add_argument("--json", action="store_true", help="machine-readable output (used by the app)")
    args = ap.parse_args()
    cfg = Config.load()

    if args.action == "disconnect":
        cfg.google_token_file.unlink(missing_ok=True)
        print("Disconnected: saved Google sign-in removed.")
        return

    if args.action == "connect":
        try:
            cal = GoogleCalendar.from_config(cfg, interactive=True)
        except GoogleNotConnected as e:
            sys.exit(str(e))
        cals = cal.calendars()
        print("Connected to Google Calendar. Your calendars:")
        for c in cals:
            star = " (primary)" if c["primary"] else ""
            print(f"  - {c['name']}{star}  id={c['id']}  [{c['access']}]")
        print("\nBusy times come from GOOGLE_CALENDAR_IDS (default: primary). Bookings are "
              + ("SAVED" if cfg.google_write else "a DRY RUN until you set GOOGLE_CALENDAR_WRITE=true") + ".")
        return

    st = status(cfg)
    if args.json:
        print(json.dumps(st, ensure_ascii=False, default=str))
        return
    if not st["connected"]:
        sys.exit(st.get("error", "Not connected."))

    if args.action == "status":
        print(f"Connected. Busy times from: {', '.join(st['busy_from'])}. Bookings go to: {st['book_on']} "
              f"({'saved' if st['write'] else 'dry run'}). Time zone: {st['timezone']}.")
        print("\nNext 14 days:")
        for e in st["upcoming"]:
            print(f"  {e['start'][:16].replace('T', ' ')}–{e['end'][11:16]}  {e['title']}")
        if not st["upcoming"]:
            print("  (nothing busy)")
        return

    # free
    clock.use_real()
    cal = GoogleCalendar.from_config(cfg)
    today = clock.today(cal.tz)
    free = cal.free_windows(today, today + timedelta(days=7), min_minutes=60, earliest_hour=9, latest_hour=19,
                            allow_weekends=True)
    print("Free (60 min or more, 09:00-19:00), next 7 days:")
    for day, ranges in free.items():
        print(f"  {day}: {', '.join(ranges)}")


if __name__ == "__main__":
    main()
