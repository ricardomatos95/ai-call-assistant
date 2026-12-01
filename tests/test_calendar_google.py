"""GoogleCalendar against a fake Calendar API (no network, no Google account)."""

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from agent import calendars, clock
from agent.calendar_google import GoogleCalendar, GoogleNotConnected
from agent.scenario import Scenario, resolve_day
from agent.session import CallSession
from agent.tools import ToolBox
from tests.conftest import ROOT

ROME = ZoneInfo("Europe/Rome")


class _Req:
    def __init__(self, fn):
        self.fn = fn

    def execute(self):
        return self.fn()


class FakeEvents:
    def __init__(self, store, calls):
        self.store, self.calls = store, calls

    def list(self, calendarId, timeMin, timeMax, pageToken=None, **kw):
        self.calls.append(("list", calendarId, pageToken))
        items = self.store.get(calendarId, [])
        # two pages, to exercise pagination
        if pageToken is None and len(items) > 1:
            return _Req(lambda: {"items": items[:1], "nextPageToken": "p2"})
        return _Req(lambda: {"items": items[1:] if pageToken else items})

    def insert(self, calendarId, body):
        self.calls.append(("insert", calendarId, body))
        ev = {**body, "id": "new1", "htmlLink": "https://calendar.google.com/x",}
        self.store.setdefault(calendarId, []).append(ev)
        return _Req(lambda: ev)


class FakeCalendarList:
    def list(self):
        return _Req(lambda: {"items": [{"id": "me@example.com", "summary": "Alex", "primary": True, "accessRole": "owner"}]})


class FakeService:
    def __init__(self, store):
        self.store, self.calls = store, []

    def events(self):
        return FakeEvents(self.store, self.calls)

    def calendarList(self):
        return FakeCalendarList()


def ev(start, end, summary="Busy", **extra):
    return {"start": {"dateTime": start}, "end": {"dateTime": end}, "summary": summary, **extra}


@pytest.fixture
def store():
    return {
        "primary": [
            ev("2026-11-09T09:00:00+01:00", "2026-11-09T17:30:00+01:00", "Office"),
            ev("2026-11-10T18:00:00+01:00", "2026-11-10T19:00:00+01:00", "Gym", transparency="transparent"),  # Free
            ev("2026-11-10T10:00:00+01:00", "2026-11-10T11:00:00+01:00", "Declined meeting",
               attendees=[{"email": "me", "self": True, "responseStatus": "declined"}]),
            {"start": {"date": "2026-11-11"}, "end": {"date": "2026-11-12"}, "summary": "Holiday (busy)"},
            {"start": {"date": "2026-11-12"}, "end": {"date": "2026-11-13"}, "summary": "Birthday",
             "transparency": "transparent"},
            ev("2026-11-12T08:00:00Z", "2026-11-12T09:00:00Z", "Call (UTC)"),  # 09:00-10:00 Rome
            ev("2026-11-12T11:00:00+01:00", "2026-11-12T12:00:00+01:00", "Office day", eventType="workingLocation"),
            {"status": "cancelled", **ev("2026-11-12T15:00:00+01:00", "2026-11-12T16:00:00+01:00")},
        ],
        "work": [ev("2026-11-13T14:00:00+01:00", "2026-11-13T15:00:00+01:00", "Work cal")],
    }


@pytest.fixture
def gcal(store):
    return GoogleCalendar(FakeService(store), "Europe/Rome", ["primary", "work"], "primary", write=True)


def test_busy_rules(gcal):
    titles = [b.title for b in gcal._busy()]
    assert "Office" in titles and "Holiday (busy)" in titles and "Work cal" in titles and "Call (UTC)" in titles
    for skipped in ("Gym", "Declined meeting", "Birthday", "Office day", "Busy"):
        assert skipped not in titles


def test_free_windows_and_check_slot(gcal):
    free = gcal.free_windows(date(2026, 11, 9), date(2026, 11, 13), min_minutes=60, earliest_hour=9, latest_hour=19)
    assert "2026-11-11" not in free  # all-day busy
    assert free["2026-11-09"] == ["17:30-19:00"]
    assert free["2026-11-10"] == ["09:00-19:00"]  # free gym + declined meeting don't count
    assert free["2026-11-12"] == ["10:00-19:00"]  # UTC event converted
    assert free["2026-11-13"] == ["09:00-14:00", "15:00-19:00"]  # second calendar counts
    ok, why = gcal.check_slot(datetime(2026, 11, 13, 14, 30, tzinfo=ROME), 30)
    assert not ok and "14:00-15:00" in why


def test_book_writes_and_rechecks(gcal, store):
    e = gcal.book(datetime(2026, 11, 10, 17, 0, tzinfo=ROME), 45, "Pulizia — Studio", location="Studio", notes="Ref: A1")
    assert e["id"] == "new1" and not e.get("dry_run")
    ins = [c for c in gcal.svc.calls if c[0] == "insert"][0]
    assert ins[1] == "primary" and ins[2]["extendedProperties"]["private"]["callagent"] == "1"
    assert ins[2]["start"]["timeZone"] == "Europe/Rome" and "Ref: A1" in ins[2]["description"]
    # the new event is now busy, and shows as ours
    assert any(x.get("created_by") == "callagent" for x in gcal.events(date(2026, 11, 10), date(2026, 11, 10)))
    with pytest.raises(ValueError):
        gcal.book(datetime(2026, 11, 10, 17, 15, tzinfo=ROME), 30, "clash")


def test_dry_run_does_not_write(store):
    g = GoogleCalendar(FakeService(store), "Europe/Rome", write=False)
    e = g.book(datetime(2026, 11, 10, 17, 0, tzinfo=ROME), 45, "x")
    assert e["dry_run"] and not [c for c in g.svc.calls if c[0] == "insert"]


def test_cache_avoids_refetching(gcal):
    gcal.free_windows(date(2026, 11, 9), date(2026, 11, 20))
    n = len([c for c in gcal.svc.calls if c[0] == "list"])
    gcal.free_windows(date(2026, 11, 9), date(2026, 11, 20))
    assert len([c for c in gcal.svc.calls if c[0] == "list"]) == n


def test_toolbox_on_google(cfg, gcal):
    sc = Scenario.from_file(ROOT / "scenarios" / "it_dentista.toml")
    tb = ToolBox(CallSession(cfg, sc, gcal))
    assert tb.check_slot("2026-11-10T17:00")["ok"]
    r = tb.call("book_event", {"start": "2026-11-10T17:00", "confirmed_by_callee": True})
    assert r["ok"] and tb.s.booking["id"] == "new1"


def test_relative_days():
    today = date(2026, 11, 17)
    assert resolve_day("+1", today) == date(2026, 11, 18)
    assert resolve_day("+2w", today) == date(2026, 12, 1)
    assert resolve_day("today", today) == today and resolve_day("tomorrow", today) == date(2026, 11, 18)
    assert resolve_day("2026-11-09", today) == date(2026, 11, 9)
    sc = Scenario.from_file(ROOT / "scenarios" / "live_it_dentista.toml", resolve=False)
    assert sc.is_relative and sc.window_start == "+1"
    r = sc.resolved(today)
    assert (r.window_start, r.window_end) == (date(2026, 11, 18), date(2026, 12, 1))


def test_choose_and_prepare(cfg, monkeypatch):
    from dataclasses import replace

    practice = Scenario.from_file(ROOT / "scenarios" / "it_dentista.toml")
    live = Scenario.from_file(ROOT / "scenarios" / "live_it_dentista.toml", resolve=False)
    gcfg = replace(cfg, calendar_backend="google")
    assert calendars.choose(gcfg, practice) == "mock"  # practice scenarios stay on the practice calendar
    assert calendars.choose(gcfg, live) == "google"
    assert calendars.choose(cfg, live) == "mock" and calendars.choose(cfg, live, "google") == "google"

    sc, cal = calendars.prepare(cfg, ROOT / "scenarios" / "it_dentista.toml")
    assert cal.kind == "mock" and not clock.is_real()

    # Google not connected: a clear message, and the real clock is on
    gcfg = replace(cfg, calendar_backend="google", google_token_file=cfg.logs_dir / "nope.json")
    with pytest.raises(GoogleNotConnected, match="agent.gcal connect"):
        calendars.prepare(gcfg, ROOT / "scenarios" / "live_it_dentista.toml")
    assert clock.is_real()

    # an old fixed-date scenario forced onto Google is refused
    monkeypatch.setattr("agent.calendar_google.GoogleCalendar.from_config", classmethod(lambda c, cfg: gcal_stub()))
    with pytest.raises(SystemExit, match="in the past"):
        calendars.prepare(gcfg, ROOT / "scenarios" / "it_ristorante.toml", override="google")


def gcal_stub():
    return GoogleCalendar(FakeService({}), "Europe/Rome")


def test_declined_offer_is_not_repeated(cfg, tmp_path):
    import json

    from agent.calendar_mock import MockCalendar

    seed = json.loads((ROOT / "data" / "mock_calendar.seed.json").read_text())
    (tmp_path / "cal.json").write_text(json.dumps(seed))
    sc = Scenario.from_file(ROOT / "scenarios" / "en_restaurant.toml")
    tb = ToolBox(CallSession(cfg, sc, MockCalendar(tmp_path / "cal.json")))
    tb.note_day(sc.opening)
    tb.note_agent("Would a table at eight o'clock on Friday the thirteenth be possible?")
    note = tb.precheck("I just said it's not possible. What about nine thirty?")
    assert "already said no to: Friday 2026-11-13 20:00" in note
    assert tb.check_slot("2026-11-13T20:00")["ok"] is False
    # "no problem" is not a refusal
    tb2 = ToolBox(CallSession(cfg, sc, MockCalendar(tmp_path / "cal.json")))
    tb2.note_agent("Would Saturday the fourteenth at eight o'clock work?")
    assert tb2.precheck("No problem, see you then.") is None and not tb2.declined


def test_day_and_month_phrases():
    from agent.timeparse import find_day, find_proposals

    a = date(2026, 11, 17)
    assert find_day("I can do 27th November at 12.", "en", a) == date(2026, 11, 27)
    assert find_day("Let's do 25th November at 1 p.m.", "en", a) == date(2026, 11, 25)
    assert find_day("Okay, I can make... Eighteenth November at eight p.m.", "en", a) == date(2026, 11, 18)
    assert find_day("How about November the 20th?", "en", a) == date(2026, 11, 20)
    assert find_day("il 19 novembre alle nove", "it", a) == date(2026, 11, 19)
    assert find_day("dia vinte e dois de novembro", "pt", a) == date(2026, 11, 22)
    assert find_day("the 3rd of January", "en", a) == date(2027, 1, 3)
    p = find_proposals("Eighteenth November at eight p.m.", "en", a, date(2026, 11, 17))
    assert p and p[0].day == date(2026, 11, 18) and p[0].hour == 8 and p[0].period == "pm"


def test_short_reference_needs_a_cue():
    from agent.dates import code_in_speech

    assert code_in_speech("five", ["Yes, at nine, it's five."], "en") is None
    assert code_in_speech("5", ["Your booking number is five."], "en") == "5"
    assert code_in_speech("G42", ["Lovely, booked. G four two."], "en") == "G42"


def test_opening_checked_against_calendar(cfg, tmp_path):
    import json

    from agent.calendar_mock import MockCalendar

    seed = json.loads((ROOT / "data" / "mock_calendar.seed.json").read_text())
    (tmp_path / "cal.json").write_text(json.dumps(seed))
    sc = Scenario.from_file(ROOT / "scenarios" / "it_ristorante.toml")  # asks Fri 13 at 20:30: the owner is busy 20-21
    tb = ToolBox(CallSession(cfg, sc, MockCalendar(tmp_path / "cal.json")))
    new = tb.checked_opening(sc.opening)
    assert "otto e mezza" not in new and new.endswith("A che ora avreste disponibilità?")
    assert "venerdì tredici novembre." in new
    # a time that works is left alone
    ok_opening = "Vorrei prenotare un tavolo per due persone per sabato quattordici novembre, alle nove di sera."
    assert tb.checked_opening(ok_opening) == ok_opening


def test_refusal_names_the_alternative_and_booking_names_the_time(cfg, tmp_path):
    import json

    from agent.calendar_mock import MockCalendar

    seed = json.loads((ROOT / "data" / "mock_calendar.seed.json").read_text())
    (tmp_path / "cal.json").write_text(json.dumps(seed))
    sc = Scenario.from_file(ROOT / "scenarios" / "it_ristorante.toml")
    tb = ToolBox(CallSession(cfg, sc, MockCalendar(tmp_path / "cal.json")))
    r = tb.check_slot("2026-11-13T20:30")
    assert not r["ok"] and "propose 21:00" in r["say"] and "Never propose 20:30" in r["say"]
    b = tb.call("book_event", {"start": "2026-11-13T21:00", "confirmed_by_callee": True})
    assert b["ok"] and b["booked_for"] == "Friday 2026-11-13 21:00" and "21:00" in b["say"]


def test_overrides_from_the_app(cfg, monkeypatch):
    import json

    import pytest as _pt

    sc = Scenario.from_file(ROOT / "scenarios" / "live_it_ristorante.toml", resolve=False)
    o = sc.with_overrides({"window_start": "+2", "latest_hour": "20", "allow_weekends": False,
                           "notes": "Solo venerdì.", "party_size": "", "bogus": "x"})
    assert (o.window_start, o.latest_hour, o.allow_weekends, o.notes, o.party_size) == ("+2", 20, False, "Solo venerdì.", 2)
    with _pt.raises(ValueError):
        sc.with_overrides({"earliest_hour": "25"})
    with _pt.raises(ValueError):
        sc.with_overrides({"window_end": "next tuesday"})
    monkeypatch.setenv("CALLAGENT_OVERRIDES", json.dumps({"latest_hour": "20", "notes": "Solo venerdì."}))
    sc2, _ = calendars.prepare(cfg, ROOT / "scenarios" / "live_it_ristorante.toml")
    assert sc2.latest_hour == 20 and sc2.notes == "Solo venerdì."


def test_still_holding():
    from agent.speech import is_still_holding

    assert is_still_holding("Check first on my calendar.", "en")
    assert not is_still_holding("Okay, I'm back.", "en")
    assert not is_still_holding("Friday at eight thirty?", "en")
    assert not is_still_holding("Allora, venerdì alle nove.", "it")


def test_last_mentioned_day_wins():
    from agent.timeparse import find_day

    a = date(2026, 11, 19)
    assert find_day("Okay, so Thursday, no. What about... Friday at eight thirty p.m.?", "en", a) == date(2026, 11, 20)
    from datetime import timedelta

    assert find_day("Not tonight, but tomorrow at nine", "en", a) == clock.today() + timedelta(days=1)
