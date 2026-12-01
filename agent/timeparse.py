"""Find the day/time a business proposes ("sabato alle nove", "dieci e mezza", "às 21h30", "quinta
dia doze às dez") so the code can check the calendar BEFORE the model answers.

Deliberately conservative: an hour word only counts as a time after "alle/ore/às/as/pelas..." or
before "e mezza/e meia/..." so "due persone" or "duas pessoas" are never read as 2 o'clock.
Morning/evening is resolved later by ToolBox._dt using the scenario's hours.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta

from . import clock
from .dates import DAY_WORDS, WEEKDAY_PATTERNS, _day_regex
from .languages import get as get_lang

HOUR_WORDS = {
    "en": {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
           "ten": 10, "eleven": 11, "twelve": 12, "noon": 12, "midday": 12},
    "it": {"una": 1, "l'una": 1, "due": 2, "tre": 3, "quattro": 4, "cinque": 5, "sei": 6, "sette": 7,
           "otto": 8, "nove": 9, "dieci": 10, "undici": 11, "dodici": 12, "mezzogiorno": 12,
           "tredici": 13, "quattordici": 14, "quindici": 15, "sedici": 16, "diciassette": 17,
           "diciotto": 18, "diciannove": 19, "venti": 20, "ventuno": 21, "ventidue": 22, "ventitré": 23,
           "ventitre": 23},
    "pt": {"uma": 1, "duas": 2, "três": 3, "tres": 3, "quatro": 4, "cinco": 5, "seis": 6, "sete": 7,
           "oito": 8, "nove": 9, "dez": 10, "onze": 11, "doze": 12, "meio-dia": 12, "meio dia": 12,
           "treze": 13, "catorze": 14, "quinze": 15, "dezasseis": 16, "dezassete": 17, "dezoito": 18,
           "dezanove": 19, "vinte": 20, "vinte e uma": 21, "vinte e duas": 22, "vinte e três": 23},
}
# minute phrases: (regex, minutes); "meno un quarto"/"menos um quarto" = -15
MINUTES = {
    "en": [(r"thirty", 30), (r"fifteen", 15), (r"forty[- ]five", 45), (r"o'?clock", 0), (r"ten", 10),
           (r"twenty", 20), (r"oh five", 5)],
    "it": [(r"e\s+mezz[ao]|mezz[ao]|e\s+trenta", 30), (r"e\s+un\s+quarto|e\s+quindici", 15),
           (r"e\s+tre\s+quarti|e\s+quarantacinque", 45), (r"meno\s+un\s+quarto", -15), (r"e\s+dieci", 10),
           (r"e\s+venti", 20)],
    "pt": [(r"e\s+meia|e\s+trinta", 30), (r"e\s+um\s+quarto|e\s+quinze", 15),
           (r"e\s+três\s+quartos|e\s+quarenta\s+e\s+cinco", 45), (r"menos\s+um\s+quarto", -15),
           (r"e\s+dez", 10), (r"e\s+vinte", 20)],
}
TRIGGER = {
    # no "for": "a table for two" must not become 2 o'clock
    "en": r"(?:at|around|about|from|say)",
    "it": r"(?:alle|all'|ore|le|per\s+le|verso\s+le|dalle|a\s+partire\s+dalle)",
    "pt": r"(?:às|as|das|pelas|para\s+as|a\s+partir\s+das|lá\s+para\s+as|à)",
}
_EN_H = r"(?:\d|\b(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirty|fifteen|forty[- ]five))"
AM = {"en": re.compile(_EN_H + r"\s*(?:am|a\.m\.)(?!\w)|\bin the morning\b"),
      **{"it": re.compile(r"\b(di|della|del)\s+mattin[ao]\b|\bmattina\b"), "pt": re.compile(r"\bda\s+manh[aã]\b")}}
PM = {"en": re.compile(_EN_H + r"\s*(?:pm|p\.m\.)(?!\w)|\bin the (evening|afternoon)\b|\btonight\b"),
      **{"it": re.compile(r"\b(di|della|del)\s+(sera|pomeriggio)\b"), "pt": re.compile(r"\bda\s+(tarde|noite)\b")}}
RELATIVE_DAYS = {"en": {"today": 0, "tonight": 0, "tomorrow": 1}, "it": {"oggi": 0, "domani": 1, "dopodomani": 2}, "pt": {"hoje": 0, "amanhã": 1, "amanha": 1}}


@dataclass(frozen=True)
class Proposal:
    day: date
    hour: int
    minute: int
    period: str | None = None  # "am" ("di mattina", "da manhã") | "pm" ("di sera", "da tarde") | None

    def iso(self) -> str:
        return f"{self.day.isoformat()}T{self.hour:02d}:{self.minute:02d}"


def _alt(words) -> str:
    return "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True))


def _month_res(lang: str) -> tuple[str, list[str]]:
    months = [m.lower() for m in get_lang(lang).months]
    return "(" + "|".join(months) + ")", months


def _date_in(day: int, month: int, anchor: date) -> date | None:
    """Day + month -> the next such date on or after (roughly) the anchor."""
    for year in (anchor.year, anchor.year + 1):
        try:
            d = date(year, month, day)
        except ValueError:
            return None
        if d >= anchor - timedelta(days=31):
            return d
    return None


def _day_number(raw: str, lang: str) -> int | None:
    return int(raw) if raw.isdigit() else DAY_WORDS[lang].get(raw)


def find_day(text: str, lang: str, anchor: date) -> date | None:
    """Day + month ("27th November", "il 18 novembre", "November 18th"), weekday (+ optional day number),
    a bare day number after 'il/dia/the', or today/tomorrow."""
    low = text.lower()
    day_re = _day_regex(lang)
    month_re, months = _month_res(lang)
    m = re.search(rf"\b{day_re}\s+(?:of\s+|de\s+|di\s+)?{month_re}\b", low)
    if m and _day_number(m.group(1), lang):
        d = _date_in(_day_number(m.group(1), lang), months.index(m.group(2)) + 1, anchor)
        if d:
            return d
    if lang == "en":
        m = re.search(rf"\b{month_re}\s+(?:the\s+)?{day_re}\b", low)
        if m and _day_number(m.group(2), lang):
            d = _date_in(_day_number(m.group(2), lang), months.index(m.group(1)) + 1, anchor)
            if d:
                return d
    # Weekdays and today/tomorrow: the one mentioned LAST wins ("Thursday no... Friday at 8:30?").
    found: list[tuple[int, date]] = []
    for word, delta in RELATIVE_DAYS[lang].items():
        for m in re.finditer(rf"\b{word}\b", low):
            found.append((m.start(), clock.today() + timedelta(days=delta)))
    for wd_index, pat in enumerate(WEEKDAY_PATTERNS[lang]):
        for m in re.finditer(rf"\b{pat}\b(?:,?\s+(?:dia\s+|il\s+|the\s+)?{day_re}\b)?", low):
            raw = m.group(1)
            d = None
            if raw:  # weekday + number: a date only if it falls on that weekday ("venerdì tredici"),
                # otherwise it's a time ("venerdì dieci e mezza" = Friday at 10:30)
                n = int(raw) if raw.isdigit() else DAY_WORDS[lang].get(raw)
                if n:
                    cand = _next_with_day(anchor, n)
                    if cand and cand.weekday() == wd_index:
                        d = cand
            if d is None:
                d = anchor
                while d.weekday() != wd_index:
                    d += timedelta(days=1)
            found.append((m.start(), d))
    if found:
        return max(found)[1]
    m = re.search(rf"\b(?:il|dia|no\s+dia|the|on\s+the)\s+{day_re}\b", low)
    if m:
        raw = m.group(1)
        n = int(raw) if raw.isdigit() else DAY_WORDS[lang].get(raw)
        return _next_with_day(anchor, n) if n else None
    return None


def _next_with_day(anchor: date, n: int) -> date | None:
    for months_ahead in range(0, 3):
        y, m = anchor.year, anchor.month + months_ahead
        y, m = y + (m - 1) // 12, (m - 1) % 12 + 1
        try:
            d = date(y, m, n)
        except ValueError:
            continue
        if d >= anchor - timedelta(days=1):
            return d
    return None


def find_times(text: str, lang: str) -> list[tuple[int, int]]:
    """All (hour, minute) mentioned. Hours may be 1-12 (am/pm resolved later)."""
    low = " " + text.lower().replace("’", "'") + " "
    out: list[tuple[int, int]] = []
    # 21:30 / 21.30 / 21h30 / 21h
    for m in re.finditer(r"\b([01]?\d|2[0-3])\s*(?:[:.]|h)\s*([0-5]\d)?\b", low):
        if m.group(2) is None and "h" not in m.group(0):
            continue
        out.append((int(m.group(1)), int(m.group(2) or 0)))
    if lang == "en":
        _english_forms(low, out)
    hw = _alt(HOUR_WORDS[lang])
    mins = "|".join(f"(?:{p})" for p, _ in MINUTES[lang])
    # trigger + (digit | hour word) [+ minutes], or hour word + minutes without trigger
    pat = re.compile(
        rf"(?:{TRIGGER[lang]}\s+(\d{{1,2}}(?![:.h]\d)|{hw})|\b({hw}))\s*(?:\s*({mins}))?(?=\W)", re.I
    )
    for m in pat.finditer(low):
        word, bare, minute_txt = m.group(1), m.group(2), m.group(3)
        if bare and not minute_txt:
            continue  # "due persone": an hour word alone, without "alle"/"e mezza", isn't a time
        token = (word or bare).lower()
        hour = int(token) if token.isdigit() else HOUR_WORDS[lang].get(token)
        if hour is None or hour > 23:
            continue
        minute = 0
        if minute_txt:
            for p, val in MINUTES[lang]:
                if re.fullmatch(p, minute_txt.strip(), re.I):
                    minute = val
                    break
        if minute < 0:
            hour, minute = hour - 1, 60 + minute
        if (hour, minute) not in out:
            out.append((hour, minute))
    return out


def _english_forms(low: str, out: list[tuple[int, int]]) -> None:
    """'8pm', '8:30 pm', 'half past eight', 'quarter to nine', 'twenty past seven'."""
    for m in re.finditer(r"\b(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)", low):
        h, mi = int(m.group(1)), int(m.group(2) or 0)
        if h <= 12 and (h, mi) not in out:
            out.append((h, mi))
    hw = _alt(HOUR_WORDS["en"])
    rel = {"half": 30, "quarter": 15, "twenty-five": 25, "twenty five": 25, "twenty": 20, "ten": 10, "five": 5}
    for m in re.finditer(rf"\b(half|quarter|twenty[- ]five|twenty|ten|five)\s+(past|after|to)\s+(\d{{1,2}}|{hw})\b", low):
        base = m.group(3)
        h = int(base) if base.isdigit() else HOUR_WORDS["en"][base]
        mins = rel[m.group(1).replace("-", " ")]
        if m.group(2) == "to":
            h, mins = h - 1, 60 - mins
        if (h, mins) not in out:
            out.append((h, mins))


def find_proposals(text: str, lang: str, anchor: date, focus_day: date | None) -> list[Proposal]:
    """Times in `text`, on the day named in `text` or else the day being discussed (`focus_day`)."""
    get_lang(lang)
    times = find_times(text, lang)
    if not times:
        return []
    day = find_day(text, lang, anchor) or focus_day
    if not day:
        return []
    low = text.lower()
    period = None
    if PM[lang].search(low):
        period = "pm"
    elif AM[lang].search(low):
        period = "am"
    return [Proposal(day, h, m, period) for h, m in times]
