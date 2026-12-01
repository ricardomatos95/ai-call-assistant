"""List the ElevenLabs voices your API key can use, and add a Voice Library voice to "My Voices".

    python scripts/elevenlabs_voices.py                       # your usable voices (ids for .env)
    python scripts/elevenlabs_voices.py --library it          # browse Italian voices in the library
    python scripts/elevenlabs_voices.py --add <voice_id>      # add a library voice so the API can use it

Why: ElevenLabs answers "A voice with voice_id ... does not exist" when the key can't use a voice.
- Free plan: Voice Library voices are NOT available through the API at all. Use a premade voice
  (category "premade" in the list below); they speak Italian and Portuguese with eleven_flash_v2_5.
- Paid plan: a library voice works through the API once it's added to My Voices (--add).
Reads ELEVENLABS_API_KEY from .env. No extra packages needed.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
API = "https://api.elevenlabs.io"


def key() -> str:
    try:
        from dotenv import load_dotenv

        load_dotenv(ROOT / ".env")
    except ImportError:
        pass
    k = os.getenv("ELEVENLABS_API_KEY", "").strip().strip('"').strip("'")
    if not k:
        sys.exit("ELEVENLABS_API_KEY is not set in .env")
    return k


def call(path: str, method: str = "GET", body: dict | None = None) -> dict:
    req = urllib.request.Request(
        API + path,
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"xi-api-key": key(), "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:400]
        if e.code == 401:
            sys.exit(f"401: the API key was rejected, or lacks a permission. {detail}")
        sys.exit(f"HTTP {e.code} on {path}: {detail}")


def my_voices() -> list[dict]:
    return call("/v1/voices").get("voices", [])


def library(language: str | None = None, pages: int = 3) -> list[dict]:
    out = []
    for page in range(pages):
        q = {"page_size": 100, "page": page}
        if language:
            q["language"] = language
        res = call("/v1/shared-voices?" + urllib.parse.urlencode(q))
        out += res.get("voices", [])
        if not res.get("has_more"):
            break
    return out


def show_mine() -> None:
    voices = my_voices()
    print(f"Voices your key can use ({len(voices)}):\n")
    for v in voices:
        labels = v.get("labels") or {}
        extra = ", ".join(x for x in (labels.get("accent"), labels.get("language"), labels.get("gender")) if x)
        print(f"  {v['voice_id']}  {v.get('name', ''):<28} {v.get('category', ''):<12} {extra}")
    print("\nPut one in .env, e.g.  ELEVENLABS_VOICE_IT=<voice_id>")
    print("Free plan: only 'premade' voices (and your own, on paid plans) work through the API.")
    print("They speak Italian and Portuguese with eleven_flash_v2_5; native library voices need a paid plan.")


def show_library(language: str) -> None:
    voices = library(language)
    print(f"Voice Library, language={language} ({len(voices)} shown):\n")
    for v in voices[:60]:
        print(f"  {v['voice_id']}  {v.get('name', '')[:28]:<28} {v.get('accent', '') or '':<14} "
              f"{v.get('gender', '') or '':<7} {(v.get('use_case') or '')[:18]}")
    print("\nAdd one with:  python scripts/elevenlabs_voices.py --add <voice_id>")


def add(voice_id: str) -> None:
    if any(v["voice_id"] == voice_id for v in my_voices()):
        print(f"{voice_id} is already in your voices; it should work. Check ELEVENLABS_VOICE_IT matches it exactly.")
        return
    match = None
    for lang in (None, "it", "pt"):
        match = next((v for v in library(lang, pages=5) if v["voice_id"] == voice_id), None)
        if match:
            break
    if not match:
        sys.exit(
            f"{voice_id} isn't in your voices and wasn't found in the library pages searched.\n"
            "Open it on elevenlabs.io > Voices > Library and click 'Add to my voices', then run this script "
            "without arguments to see the id it gets."
        )
    name = match.get("name") or "Library voice"
    res = call(f"/v1/voices/add/{match['public_owner_id']}/{voice_id}", "POST", {"new_name": name})
    new_id = res.get("voice_id", voice_id)
    print(f"Added '{name}'. Use this in .env:\n  ELEVENLABS_VOICE_IT={new_id}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--library", metavar="LANG", help="browse library voices for a language code (it, pt)")
    ap.add_argument("--add", metavar="VOICE_ID", help="add a library voice to My Voices")
    a = ap.parse_args()
    if a.add:
        add(a.add)
    elif a.library:
        show_library(a.library)
    else:
        show_mine()


if __name__ == "__main__":
    main()
