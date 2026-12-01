"""Deterministic fixes for things small models get wrong in speech: weekday/date pairs and
spoken reference codes.

fix_weekdays("martedì undici novembre", "it", ...) -> "mercoledì undici novembre" (2026-11-11 is a Wednesday)
spoken_to_code("B sette uno", "it") -> "B71"
"""

from __future__ import annotations

import re
from datetime import date, timedelta

from . import clock
from .languages import get as get_lang

_IT_UNITS = ["", "uno", "due", "tre", "quattro", "cinque", "sei", "sette", "otto", "nove"]
IT_DAYS = {
    **{w: i for i, w in enumerate(_IT_UNITS) if w},
    "primo": 1, "dieci": 10, "undici": 11, "dodici": 12, "tredici": 13, "quattordici": 14, "quindici": 15,
    "sedici": 16, "diciassette": 17, "diciotto": 18, "diciannove": 19, "venti": 20, "ventuno": 21,
    "ventidue": 22, "ventitré": 23, "ventitre": 23, "ventiquattro": 24, "venticinque": 25, "ventisei": 26,
    "ventisette": 27, "ventotto": 28, "ventinove": 29, "trenta": 30, "trentuno": 31,
}
_PT_UNITS = {"um": 1, "uma": 1, "dois": 2, "duas": 2, "três": 3, "tres": 3, "quatro": 4, "cinco": 5,
             "seis": 6, "sete": 7, "oito": 8, "nove": 9}
PT_DAYS = {
    **_PT_UNITS, "primeiro": 1, "dez": 10, "onze": 11, "doze": 12, "treze": 13, "catorze": 14,
    "quatorze": 14, "quinze": 15, "dezasseis": 16, "dezesseis": 16, "dezassete": 17, "dezessete": 17,
    "dezoito": 18, "dezanove": 19, "dezenove": 19, "vinte": 20, "trinta": 30,
    **{f"vinte e {w}": 20 + n for w, n in _PT_UNITS.items()},
    "trinta e um": 31,
}
_EN_ORD = ["first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth",
           "eleventh", "twelfth", "thirteenth", "fourteenth", "fifteenth", "sixteenth", "seventeenth",
           "eighteenth", "nineteenth", "twentieth"]
EN_DAYS = {
    **{w: i + 1 for i, w in enumerate(_EN_ORD)},
    **{f"twenty-{w}": 21 + i for i, w in enumerate(_EN_ORD[:9])},
    **{f"twenty {w}": 21 + i for i, w in enumerate(_EN_ORD[:9])},
    "thirtieth": 30, "thirty-first": 31, "thirty first": 31,
}
DAY_WORDS = {"it": IT_DAYS, "pt": PT_DAYS, "en": EN_DAYS}

DIGIT_WORDS = {
    "en": {"zero": "0", "oh": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6",
           "seven": "7", "eight": "8", "nine": "9"},
    "it": {"zero": "0", "uno": "1", "due": "2", "tre": "3", "quattro": "4", "cinque": "5", "sei": "6",
           "sette": "7", "otto": "8", "nove": "9"},
    "pt": {"zero": "0", "um": "1", "uma": "1", "dois": "2", "duas": "2", "três": "3", "tres": "3",
           "quatro": "4", "cinco": "5", "seis": "6", "sete": "7", "oito": "8", "nove": "9"},
}

WEEKDAY_PATTERNS = {
    "en": [r"monday", r"tuesday", r"wednesday", r"thursday", r"friday", r"saturday", r"sunday"],
    "it": [r"luned[iì]", r"marted[iì]", r"mercoled[iì]", r"gioved[iì]", r"venerd[iì]", r"sabato", r"domenica"],
    "pt": [r"segunda(?:-feira)?", r"ter[cç]a(?:-feira)?", r"quarta(?:-feira)?", r"quinta(?:-feira)?",
           r"sexta(?:-feira)?", r"s[aá]bado", r"domingo"],
}


def _day_regex(lang: str) -> str:
    words = sorted(DAY_WORDS[lang], key=len, reverse=True)  # longest first: "vinte e um" before "vinte"
    return r"(\d{1,2}(?=st|nd|rd|th|\b)|" + "|".join(re.escape(w) for w in words) + r")(?:st|nd|rd|th)?"


def fix_weekdays(text: str, lang: str, window_start: date | None = None, today: date | None = None) -> str:
    """Correct the weekday in "<weekday> [,] [dia/il] <day> [de] [<month>]" to match the actual date."""
    if not text:
        return text
    L = get_lang(lang)
    months = [m.lower() for m in L.months]
    anchor = max(window_start or clock.today(), today or clock.today()) if window_start else (today or clock.today())
    wd = "(" + "|".join(WEEKDAY_PATTERNS[lang]) + ")"
    month_re = "(" + "|".join(months) + ")"
    pat = re.compile(
        wd + r"(,?\s+(?:dia\s+|il\s+|the\s+)?)" + _day_regex(lang) + r"\b(?:(\s+(?:de\s+|of\s+)?)" + month_re + r")?",
        re.I,
    )

    def repl(m: re.Match) -> str:
        raw_day = m.group(3).lower()
        day = int(raw_day) if raw_day.isdigit() else DAY_WORDS[lang].get(raw_day)
        if not day or day > 31:
            return m.group(0)
        if m.group(5):
            month = months.index(m.group(5).lower()) + 1
            year = anchor.year if month >= anchor.month - 1 else anchor.year + 1
            candidates = [(year, month)]
        else:  # no month said: the first such day on/after the anchor
            candidates = [(anchor.year, anchor.month), ((anchor.replace(day=1) + timedelta(days=32)).year,
                                                         (anchor.replace(day=1) + timedelta(days=32)).month)]
        for y, mo in candidates:
            try:
                d = date(y, mo, day)
            except ValueError:
                continue
            if m.group(5) or d >= anchor - timedelta(days=1):
                right = L.weekdays[d.weekday()]
                said = m.group(1)
                if re.fullmatch(WEEKDAY_PATTERNS[lang][d.weekday()], said, re.I):
                    return m.group(0)  # already right
                if lang == "pt" and "-feira" not in said.lower() and "-feira" in right:
                    right = right.replace("-feira", "")  # keep the speaker's short style
                if said[:1].isupper():
                    right = right[:1].upper() + right[1:]
                return right + m.group(0)[len(said):]
        return m.group(0)

    return pat.sub(repl, text)


def spoken_to_code(text: str, lang: str) -> str:
    """'B sette uno' -> 'B71', 'M quatro cinco dois' -> 'M452', 'REF-778 12' -> 'REF77812'."""
    words = DIGIT_WORDS.get(lang, {})
    out = []
    for tok in re.findall(r"[A-Za-zÀ-ÿ]+|\d+", text or ""):
        low = tok.lower()
        if low in words:
            out.append(words[low])
        elif tok.isdigit() or len(tok) <= 3:
            out.append(tok.upper())
        # longer words ("codice", "referência") are filler, not part of a code
    return "".join(out)


# Words that introduce a booking reference. A very short "code" (one or two characters) only counts
# next to one of these: "at nine, it's fine" misheard as "it's five" is not reference 5.
REF_CUE = {
    "en": re.compile(r"\b(reference|ref|booking (number|code)|confirmation|code|number)\b", re.I),
    "it": re.compile(r"\b(riferimento|codice|numero|n\.)", re.I),
    "pt": re.compile(r"\b(refer[eê]ncia|c[oó]digo|n[uú]mero)", re.I),
}


def code_in_speech(code: str, callee_lines: list[str], lang: str) -> str | None:
    """Return the canonical code if the callee actually said it in the given lines, else None."""
    c = spoken_to_code(code, lang)
    if not c:
        return None
    heard = "".join(spoken_to_code(line, lang) for line in callee_lines)
    if c not in heard:
        return None
    if len(c) <= 2:
        cue = REF_CUE.get(lang)
        if not (cue and any(cue.search(line) for line in callee_lines if c in spoken_to_code(line, lang))):
            return None
    return c
