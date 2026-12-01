"""Turn a request in plain words ("book a table for 2 at Il Girasole in Trastevere on Friday around 8:30")
into a Scenario the call agent can run, and back into a short plan you can confirm.

The LLM only extracts and fills in the request; dates are checked in code and the call itself still
runs with all the usual guards (calendar checks, one slot at a time, confirmed read-back).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import clock
from .config import Config
from .scenario import Scenario

LANG_TZ = {"it": "Europe/Rome", "pt": "Europe/Lisbon"}
CC_LANG = {"+39": "it", "+351": "pt", "+44": "en", "+1": "en", "+353": "en"}

PROMPT = """You prepare phone calls that an assistant makes for {owner}, who lives in {home}.
Now: {now} ({tz}). Today is {today_name} {today}.

Turn the user's request into JSON (no other text):
{{
  "business_query": "text to search the business on Google Maps: its name/type plus area or city ({home} if not said)",
  "phone": "a phone number only if the user wrote one, else empty",
  "task_type": "reservation" | "appointment" | "support",
  "call_language": "it" | "pt" | "en"   (the language the BUSINESS speaks: Italy=it, Portugal=pt; else en),
  "goal": "what to ask for, short, IN call_language (e.g. 'prenotare un tavolo per cena')",
  "window_start": "YYYY-MM-DD", "window_end": "YYYY-MM-DD",
  "earliest_hour": int, "latest_hour": int,
  "hours_limit": "start" | "end"   (restaurants: the START must be in the hours; appointments: must END by latest_hour),
  "allow_weekends": bool, "duration_minutes": int, "party_size": int or null,
  "preferences": "preferred day/time etc. IN call_language, short",
  "opening": "ONE sentence IN call_language asking for ONE concrete thing (day, time, people), polite, as the customer. No greeting, no 'I am an assistant'.",
  "notes": "in English: anything else the assistant must respect or mention (e.g. 'table outside if possible', 'only Friday works')",
  "missing": ["only essential info you can't guess, as a short question to the user (e.g. 'Which restaurant?')"]
}}

Rules for dates: compute real dates from today. "Friday" = the next Friday ({next_friday}). "this weekend" = the
coming Saturday-Sunday. "next week" = Monday to Friday of next week. Nothing said: today to 7 days from today.
Defaults: restaurant dinner 19-21 (start), 120 min, weekends ok; lunch 12-14 (start), 90 min;
dentist/doctor/hairdresser 9-19 (end), 45-60 min, weekdays only unless said; support calls: today, 9-18.
Never invent a business name or phone number."""

EDIT_PROMPT = """Here is a call request as JSON:
{current}

The user wants this change: "{edit}"
Now: {now} ({tz}). Today is {today_name} {today}.
Return the full updated JSON (same keys), changing only what the user asked. Keep "opening" and "preferences"
consistent with the change (in call_language). JSON only."""


@dataclass
class CallRequest:
    data: dict
    business: dict = field(default_factory=dict)  # lookup.Business as a dict (name, phone, address, hours...)

    @property
    def missing(self) -> list[str]:
        return [m for m in self.data.get("missing") or [] if m]

    @property
    def language(self) -> str:
        phone = self.business.get("phone") or self.data.get("phone") or ""
        for cc, lang in sorted(CC_LANG.items(), key=lambda kv: -len(kv[0])):
            if phone.startswith(cc):
                return lang
        lang = self.data.get("call_language") or "it"
        return lang if lang in ("it", "pt", "en") else "it"

    def to_json(self) -> str:
        return json.dumps({"data": self.data, "business": self.business}, ensure_ascii=False)

    @classmethod
    def from_json(cls, raw: str) -> "CallRequest":
        d = json.loads(raw)
        return cls(d["data"], d.get("business") or {})


def _context(cfg: Config) -> dict:
    tz = ZoneInfo(cfg.timezone)
    now = clock.now(tz)
    nxt = now.date() + timedelta(days=(4 - now.weekday()) % 7 or 7)
    return {"owner": cfg.owner_name, "home": cfg.timezone.split("/")[-1].replace("_", " "),
            "now": f"{now:%Y-%m-%d %H:%M}", "tz": cfg.timezone, "today": now.date().isoformat(),
            "today_name": f"{now:%A}", "next_friday": nxt.isoformat()}


def _ask(llm, cfg: Config, prompt: str) -> dict:
    resp = llm.chat.completions.create(**{**cfg.chat_kwargs(), "max_tokens": 900},
                                       messages=[{"role": "user", "content": prompt}])
    text = resp.choices[0].message.content or ""
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError(f"The model didn't return JSON: {text[:200]}")
    return json.loads(m.group(0))


def parse(text: str, cfg: Config, llm) -> CallRequest:
    data = _ask(llm, cfg, PROMPT.format(**_context(cfg)) + f"\n\nThe user's request:\n{text}")
    return CallRequest(_clean(data, cfg))


def edit(req: CallRequest, change: str, cfg: Config, llm) -> CallRequest:
    data = _ask(llm, cfg, EDIT_PROMPT.format(current=json.dumps(req.data, ensure_ascii=False), edit=change,
                                             **_context(cfg)))
    return CallRequest(_clean(data, cfg), req.business)


def _clean(d: dict, cfg: Config) -> dict:
    """Check what the model returned; fix what can be fixed, so a bad date never reaches a call."""
    today = clock.today(cfg.timezone)
    out = dict(d)

    def day(key: str, default: date) -> str:
        try:
            v = date.fromisoformat(str(d.get(key) or ""))
        except ValueError:
            v = default
        return max(v, today).isoformat()

    out["window_start"] = day("window_start", today)
    out["window_end"] = day("window_end", today + timedelta(days=7))
    if out["window_end"] < out["window_start"]:
        out["window_end"] = out["window_start"]

    def hour(key: str, default: int) -> int:
        try:
            v = int(d.get(key))
        except (TypeError, ValueError):
            v = default
        return min(max(v, 0), 23)

    out["task_type"] = d.get("task_type") if d.get("task_type") in ("reservation", "appointment", "support") else "appointment"
    out["earliest_hour"] = hour("earliest_hour", 19 if out["task_type"] == "reservation" else 9)
    out["latest_hour"] = hour("latest_hour", 21 if out["task_type"] == "reservation" else 19)
    if out["latest_hour"] <= out["earliest_hour"]:
        out["latest_hour"] = min(23, out["earliest_hour"] + 2)
    out["hours_limit"] = d.get("hours_limit") if d.get("hours_limit") in ("start", "end") else (
        "start" if out["task_type"] == "reservation" else "end")
    try:
        out["duration_minutes"] = max(15, min(int(d.get("duration_minutes") or 60), 480))
    except (TypeError, ValueError):
        out["duration_minutes"] = 60
    try:
        out["party_size"] = int(d["party_size"]) if d.get("party_size") else None
    except (TypeError, ValueError):
        out["party_size"] = None
    out["allow_weekends"] = bool(d.get("allow_weekends", out["task_type"] == "reservation"))
    for k in ("business_query", "phone", "goal", "preferences", "opening", "notes"):
        out[k] = str(d.get(k) or "").strip()
    out["missing"] = [str(m) for m in (d.get("missing") or []) if m]
    if not out["business_query"] and not out["phone"]:
        out["missing"] = out["missing"] or ["Which business should I call?"]
    return out


def to_scenario(req: CallRequest, cfg: Config, request_id: str) -> Scenario:
    d, lang = req.data, req.language
    name_key = {"it": "nome", "pt": "nome", "en": "name"}[lang]
    phone_key = {"it": "telefono", "pt": "telefone", "en": "phone"}[lang]
    tts = "elevenlabs" if lang == "en" and cfg.elevenlabs_api_key and cfg.elevenlabs_voices.get("en") else None
    return Scenario(
        id=f"wa-{request_id}",
        task_type=d["task_type"],
        business_name=req.business.get("name") or d.get("business_query") or "the business",
        goal=d.get("goal") or "fissare un appuntamento",
        language=lang,
        timezone=LANG_TZ.get(lang, cfg.timezone),
        duration_minutes=d["duration_minutes"],
        window_start=date.fromisoformat(d["window_start"]),
        window_end=date.fromisoformat(d["window_end"]),
        earliest_hour=d["earliest_hour"],
        latest_hour=d["latest_hour"],
        hours_limit=d["hours_limit"],
        opening=d.get("opening", ""),
        tts=tts,
        allow_weekends=d["allow_weekends"],
        party_size=d.get("party_size"),
        preferences=d.get("preferences", ""),
        allowed_details={name_key: "$OWNER_NAME", phone_key: "$OWNER_PHONE"},
        notes=d.get("notes", ""),
    )


# ----------------------------------------------------------------------------- TOML out
def _toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, date):
        return f'"{v.isoformat()}"'
    return json.dumps(str(v), ensure_ascii=False)  # JSON strings are valid TOML basic strings


def write_scenario(sc: Scenario, path: Path) -> Path:
    from dataclasses import fields

    lines, table = [], None
    for f in fields(sc):
        v = getattr(sc, f.name)
        if v is None or (f.name == "allowed_details"):
            if f.name == "allowed_details":
                table = v
            continue
        lines.append(f"{f.name} = {_toml_value(v)}")
    if table:
        lines += ["", "[allowed_details]"] + [f"{json.dumps(k, ensure_ascii=False)} = {_toml_value(v)}"
                                             for k, v in table.items()]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# ----------------------------------------------------------------------------- plan for the user
WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def _d(iso: str) -> str:
    d = date.fromisoformat(iso)
    return f"{WEEKDAYS[d.weekday()]} {d.day} {d:%b}"


def plan_text(req: CallRequest) -> str:
    d, b = req.data, req.business
    when = _d(d["window_start"]) if d["window_start"] == d["window_end"] else f"{_d(d['window_start'])} – {_d(d['window_end'])}"
    hours = (f"starting {d['earliest_hour']}:00–{d['latest_hour']}:00" if d["hours_limit"] == "start"
             else f"between {d['earliest_hour']}:00 and {d['latest_hour']}:00")
    lines = [f"📞 *{b.get('name') or d.get('business_query')}*"]
    if b.get("address"):
        lines.append(b["address"])
    lines.append(f"Number: {b.get('phone') or '?'}" + (f"  ({b['source']})" if b.get("source") else ""))
    if b.get("open_now") is not None:
        lines.append("Open now" if b["open_now"] else "⚠️ Closed now")
    if b.get("note"):
        lines.append(f"⚠️ {b['note']}")
    lines += [
        "",
        f"*Plan* ({req.language.upper()}): {d.get('goal')}" + (f", {d['party_size']} people" if d.get("party_size") else ""),
        f"When: {when}, {hours}" + ("" if d["allow_weekends"] else ", weekdays only") + f" · {d['duration_minutes']} min",
    ]
    if d.get("preferences"):
        lines.append(f"Prefers: {d['preferences']}")
    if d.get("notes"):
        lines.append(f"Instructions: {d['notes']}")
    if d.get("opening"):
        lines.append(f"First words: “{d['opening']}”")
    lines += ["", "Reply *yes* to call, *no* to cancel, or tell me what to change."]
    return "\n".join(lines)
