"""Per-language settings. Add a language by adding an entry here plus its prompt in prompts.py."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Lang:
    code: str  # "pt" | "it" (also the Whisper language code)
    pocket_base: str  # Pocket-TTS model name for this language
    voice_file: str  # default exported clone, relative to project root
    builtin_voice: str  # Pocket-TTS catalogue voice used if your clone is missing
    weekdays: tuple[str, ...]
    months: tuple[str, ...] = ()


LANGS: dict[str, Lang] = {
    "pt": Lang(
        code="pt",
        pocket_base="portuguese",
        voice_file="voices/my_voice_pt.safetensors",
        builtin_voice="rafael",
        weekdays=("segunda-feira", "terça-feira", "quarta-feira", "quinta-feira", "sexta-feira", "sábado", "domingo"),
        months=("janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto", "setembro",
                "outubro", "novembro", "dezembro"),
    ),
    "en": Lang(
        code="en",
        pocket_base="english",
        voice_file="voices/my_voice_en.safetensors",
        builtin_voice="alba",
        weekdays=("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"),
        months=("January", "February", "March", "April", "May", "June", "July", "August", "September",
                "October", "November", "December"),
    ),
    "it": Lang(
        code="it",
        pocket_base="italian",
        voice_file="voices/my_voice_it.safetensors",
        builtin_voice="giovanni",
        weekdays=("lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica"),
        months=("gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio", "agosto", "settembre",
                "ottobre", "novembre", "dicembre"),
    ),
}


def get(code: str) -> Lang:
    try:
        return LANGS[code]
    except KeyError:
        raise ValueError(f"unsupported language '{code}', choose one of {sorted(LANGS)}") from None


def resolve_voice(lang: Lang, override: str | None = None) -> tuple[str, str]:
    """Return (voice, pocket_model_name) for a language.

    Voice: --voice override > VOICE_PATH_<LANG> env > default clone file > built-in voice.
    Model: the sidecar JSON written by export_voice.py (the voice state only works with the model
    that produced it) > POCKET_MODEL_<LANG> env > the language's base model.
    """
    voice = override or os.getenv(f"VOICE_PATH_{lang.code.upper()}") or (
        os.getenv("VOICE_PATH") if lang.code == "pt" else None
    ) or lang.voice_file
    p = Path(voice)
    is_file_like = "/" in voice or voice.endswith((".wav", ".safetensors", ".mp3"))
    if is_file_like and not p.is_absolute():
        p = ROOT / p
    if is_file_like and not p.exists():
        voice, p = lang.builtin_voice, None
    elif is_file_like:
        voice = str(p)

    model = os.getenv(f"POCKET_MODEL_{lang.code.upper()}") or lang.pocket_base
    if p is not None and p.suffix == ".safetensors":
        sidecar = p.with_suffix(".json")
        if sidecar.exists():
            model = json.loads(sidecar.read_text()).get("language", model)
    return voice, model
