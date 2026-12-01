"""Tools the LLM can call during a call.

Defined once, framework-neutral:
  TOOL_SPECS  JSON-schema specs (used for Pipecat FunctionSchema and for the text-mode chat)
  ToolBox     pure-Python implementations returning dicts; no audio/LLM dependencies,
              so they are unit-tested directly.

Guardrails live HERE, in code, not only in the prompt:
  - book_event refuses unless confirmed_by_callee is true and the slot passes check_slot
  - only one booking per call
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from . import clock
from .dates import code_in_speech
from .session import CallSession
from .speech import is_confirmation, is_rejection
from .timeparse import find_day, find_proposals

NOT_OK_HINT = (
    "Say only that this time is not possible for you (no reason). Then ask for another option, or "
    "offer a start time from free_that_day where the whole appointment fits."
)

NO_TIME_THAT_DAY = (
    "Say only that this time is not possible for you (no reason). The owner has NO free time that day, "
    "so do not offer any time on that day: ask for a different day, or use check_calendar first."
)

OUTCOMES = ["booked", "no_slot", "escalated", "ticket_opened", "callee_refused", "other"]

TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "check_calendar",
        "description": (
            "Return the owner's free time ranges between two dates, already filtered by the request's "
            "constraints. Use BEFORE proposing or accepting any time."
        ),
        "properties": {
            "date_from": {"type": "string", "description": "Start date, YYYY-MM-DD"},
            "date_to": {"type": "string", "description": "End date, YYYY-MM-DD"},
        },
        "required": ["date_from", "date_to"],
    },
    {
        "name": "check_slot",
        "description": "Check whether a specific time offered by the callee works for the owner.",
        "properties": {
            "start": {"type": "string", "description": "Start, YYYY-MM-DDTHH:MM local time"},
        },
        "required": ["start"],
    },
    {
        "name": "book_event",
        "description": (
            "Save the booking in the owner's calendar. Only call AFTER reading the date and time back to "
            "the callee and getting an explicit confirmation."
        ),
        "properties": {
            "start": {"type": "string", "description": "Start, YYYY-MM-DDTHH:MM local time"},
            "confirmed_by_callee": {
                "type": "boolean",
                "description": "true only if the callee confirmed the date and time you read back",
            },
            "confirmation_reference": {
                "type": "string",
                "description": "Booking number/code given by the callee, if any",
            },
            "notes": {"type": "string", "description": "Useful notes (e.g. bring documents, quoted price)"},
        },
        "required": ["start", "confirmed_by_callee"],
    },
    {
        "name": "send_dtmf",
        "description": "Press phone keys in an automated menu (e.g. '1', '2#', a customer number).",
        "properties": {"digits": {"type": "string", "description": "Digits 0-9, * or #"}},
        "required": ["digits"],
    },
    {
        "name": "escalate",
        "description": (
            "Use when the request goes out of scope: they ask for data you don't have, payment, a contract, "
            "or no time works. Then say goodbye politely and end the call."
        ),
        "properties": {"reason": {"type": "string", "description": "Reason, in a few words"}},
        "required": ["reason"],
    },
    {
        "name": "end_call",
        "description": "End the call. Only call after saying goodbye.",
        "properties": {
            "outcome": {"type": "string", "enum": OUTCOMES},
            "summary": {
                "type": "string",
                "description": "Summary for the owner, in the call's language: outcome, date/time, reference, next steps",
            },
        },
        "required": ["outcome", "summary"],
    },
]


# Said instead of a time when the scripted opening asked for a time the owner can't make.
ASK_WHEN = {
    "it": "A che ora avreste disponibilità?",
    "pt": "A que horas teriam disponibilidade?",
    "en": "What times would you have?",
}


class ToolBox:
    def __init__(self, session: CallSession):
        self.s = session
        self.sc = session.scenario
        self.cal = session.calendar
        self.owner = (session.config.owner_name or "the owner").split()[0]  # first name, for the model's notes
        # The business's time zone; by default yours (TIMEZONE in .env).
        self.tz = ZoneInfo(self.sc.timezone or session.config.timezone)
        self.ended = False
        self.pending_slot: str | None = None  # last start that check_slot approved, not yet booked
        self.focus_day: date | None = None  # the day currently being discussed (for "e alle nove?")
        self.last_offer: list[datetime] = []  # times in our last line
        self.declined: dict[str, str] = {}  # times we offered and the business said no to: iso -> label

    # --- helpers ---
    def _dt(self, s: str, period: str | None = None) -> datetime:
        dt = datetime.fromisoformat(s.strip().replace(" ", "T"))
        dt = dt if dt.tzinfo else dt.replace(tzinfo=self.tz)
        if period == "am":
            return dt
        if period == "pm" and dt.hour < 12:
            return dt + timedelta(hours=12)
        # People say "alle cinque" for 17:00 and, at dinner, "dieci e mezza" for 22:30: an hour before
        # the scenario's earliest hour is read as the afternoon/evening one.
        if dt.hour < self.sc.earliest_hour and dt.hour < 12 and dt.hour + 12 <= 23:
            dt = dt + timedelta(hours=12)
        return dt

    def note_day(self, text: str) -> None:
        """Remember the day being discussed, from either side ("venerdì 13, sì" / "proviamo sabato")."""
        if not text:
            return
        anchor = max(self.sc.window_start or clock.today(), clock.today())
        d = find_day(text, self.sc.language, anchor)
        if d:
            self.focus_day = d

    def checked_opening(self, opening: str) -> str:
        """The scripted opening asks for one concrete time: make sure the owner can actually make it.

        If not, drop the time and ask the business what they have, instead of requesting a slot we'd
        then have to refuse ourselves.
        """
        if not opening:
            return opening
        lang = self.sc.language
        anchor = max(self.sc.window_start or clock.today(), clock.today())
        props = find_proposals(opening, lang, anchor, None)
        if not props:
            return opening
        dt = self._dt(props[0].iso(), props[0].period)
        ok, reason = self.cal.check_slot(dt, self.sc.duration_minutes, **self._slot_kwargs())
        self.s.log("system", event="opening_check", slot=dt.isoformat(), ok=ok, _reason=reason)
        if ok:
            self.pending_slot = dt.isoformat()  # "sì, va bene" to our own request can then be booked
            return opening
        cut = _cut_before_time(opening, lang)
        new = f"{cut} {ASK_WHEN[lang]}" if cut else opening
        print(f"  [the opening asked for {dt:%a %d %b %H:%M}, but {self.owner} can't ({reason}): asking for their times instead]")
        return new

    def note_agent(self, text: str) -> None:
        """After each agent line: day in focus, and which times we just offered."""
        if not text:
            return
        self.note_day(text)
        anchor = max(self.sc.window_start or clock.today(), clock.today())
        props = find_proposals(text, self.sc.language, anchor, self.focus_day)
        self.last_offer = [self._dt(p.iso(), p.period) for p in props[:2]]

    def _note_declined(self, callee_text: str) -> None:
        """If the business turned down the time we just offered, remember it and remind the model."""
        if self.last_offer and is_rejection(callee_text, self.sc.language):
            for dt in self.last_offer:
                if dt.isoformat() != self.pending_slot:
                    self.declined[dt.isoformat()] = f"{self._weekday(dt)} {dt:%Y-%m-%d %H:%M}"
                    self.s.log("system", event="declined", slot=dt.isoformat(), heard=callee_text)
        self.last_offer = []

    def _declined_note(self) -> str | None:
        if not self.declined:
            return None
        return ("[the business already said no to: " + "; ".join(self.declined.values())
                + ". Never propose those again; ask what they can do instead, or try another day.]")

    def precheck(self, callee_text: str) -> str | None:
        """Check the calendar for every time the callee just proposed, before the model answers.

        Returns a note to append to the callee's message (English, for the model only), or None.
        """
        if not callee_text or self.s.booking:
            return None  # after the booking, times they mention ("show up at 8:30") are the booking itself
        self._note_declined(callee_text)
        self.note_day(callee_text)
        anchor = max(self.sc.window_start or clock.today(), clock.today())
        props = find_proposals(callee_text, self.sc.language, anchor, self.focus_day)
        if not props:
            return self._declined_note()
        parts = []
        for pr in props[:3]:
            dt = self._dt(pr.iso(), pr.period)
            ok, reason = self.cal.check_slot(dt, self.sc.duration_minutes, **self._slot_kwargs())
            self.focus_day = dt.date()
            label = f"{self._weekday(dt)} {dt:%Y-%m-%d %H:%M}"
            if ok and not is_rejection(callee_text, self.sc.language):
                self.declined.pop(dt.isoformat(), None)  # they're offering it now after all
            if ok:
                self.pending_slot = dt.isoformat()
                parts.append(f"{label}: WORKS for {self.owner}")
            else:
                parts.append(f"{label}: does NOT work (don't explain why)")
            self.s.log("system", event="precheck", heard=callee_text, slot=dt.isoformat(), ok=ok, _reason=reason)
        note = (
            "[automatic calendar check of the time(s) the callee just mentioned: " + "; ".join(parts)
            + ". If the callee is OFFERING a time that works, accept it, read it back and ask them to confirm."
            " If they said that time is full or unavailable, ignore it. Never refuse a time marked WORKS.]"
        )
        declined_note = self._declined_note()
        return f"{note}\n{declined_note}" if declined_note else note

    def _weekday(self, dt: datetime) -> str:
        return ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")[dt.weekday()]

    def _slot_kwargs(self) -> dict:
        return dict(
            window_start=self.sc.window_start,
            window_end=self.sc.window_end,
            earliest_hour=self.sc.earliest_hour,
            latest_hour=self.sc.latest_hour,
            allow_weekends=self.sc.allow_weekends,
            limit_start=self.sc.limit_start,
        )

    # --- tools ---
    def check_calendar(self, date_from: str, date_to: str) -> dict:
        d0, d1 = date.fromisoformat(date_from), date.fromisoformat(date_to)
        if self.sc.window_start:
            d0 = max(d0, self.sc.window_start)
        if self.sc.window_end:
            d1 = min(d1, self.sc.window_end)
        if d1 < d0:
            return {"owner_is_free": {}, "note": "Range is outside the date window the owner asked for."}
        if (d1 - d0).days > 14:
            d1 = d0 + timedelta(days=14)
        free = self.cal.free_windows(
            d0,
            d1,
            min_minutes=self.sc.duration_minutes,
            earliest_hour=self.sc.earliest_hour,
            latest_hour=self.sc.latest_hour,
            allow_weekends=self.sc.allow_weekends,
            tz=self.tz,
            limit_start=self.sc.limit_start,
        )
        return {
            "owner_is_free": free,
            "appointment_minutes": self.sc.duration_minutes,
            "note": (
                f"These are times {self.owner.upper()} is free, NOT the business's availability: never say 'there is "
                "availability'. "
                + ("Ranges are possible START times. " if self.sc.limit_start else
                   "The whole appointment must fit inside a range. ")
                + "Propose ONE start time (his preference first)."
            ),
        }

    def check_slot(self, start: str) -> dict:
        dt = self._dt(start)
        self.focus_day = dt.date()
        if dt.isoformat() in self.declined:
            return {"ok": False, "say": "The business already said no to this time. Don't offer it again: ask what "
                    "they can do, or try another day.", "_reason": "already declined by the business"}
        ok, reason = self.cal.check_slot(dt, self.sc.duration_minutes, **self._slot_kwargs())
        if ok:
            self.pending_slot = dt.isoformat()
            return {"ok": True, "say": f"{self.owner} can make it. Say it works, read it back, and ask them to confirm."}
        # The reason stays in the log only: models repeat it to the callee when they see it.
        free = self._free_on(dt.date())
        return {"ok": False, "free_that_day": free, "say": self._not_ok_say(dt, free), "_reason": reason}

    def _not_ok_say(self, dt: datetime, free: list[str]) -> str:
        """A concrete instruction ("propose 21:00 instead"): small models repeat the refused time otherwise."""
        if not free:
            return NO_TIME_THAT_DAY
        alt = self._nearest_start(dt, free)
        return (
            f"Say only that {dt:%H:%M} is not possible for you (no reason), then propose {alt} on the same day "
            f"instead. Never propose {dt:%H:%M} again."
        )

    def _nearest_start(self, dt: datetime, free: list[str]) -> str:
        """The free start time closest to dt, from ranges like "19:00-21:00" or "21:00"."""
        want = dt.hour * 60 + dt.minute
        best = None
        for r in free:
            a, _, b = r.partition("-")
            lo = int(a[:2]) * 60 + int(a[3:5])
            hi = int(b[:2]) * 60 + int(b[3:5]) if b else lo
            if b and not self.sc.limit_start:
                hi -= self.sc.duration_minutes  # the whole appointment must fit
            if hi < lo:
                hi = lo
            cand = min(max(want, lo), hi)
            cand = lo + ((cand - lo + 14) // 15) * 15 if cand > lo else cand  # round to a quarter hour
            cand = min(cand, hi)
            if best is None or abs(cand - want) < abs(best - want):
                best = cand
        return f"{best // 60:02d}:{best % 60:02d}"

    def _free_on(self, day: date) -> list[str]:
        if (self.sc.window_start and day < self.sc.window_start) or (self.sc.window_end and day > self.sc.window_end):
            return []
        free = self.cal.free_windows(
            day, day, min_minutes=self.sc.duration_minutes, earliest_hour=self.sc.earliest_hour,
            latest_hour=self.sc.latest_hour, allow_weekends=self.sc.allow_weekends, tz=self.tz,
            limit_start=self.sc.limit_start,
        )
        return free.get(day.isoformat(), [])

    def book_event(
        self,
        start: str,
        confirmed_by_callee: bool,
        confirmation_reference: str = "",
        notes: str = "",
    ) -> dict:
        if self.s.booking:
            return {"ok": False, "error": "A booking was already made in this call."}
        if not confirmed_by_callee:
            return {"ok": False, "error": "Read the date and time back to the callee and wait for their confirmation first."}
        dt = self._dt(start)
        ok, reason = self.cal.check_slot(dt, self.sc.duration_minutes, **self._slot_kwargs())
        if not ok:
            free = self._free_on(dt.date())
            return {"ok": False, "error": "Slot does not work.", "free_that_day": free,
                    "say": self._not_ok_say(dt, free), "_reason": reason}
        ref_note = None
        if confirmation_reference:
            # Only keep a reference the callee actually said in the last few turns (models invent them).
            heard = code_in_speech(confirmation_reference, self.s.callee_lines[-4:], self.sc.language)
            if heard is None:
                ref_note = f"'{confirmation_reference}' was not said by the callee, so it was not saved."
            confirmation_reference = heard or ""
        title = f"{self.sc.goal.capitalize()} — {self.sc.business_name}"
        note_text = "; ".join(x for x in [notes, f"Ref: {confirmation_reference}" if confirmation_reference else ""] if x)
        event = self.cal.book(dt, self.sc.duration_minutes, title, location=self.sc.business_name, notes=note_text)
        self.pending_slot = None
        self.s.booking = {**event, "confirmation_reference": confirmation_reference, "timezone": str(self.tz)}
        return {
            "ok": True,
            "booked_for": f"{self._weekday(dt)} {dt:%Y-%m-%d %H:%M}",
            "reference": confirmation_reference or None,
            **({"reference_note": ref_note} if ref_note else {}),
            "say": (
                f"Booked for {self._weekday(dt)} at {dt:%H:%M}. Thank them and say goodbye in one or two short "
                f"sentences; if you repeat the time, it is {dt:%H:%M}. Do not mention the calendar or the booking "
                "system. Only mention a reference number if the callee gave one; never invent one."
            ),
        }

    def send_dtmf(self, digits: str) -> dict:
        clean = "".join(c for c in digits if c in "0123456789*#")
        if not clean:
            return {"ok": False, "error": "No valid digits."}
        # On a phone call (--phone) agent.bot also sends these as real DTMF through Asterisk.
        print(f"\n  [DTMF] ☎  {clean}\n")
        return {"ok": True, "sent": clean}

    def escalate(self, reason: str) -> dict:
        self.s.escalation = reason
        return {"ok": True, "instruction": "Say goodbye: the owner will get back to them. Then call end_call."}

    def end_call(self, outcome: str, summary: str) -> dict:
        if outcome not in OUTCOMES:
            outcome = "other"
        if outcome == "booked" and not self.s.booking:
            outcome = "other"
            summary = "[no booking recorded] " + summary
        self.s.outcome, self.s.summary = outcome, summary
        self.ended = True
        return {"ok": True}

    def auto_end(self) -> None:
        """Hang-up fallback when the model said goodbye but never called end_call."""
        if self.ended:
            return
        if self.s.booking:
            b = self.s.booking
            ref = f", ref {b['confirmation_reference']}" if b.get("confirmation_reference") else ""
            self.end_call("booked", f"{self.sc.business_name}: {b['start'][:16].replace('T', ' ')}{ref}")
        elif self.s.escalation:
            self.end_call("escalated", f"{self.sc.business_name}: {self.s.escalation}")
        else:
            self.end_call("other", f"{self.sc.business_name}: call ended without a result")
        self.s.log("system", event="auto_end", outcome=self.s.outcome)

    def maybe_auto_book(self, last_callee: str) -> bool:
        """Fallback: the business confirmed a slot we had checked, but the model didn't book it."""
        if self.s.booking or not self.pending_slot or not is_confirmation(last_callee, self.sc.language):
            return False
        if "?" in last_callee.split(".")[0] or last_callee.rstrip().endswith("?") and len(last_callee) < 40:
            return False  # "Va bene, ma alle nove?" is a counter-offer, not a confirmation
        r = self.book_event(self.pending_slot, confirmed_by_callee=True)
        self.s.log("system", event="auto_book", slot=self.pending_slot, ok=r.get("ok"))
        return bool(r.get("ok"))

    def has_result(self) -> bool:
        return bool(self.s.booking or self.s.escalation)

    # --- dispatch ---
    def call(self, name: str, args: dict[str, Any]) -> dict:
        fn = getattr(self, name, None)
        if name not in {t["name"] for t in TOOL_SPECS} or fn is None:
            result = {"ok": False, "error": f"Unknown tool: {name}"}
        else:
            try:
                result = fn(**args)
            except (TypeError, ValueError) as e:
                result = {"ok": False, "error": f"Invalid arguments: {e}"}
        self.s.log("tool", tool=name, args=args, result=result)
        return {k: v for k, v in result.items() if not k.startswith("_")}


def _cut_before_time(text: str, lang: str) -> str:
    """'... venerdì 13 novembre, alle otto e mezza di sera.' -> '... venerdì 13 novembre.'"""
    import re

    from .timeparse import TRIGGER, find_times

    for m in re.finditer(rf",?\s+\b{TRIGGER[lang]}\b", text, re.I):
        if find_times(text[m.start():], lang):
            head = text[:m.start()].rstrip(" ,;:")
            return head + "." if head and head[-1] not in ".!?" else head
    return ""
