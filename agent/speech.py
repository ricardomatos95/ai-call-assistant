"""Guards on what the agent says out loud, in code, because small local models don't reliably
follow the prompt.

- strip_narration(): removes stage directions like "*waits silently*" and drops sentences where the model narrates its own actions ("Verifico la
  disponibilità...", "Procedo con la prenotazione...") or mentions the calendar/system.
- is_farewell(): detects a goodbye, so the call can be hung up even if the model forgets end_call.
"""

from __future__ import annotations

import re

_SENTENCE = re.compile(r"[^.!?…]+[.!?…]*\s*")

NARRATION = {
    "en": re.compile(
        r"^\W*(ok(ay)?[,.]?\s*|right[,.]?\s*|thanks?[^.!?]*?[,.]\s*)?"
        r"(let me check|i'?ll (just )?check|i will check|i'?m checking|checking|let me see|let me look|"
        r"i'?ll book|i'?m booking|booking that|proceeding|i'?ll go ahead)\b",
        re.I,
    ),
    "it": re.compile(
        r"^\W*(ok[,.]?\s*|bene[,.]?\s*|grazie[^.!?]*?[,.]\s*)?"
        r"(verifico|sto verificando|controllo|sto controllando|procedo|registro|sto registrando|"
        r"un attimo,? (che )?(verifico|controllo)|lasci(?:a)?mi (verificare|controllare))\b",
        re.I,
    ),
    "pt": re.compile(
        r"^\W*(ok[,.]?\s*|certo[,.]?\s*|obrigad[oa][^.!?]*?[,.]\s*)?"
        r"(verifico|vou verificar|estou a verificar|deixe-me verificar|deixa-me verificar|vou confirmar no|"
        r"vou registar|estou a registar|procedo|vou proceder|um momento,? (que )?vou verificar)\b",
        re.I,
    ),
}
SYSTEM_TALK = {
    "en": re.compile(r"\b(calendar|(?:his|her|their|the owner'?s) schedule|the system|my tools?)\b", re.I),
    "it": re.compile(r"\b(calendario|agenda di \w+|sistema|strumento)\b", re.I),
    "pt": re.compile(r"\b(calendário|agenda d[oa] \w+|sistema|ferramenta)\b", re.I),
}
FAREWELL = {
    "en": re.compile(r"\b(good ?bye|bye|have a (good|great|nice|lovely) (day|evening|night|one)|take care|cheers)\b", re.I),
    "it": re.compile(r"\b(arrivederci|buona serata|buona giornata|buona notte|a presto|salve)\b", re.I),
    "pt": re.compile(r"\b(adeus|até logo|até à próxima|tenha um bom dia|resto de um bom dia|boa tarde|boa noite|bom dia)\b", re.I),
}


# Anything in *asterisks*, [brackets] or (parentheses) is a stage direction, never speech.
STAGE_DIRECTION = re.compile(r"\*[^*]{1,120}\*|\[[^\]]{1,120}\]|\([^)]{1,120}\)")

CONFIRMATION = {
    "en": re.compile(r"\b(confirmed|booked|that'?s fine|perfect|great|done|all set|sounds good|lovely|no problem|that works)\b", re.I),
    "it": re.compile(r"\b(confermat[oa]|prenotat[oa]|fissat[oa]|segnat[oa]|perfetto|d'accordo|va bene|è fatta|a posto)\b", re.I),
    "pt": re.compile(r"\b(marcad[oa]|combinado|confirmad[oa]|registad[oa]|fica (?:marcad|registad|combinad)|perfeito|está bem|pode ser)\b", re.I),
}


def is_confirmation(text: str, lang: str) -> bool:
    pat = CONFIRMATION.get(lang)
    return bool(pat and text and pat.search(text))


# The business saying no to what we asked for ("I just said it's not possible", "siamo al completo").
REJECTION = {
    "en": re.compile(
        r"(^\W*no\b(?!\s+(problem|worries))|\b(not possible|isn'?t possible|not available|unavailable|fully booked|"
        r"we'?re (full|booked)|no (availability|space|room|tables?)|can'?t do|cannot do|doesn'?t work|won'?t work|"
        r"(i )?(just|already) (said|told you)|unfortunately|i'?m afraid)\b)", re.I),
    "it": re.compile(
        r"(^\W*no\b|\b(non (è|e') possibile|non (si )?può|non posso|non abbiamo|non c'?è (posto|disponibilità)|"
        r"(è|siamo) (pien[oi]|al completo)|tutto (pieno|occupato)|completo|purtroppo|non va bene|"
        r"(gliel'?|te l'?)?ho (appena|già) detto)\b)", re.I),
    "pt": re.compile(
        r"(^\W*não\b|\b(não (é|e) possível|não (dá|pode|consigo|temos|há)|está (cheio|lotado|tudo ocupado)|"
        r"estamos (cheios|lotados)|lotado|completo|infelizmente|(já|acabei de) (disse|dizer))\b)", re.I),
}


def is_rejection(text: str, lang: str) -> bool:
    pat = REJECTION.get(lang)
    return bool(pat and text and pat.search(text)) and not is_confirmation(text, lang)


def strip_narration(text: str, lang: str) -> str:
    narr, sys_ = NARRATION.get(lang), SYSTEM_TALK.get(lang)
    if not narr or not text:
        return text
    text = re.sub(r"\s{2,}", " ", STAGE_DIRECTION.sub("", text))  # "*espera em silêncio*" would be read aloud
    kept = [s for s in _SENTENCE.findall(text) if s.strip() and not narr.search(s.strip()) and not sys_.search(s)]
    out = "".join(kept).strip()
    return out


def is_farewell(text: str, lang: str) -> bool:
    pat = FAREWELL.get(lang)
    return bool(pat and text and pat.search(text))


# The business asks us to wait ("un secondo, controllo"): acknowledge once, then stay silent.
HOLD_REQUEST = {
    "en": re.compile(
        r"\b((just )?(a|one) (moment|second|sec|minute)|hold on|hang on|bear with me|give me a (second|moment|minute)|"
        r"let me (just )?(check|see|have a look|look)|i'?ll (just )?check|checking now)\b",
        re.I,
    ),
    "it": re.compile(
        r"\b(un (secondo|attimo|momento|minuto)|aspett[ia]|attenda|resti in linea|rimanga in linea|"
        r"lasci(?:a)?mi (vedere|controllare|guardare)|sto (vedendo|controllando|guardando|a vedere)|"
        r"controllo subito|vediamo un po')\b",
        re.I,
    ),
    "pt": re.compile(
        r"\b((só )?um (momento|segundo|minuto|instante)|aguarde|espere|deix[ae]-me (ver|verificar|confirmar)|"
        r"vou (ver|verificar)|estou a ver|estou a verificar|um momentinho)\b",
        re.I,
    ),
}
HOLD_ACK = {"en": "Of course, I'll wait.", "it": "Certo, aspetto.", "pt": "Claro, eu aguardo."}


def is_hold_request(text: str, lang: str) -> bool:
    """Short "wait a moment" lines without a question or an offer in them."""
    pat = HOLD_REQUEST.get(lang)
    if not (pat and text and pat.search(text)):
        return False
    return "?" not in text and len(text.split()) <= 12


# "I'm back" after a wait: they're answering now.
BACK = {
    "en": re.compile(r"\b(i'?m back|thanks for (waiting|holding)|sorry (for|about) the wait|so,|okay so|right,? so|ok so)\b", re.I),
    "it": re.compile(r"\b(eccomi|grazie per l'attesa|scusi (per )?l'attesa|allora)\b", re.I),
    "pt": re.compile(r"\b(já está|obrigad[oa] pela espera|desculpe a espera|então)\b", re.I),
}


def is_still_holding(text: str, lang: str) -> bool:
    """After they asked us to wait: is this line still them checking, not an answer?

    An answer has a question, a day or time, a yes/no, or is long. "Check first on my calendar",
    "let me see... hmm" are not answers.
    """
    if not text or "?" in text or len(text.split()) > 12:
        return False
    if is_confirmation(text, lang) or is_rejection(text, lang) or (BACK.get(lang) and BACK[lang].search(text)):
        return False
    from .timeparse import find_day, find_times  # local import: timeparse imports from dates, not speech
    from . import clock

    return not (find_times(text, lang) or find_day(text, lang, clock.today()))


# Automated menus / virtual assistants: the scripted opening waits until a person answers.
IVR = {
    "en": re.compile(r"\b(press|option|welcome to|please say|in a few words|virtual assistant|your call is important)\b", re.I),
    "it": re.compile(r"\b(prem[ae]|premere|digit[ai]|opzione|selezion|benvenut[oi]|in poche parole|assistente virtuale)\b", re.I),
    "pt": re.compile(r"\b(prima|carregue|marque|digite|op[cç][aã]o|selecione|bem-vindo|em poucas palavras|assistente virtual)\b", re.I),
}


def is_ivr(text: str, lang: str) -> bool:
    pat = IVR.get(lang)
    return bool(pat and text and pat.search(text))
