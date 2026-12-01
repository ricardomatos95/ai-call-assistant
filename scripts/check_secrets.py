"""Look for API keys, tokens and personal data before you push.

    python scripts/check_secrets.py          # scans the files git would commit (or all files, outside git)

Exit code 1 if something looks like a secret. It's a safety net, not a guarantee: read your diff too.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PATTERNS = {
    "Anthropic key": r"sk-ant-[A-Za-z0-9_\-]{20,}",
    "OpenAI-style key": r"\bsk-(?:proj-)?[A-Za-z0-9]{20,}",
    "ElevenLabs key": r"\bsk_[a-f0-9]{40,}",
    "Google API key": r"AIza[0-9A-Za-z_\-]{35}",
    "Google OAuth client secret": r"GOCSPX-[A-Za-z0-9_\-]{20,}",
    "Google refresh token": r"\b1//[0-9A-Za-z_\-]{30,}",
    "Telegram bot token": r"\b\d{8,10}:AA[0-9A-Za-z_\-]{30,}",
    "Meta/WhatsApp token": r"\bEAA[A-Za-z0-9]{40,}",
    "Private key": r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----",
    "Assignment of a secret": r"(?i)\b(?:API_KEY|SECRET|TOKEN|PASSWORD)\s*=\s*['\"]?(?!\.\.\.|<|\$|your|PASTE|changeme)[A-Za-z0-9_\-:/+]{16,}",
}
SKIP_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".svg", ".wav", ".safetensors", ".ico", ".pdf"}


def files() -> list[Path]:
    try:
        out = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"], cwd=ROOT,
                             capture_output=True, text=True, check=True).stdout.split("\n")
        return [ROOT / f for f in out if f]
    except (subprocess.CalledProcessError, FileNotFoundError):
        skip = {".venv", ".git", "logs", "secrets", "voices", "__pycache__", "requests"}
        return [p for p in ROOT.rglob("*") if p.is_file() and not (set(p.relative_to(ROOT).parts) & skip)]


def main() -> None:
    hits = []
    for f in files():
        if f.suffix.lower() in SKIP_SUFFIXES or f.name == "check_secrets.py" or not f.exists():
            continue
        try:
            text = f.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for name, pat in PATTERNS.items():
            for m in re.finditer(pat, text):
                line = text.count("\n", 0, m.start()) + 1
                hits.append(f"{f.relative_to(ROOT)}:{line}: {name}: {m.group(0)[:12]}…")
        if f.name.startswith(".env") and f.name != ".env.example":
            hits.append(f"{f.relative_to(ROOT)}: a .env file would be committed")
    if hits:
        print("Possible secrets found:\n  " + "\n  ".join(hits))
        sys.exit(1)
    print("No secrets found.")


if __name__ == "__main__":
    main()
