"""AI Call Assistant desktop UI: a local web app that drives the same CLI commands.

    python -m ui            # opens http://127.0.0.1:8765

It starts `python -m agent.bot`, `python -m agent.textchat` or `scripts/eval.py` as a child
process, streams its output and the session's transcript.jsonl to the browser (server-sent events),
and reads/writes .env for settings. Only listens on 127.0.0.1.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.request
from datetime import date as date_t, datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

ROOT = Path(__file__).resolve().parent.parent
STATIC = Path(__file__).resolve().parent / "static"
LOGS = ROOT / "logs"
SCEN = ROOT / "scenarios"
ENV = ROOT / ".env"
ENV_EXAMPLE = ROOT / ".env.example"
CAL = ROOT / "data" / "mock_calendar.json"
CAL_SEED = ROOT / "data" / "mock_calendar.seed.json"
ANSI = re.compile(r"\x1b\[[0-9;]*m")

sys.path.insert(0, str(ROOT))

app = FastAPI(title="AI Call Assistant")
app.mount("/static", StaticFiles(directory=STATIC), name="static")


# ----------------------------------------------------------------------------- process runner
class Runner:
    """One child process at a time (a call or an evaluation), fanned out to every open browser tab."""

    def __init__(self) -> None:
        self.proc: asyncio.subprocess.Process | None = None
        self.kind: str | None = None  # voice | text | script | eval
        self.session_id: str | None = None
        self.started: float | None = None
        self.meta: dict = {}
        self.logs: list[str] = []
        self.records: list[dict] = []
        self.last_exit: dict | None = None
        self.subscribers: set[asyncio.Queue] = set()
        self._tasks: list[asyncio.Task] = []

    @property
    def running(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    def status(self) -> dict:
        return {
            "type": "status",
            "running": self.running,
            "kind": self.kind,
            "session_id": self.session_id,
            "started": self.started,
            "meta": self.meta,
            "last_exit": self.last_exit,
        }

    async def broadcast(self, event: dict) -> None:
        for q in list(self.subscribers):
            q.put_nowait(event)

    async def start(self, cmd: list[str], kind: str, meta: dict, session_id: str | None, stdin: bool,
                    extra_env: dict | None = None) -> None:
        if self.running:
            raise HTTPException(409, "Something is already running. Stop it first.")
        env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8", **(extra_env or {})}
        if session_id:
            env["CALLAGENT_SESSION_ID"] = session_id
        self.kind, self.session_id, self.meta = kind, session_id, meta
        self.started, self.logs, self.records, self.last_exit = time.time(), [], [], None
        self.proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=ROOT,
            env=env,
            stdin=asyncio.subprocess.PIPE if stdin else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        await self.broadcast(self.status())
        await self._log("$ " + " ".join(Path(c).name if c == sys.executable else c for c in cmd))
        self._tasks = [asyncio.create_task(self._pump()), asyncio.create_task(self._wait())]
        if session_id:
            self._tasks.append(asyncio.create_task(self._tail(LOGS / session_id / "transcript.jsonl")))

    async def _log(self, line: str) -> None:
        if self.session_id:  # keep the raw output with the session, for debugging later
            try:
                d = LOGS / self.session_id
                d.mkdir(parents=True, exist_ok=True)
                with (d / "console.log").open("a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError:
                pass
        self.logs.append(line)
        self.logs = self.logs[-2000:]
        await self.broadcast({"type": "log", "line": line})

    async def _pump(self) -> None:
        assert self.proc and self.proc.stdout
        buf = b""
        while True:
            chunk = await self.proc.stdout.read(1024)
            if not chunk:
                break
            buf += chunk
            # textchat's input() prompt has no newline: flush partial "CALLEE:" prompts too
            *lines, buf = re.split(rb"\r?\n|\r", buf)
            for raw in lines:
                await self._log(ANSI.sub("", raw.decode(errors="replace")))
        if buf.strip():
            await self._log(ANSI.sub("", buf.decode(errors="replace")))

    async def _tail(self, path: Path) -> None:
        pos = 0
        while True:
            if path.exists():
                with path.open("r", encoding="utf-8") as f:
                    f.seek(pos)
                    for line in f:
                        if not line.endswith("\n"):
                            break
                        pos += len(line.encode("utf-8"))
                        try:
                            rec = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        self.records.append(rec)
                        await self.broadcast({"type": "record", "record": rec})
            if not self.running and (time.time() - (self.last_exit or {}).get("at", time.time())) > 1.5:
                return
            await asyncio.sleep(0.25)

    async def _wait(self) -> None:
        assert self.proc
        code = await self.proc.wait()
        await asyncio.sleep(0.6)  # let the tail pick up the last lines
        summary = None
        if self.session_id and (LOGS / self.session_id / "summary.json").exists():
            summary = json.loads((LOGS / self.session_id / "summary.json").read_text())
        self.last_exit = {"code": code, "at": time.time(), "summary": summary, "kind": self.kind}
        _gstatus.update(at=0.0)  # a booking may have landed in Google Calendar
        await self.broadcast(self.status())
        await self.broadcast({"type": "done", "kind": self.kind, "code": code, "summary": summary})

    async def say(self, text: str) -> None:
        if not (self.running and self.proc and self.proc.stdin):
            raise HTTPException(409, "No text conversation is running.")
        self.proc.stdin.write((text.replace("\n", " ") + "\n").encode())
        await self.proc.stdin.drain()

    async def stop(self) -> None:
        if not self.running or not self.proc:
            return
        self.proc.send_signal(signal.SIGINT)  # the agent saves its summary on Ctrl+C
        try:
            await asyncio.wait_for(self.proc.wait(), timeout=8)
        except asyncio.TimeoutError:
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=4)
            except asyncio.TimeoutError:
                self.proc.kill()


runner = Runner()


# ----------------------------------------------------------------------------- .env settings
FIELDS: list[dict[str, Any]] = [
    # group, key, label, type, extra
    {"group": "You", "key": "OWNER_NAME", "label": "Your name", "type": "text"},
    {"group": "You", "key": "OWNER_PHONE", "label": "Your phone", "type": "text"},
    {"group": "You", "key": "TIMEZONE", "label": "Your time zone", "type": "text",
     "help": "Where you live (e.g. Europe/Rome). Used for your real calendar; practice scenarios keep their own."},
    {"group": "Calendar", "key": "CALENDAR", "label": "Default calendar", "type": "select", "options": ["mock", "google"],
     "help": "mock = practice calendar. google = your real Google Calendar. Practice scenarios always use mock."},
    {"group": "Calendar", "key": "GOOGLE_CALENDAR_IDS", "label": "Calendars that make you busy", "type": "gcal", "multi": True,
     "help": "Comma-separated calendar ids. 'primary' = your main calendar."},
    {"group": "Calendar", "key": "GOOGLE_BOOK_CALENDAR", "label": "Calendar for bookings", "type": "gcal"},
    {"group": "Calendar", "key": "GOOGLE_CALENDAR_WRITE", "label": "Save bookings to Google", "type": "toggle",
     "help": "Off = dry run: reads your real availability but doesn't create events. Turn on when you trust it."},
    {"group": "Brain", "key": "LLM_PROVIDER", "label": "Default brain", "type": "select",
     "options": ["ollama", "anthropic", "openai", "openrouter", "custom"]},
    {"group": "Brain", "key": "OLLAMA_MODEL", "label": "Local model (Ollama)", "type": "model"},
    {"group": "Brain", "key": "LLM_MODEL", "label": "Cloud model", "type": "text",
     "help": "e.g. claude-sonnet-4-6 or claude-haiku-4-5-20251001. Empty = provider default."},
    {"group": "Brain", "key": "ANTHROPIC_API_KEY", "label": "Anthropic API key", "type": "secret"},
    {"group": "Brain", "key": "OPENAI_API_KEY", "label": "OpenAI API key", "type": "secret"},
    {"group": "Brain", "key": "OPENROUTER_API_KEY", "label": "OpenRouter API key", "type": "secret"},
    {"group": "Brain", "key": "LLM_BASE_URL", "label": "Custom base URL", "type": "text"},
    {"group": "Brain", "key": "DISABLE_THINKING", "label": "Turn off model thinking (local)", "type": "toggle"},
    {"group": "Voice", "key": "TTS_PROVIDER", "label": "Default voice", "type": "select", "options": ["pocket", "elevenlabs"]},
    {"group": "Voice", "key": "TTS_MODE", "label": "Pocket-TTS playback", "type": "select", "options": ["sentence", "stream"],
     "help": "sentence = smooth; stream = ~0.2 s faster, can stutter."},
    {"group": "Voice", "key": "ELEVENLABS_API_KEY", "label": "ElevenLabs API key", "type": "secret"},
    {"group": "Voice", "key": "ELEVENLABS_VOICE_IT", "label": "ElevenLabs voice (Italian)", "type": "voice"},
    {"group": "Voice", "key": "ELEVENLABS_VOICE_PT", "label": "ElevenLabs voice (Portuguese)", "type": "voice"},
    {"group": "Voice", "key": "ELEVENLABS_VOICE_EN", "label": "ElevenLabs voice (English)", "type": "voice"},
    {"group": "Voice", "key": "ELEVENLABS_MODEL", "label": "ElevenLabs model", "type": "select",
     "options": ["eleven_flash_v2_5", "eleven_multilingual_v2"]},
    {"group": "Listening", "key": "WHISPER_MODEL", "label": "Whisper model", "type": "text"},
    {"group": "Listening", "key": "VAD_STOP_SECS", "label": "Silence before end-of-turn check (s)", "type": "number", "step": 0.05},
    {"group": "Listening", "key": "VAD_START_SECS", "label": "Speech needed to interrupt (s)", "type": "number", "step": 0.05},
    {"group": "Listening", "key": "INPUT_DEVICE_INDEX", "label": "Microphone", "type": "device", "dir": "in"},
    {"group": "Listening", "key": "OUTPUT_DEVICE_INDEX", "label": "Speakers / headphones", "type": "device", "dir": "out"},
    {"group": "Telegram", "key": "TELEGRAM_BOT_TOKEN", "label": "Bot token (from @BotFather)", "type": "secret"},
    {"group": "Telegram", "key": "TELEGRAM_ALLOWED", "label": "Your Telegram user id", "type": "text",
     "help": "Message the bot once: it replies with your id. Only these ids can use it."},
    {"group": "Telegram", "key": "TELEGRAM_CALL_VIA", "label": "Calls go through", "type": "select",
     "options": ["iphone", "softphone"], "help": "iphone = real calls; softphone = rings your softphone (testing)."},
    {"group": "Practice", "key": "PRACTICE_NOW", "label": "Practice clock", "type": "text",
     "help": "Pins 'now' so practice scenarios don't expire. 'off' = real clock. Empty = 2026-11-05T10:00."},
]
SECRET_KEYS = {f["key"] for f in FIELDS if f["type"] == "secret"}
DEFAULTS = {"LLM_PROVIDER": "ollama", "TTS_PROVIDER": "pocket", "TTS_MODE": "sentence",
            "ELEVENLABS_MODEL": "eleven_flash_v2_5", "DISABLE_THINKING": "true", "VAD_STOP_SECS": "0.2",
            "VAD_START_SECS": "0.3", "PRACTICE_NOW": "2026-11-05T10:00", "TIMEZONE": "Europe/Lisbon",
            "CALENDAR": "mock", "GOOGLE_CALENDAR_IDS": "primary", "GOOGLE_BOOK_CALENDAR": "primary",
            "GOOGLE_CALENDAR_WRITE": "false", "TELEGRAM_CALL_VIA": "iphone",
            "OLLAMA_MODEL": "qwen3:30b-a3b-instruct-2507-q4_K_M",
            "WHISPER_MODEL": "mlx-community/whisper-large-v3-turbo"}
LINE = re.compile(r"^\s*([A-Z0-9_]+)\s*=\s*(.*?)\s*$")


def read_env() -> dict[str, str]:
    out: dict[str, str] = {}
    if ENV.exists():
        for line in ENV.read_text(encoding="utf-8").splitlines():
            m = LINE.match(line)
            if m and not line.lstrip().startswith("#"):
                v = m.group(2)
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                    v = v[1:-1]
                out[m.group(1)] = v
    return out


def write_env(updates: dict[str, str]) -> None:
    if not ENV.exists():
        ENV.write_text(ENV_EXAMPLE.read_text(encoding="utf-8") if ENV_EXAMPLE.exists() else "", encoding="utf-8")
    lines = ENV.read_text(encoding="utf-8").splitlines()
    done = set()
    for i, line in enumerate(lines):
        m = LINE.match(line)
        if m and not line.lstrip().startswith("#") and m.group(1) in updates:
            k = m.group(1)
            lines[i] = f"{k}={_quote(updates[k])}"
            done.add(k)
    rest = [k for k in updates if k not in done]
    if rest:
        lines += ["", "# --- set from the app ---"] + [f"{k}={_quote(updates[k])}" for k in rest]
    ENV.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _quote(v: str) -> str:
    v = str(v)
    return f'"{v}"' if (" " in v or "#" in v) and not v.startswith('"') else v


def mask(v: str) -> str:
    return ("•" * 8 + v[-4:]) if v else ""


@app.get("/api/settings")
def get_settings() -> dict:
    env = read_env()
    values = {}
    for f in FIELDS:
        v = env.get(f["key"], "")
        values[f["key"]] = mask(v) if f["key"] in SECRET_KEYS else v
    return {"fields": FIELDS, "values": values, "defaults": DEFAULTS}


@app.put("/api/settings")
def put_settings(body: dict) -> dict:
    allowed = {f["key"] for f in FIELDS}
    current = read_env()
    updates = {}
    for k, v in (body or {}).items():
        if k not in allowed:
            continue
        v = "" if v is None else str(v).strip()
        if k in SECRET_KEYS and v.startswith("•"):
            continue  # unchanged masked value
        if v == current.get(k, ""):
            continue  # unchanged
        if not v and k not in current:
            continue  # never add empty KEY= lines: an empty value is not the same as "use the default"
        updates[k] = v
    if updates:
        write_env(updates)
    return {"ok": True, "saved": sorted(updates)}


# ----------------------------------------------------------------------------- options
SCRIPT_FOR = {"isp": "ivr_script.txt"}


def scenarios() -> list[dict]:
    from agent.scenario import Scenario

    out = []
    for p in sorted(SCEN.glob("*.toml")):
        try:
            sc = Scenario.from_file(p, resolve=False)  # keep "+1" / "+14" as written
        except Exception as e:  # show broken files instead of hiding them
            out.append({"file": p.name, "stem": p.stem, "error": str(e)})
            continue
        script = SCRIPT_FOR.get(p.stem, f"{p.stem}_script.txt")
        out.append({
            "file": p.name, "stem": p.stem, "id": sc.id, "language": sc.language, "task_type": sc.task_type,
            "business": sc.business_name, "goal": sc.goal, "opening": sc.opening, "timezone": sc.timezone,
            "window": [str(sc.window_start or ""), str(sc.window_end or "")],
            "hours": [sc.earliest_hour, sc.latest_hour], "party_size": sc.party_size,
            "preferences": sc.preferences, "script": script if (SCEN / script).exists() else None,
            "tts": sc.tts, "calendar": sc.calendar, "relative": sc.is_relative,
        })
    return out


def _scenario_preview(path: Path, calendar: str | None, overrides: dict | None) -> dict:
    """What the agent will be told about dates and times for this call, and its first sentence."""
    from dataclasses import fields

    from agent import calendars, clock
    from agent.config import Config
    from agent.prompts import opening_line, request_section
    from agent.scenario import Scenario

    cfg = Config.load()
    try:
        sc = Scenario.from_file(path, resolve=False).with_overrides(overrides)
    except (ValueError, TypeError) as e:
        raise HTTPException(400, f"Request: {e}")
    backend = calendars.choose(cfg, sc, calendar if calendar in calendars.BACKENDS else None)
    clock.use_real() if backend == "google" else clock.reset()
    try:
        r = sc.resolved()
        defaults = Scenario.from_file(path, resolve=False)
        return {
            "calendar": backend,
            "clock": f"{clock.now(r.timezone or cfg.timezone):%a %d %b %Y %H:%M}" + ("" if clock.is_real() else " (practice clock)"),
            "fields": {k: getattr(sc, k) if not isinstance(getattr(sc, k), date_t) else getattr(sc, k).isoformat()
                       for k in Scenario.EDITABLE},
            "defaults": {k: getattr(defaults, k) if not isinstance(getattr(defaults, k), date_t)
                         else getattr(defaults, k).isoformat() for k in Scenario.EDITABLE},
            "resolved": [str(r.window_start or ""), str(r.window_end or "")],
            "limit_start": r.limit_start,
            "prompt": request_section(cfg, r),
            "opening": opening_line(cfg, r),
        }
    finally:
        clock.reset()


@app.post("/api/scenario/preview")
def scenario_preview(body: dict) -> dict:
    scen = SCEN / str(body.get("scenario", ""))
    if not scen.exists() or scen.suffix != ".toml":
        raise HTTPException(400, "Pick a scenario.")
    return _scenario_preview(scen, body.get("calendar"), body.get("overrides"))


def ollama_models() -> list[str]:
    env = read_env()
    base = (env.get("OLLAMA_BASE_URL") or "http://localhost:11434/v1").rstrip("/").removesuffix("/v1")
    try:
        with urllib.request.urlopen(base + "/api/tags", timeout=2) as r:
            return sorted(m["name"] for m in json.loads(r.read()).get("models", []))
    except Exception:
        return []


@app.get("/api/options")
def options() -> dict:
    return {
        "scenarios": scenarios(),
        "ollama_models": ollama_models(),
        "providers": {
            "ollama": {"label": "Local", "models": ollama_models()},
            "anthropic": {"label": "Claude", "models": ["claude-sonnet-4-6", "claude-haiku-4-5-20251001"]},
            "openai": {"label": "OpenAI", "models": []},
            "openrouter": {"label": "OpenRouter", "models": []},
        },
        "env": {k: (bool(v) if k in SECRET_KEYS else v) for k, v in read_env().items()
                if k in {"LLM_PROVIDER", "LLM_MODEL", "OLLAMA_MODEL", "TTS_PROVIDER", *SECRET_KEYS, "CALENDAR",
                         "GOOGLE_CALENDAR_WRITE",
                         "ELEVENLABS_VOICE_IT", "ELEVENLABS_VOICE_PT", "ELEVENLABS_VOICE_EN"}},
    }


@app.get("/api/devices")
def devices() -> dict:
    code = ("import pyaudio,json;p=pyaudio.PyAudio();print(json.dumps([dict(i=i,name=d['name'],"
            "inp=d['maxInputChannels']>0,out=d['maxOutputChannels']>0) for i in range(p.get_device_count())"
            " for d in [p.get_device_info_by_index(i)]]))")
    try:
        res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=10)
        return {"devices": json.loads(res.stdout.strip().splitlines()[-1])}
    except Exception as e:
        return {"devices": [], "error": str(e)[:200]}


@app.get("/api/elevenlabs/voices")
def eleven_voices() -> dict:
    key = read_env().get("ELEVENLABS_API_KEY", "")
    if not key:
        return {"voices": [], "error": "Add your ElevenLabs API key first."}
    req = urllib.request.Request("https://api.elevenlabs.io/v1/voices", headers={"xi-api-key": key})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read())
        return {"voices": [
            {"id": v["voice_id"], "name": v.get("name", ""), "category": v.get("category", ""),
             "accent": (v.get("labels") or {}).get("accent", "")}
            for v in data.get("voices", [])
        ]}
    except Exception as e:
        return {"voices": [], "error": f"Couldn't reach ElevenLabs: {e}"[:200]}


# ----------------------------------------------------------------------------- calendar
@app.get("/api/calendar")
async def calendar(source: str = "mock") -> dict:
    if source == "google":
        st = await google_status()
        return {"events": st.get("upcoming", []), "source": "google", "connected": st.get("connected", False),
                "error": st.get("error"), "write": st.get("write", False)}
    src = CAL if CAL.exists() else CAL_SEED
    events = json.loads(src.read_text()) if src.exists() else []
    return {"events": sorted(events, key=lambda e: e.get("start", "")), "is_seed": src == CAL_SEED, "source": "mock"}


# Google runs in a child process (fresh .env each time; the server doesn't need the Google libraries).
async def _gcal(*args: str, timeout: float = 30) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "agent.gcal", *args, cwd=str(ROOT),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return -1, "Timed out."
    return proc.returncode or 0, out.decode(errors="replace")


_gstatus: dict = {"at": 0.0, "data": None}


@app.get("/api/google/status")
async def google_status(fresh: bool = False) -> dict:
    if not fresh and _gstatus["data"] and time.time() - _gstatus["at"] < 30:
        return _gstatus["data"]
    code, out = await _gcal("status", "--json")
    try:
        data = json.loads(out.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        data = {"connected": False, "error": ANSI.sub("", out.strip())[-400:] or f"exit {code}"}
    _gstatus.update(at=time.time(), data=data)
    return data


@app.post("/api/google/connect")
async def google_connect() -> dict:
    # Opens Google's sign-in page in your browser and waits (up to 5 min) for you to finish.
    code, out = await _gcal("connect", timeout=300)
    _gstatus.update(at=0.0, data=None)
    if code != 0:
        raise HTTPException(400, ANSI.sub("", out.strip())[-400:] or "Couldn't connect.")
    return {"ok": True, "output": out}


# ----------------------------------------------------------------------------- phone (phase 3)
async def _phone(*args: str, timeout: float = 30) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "agent.phone", *args, cwd=str(ROOT),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return -1, "Timed out."
    return proc.returncode or 0, ANSI.sub("", out.decode(errors="replace"))


@app.get("/api/phone/status")
async def phone_status() -> dict:
    code, out = await _phone("status", "--json", timeout=15)
    try:
        return json.loads(out.strip().splitlines()[-1])
    except (json.JSONDecodeError, IndexError):
        return {"asterisk": False, "softphone": False, "error": out.strip()[-300:] or f"exit {code}"}


@app.post("/api/phone/{action}")
async def phone_action(action: str) -> dict:
    if action not in ("start", "stop", "test", "softphone"):
        raise HTTPException(404, "Unknown action")
    if action == "test" and runner.running:
        raise HTTPException(409, "Stop the call first.")
    args = ["test", "--softphone"] if action == "test" else [action]
    code, out = await _phone(*args, timeout=600 if action == "start" else 60)
    if code != 0:
        raise HTTPException(400, out.strip()[-600:] or f"{action} failed")
    return {"ok": True, "output": out.strip()[-2500:]}


@app.post("/api/google/disconnect")
async def google_disconnect() -> dict:
    await _gcal("disconnect")
    _gstatus.update(at=0.0, data=None)
    return {"ok": True}


@app.post("/api/calendar/reset")
def calendar_reset() -> dict:
    if runner.running and runner.kind != "eval":
        raise HTTPException(409, "Stop the call first.")
    CAL.unlink(missing_ok=True)
    return {"ok": True}


# ----------------------------------------------------------------------------- calls
@app.post("/api/run")
async def run(body: dict) -> dict:
    mode = body.get("mode", "voice")
    scen = SCEN / str(body.get("scenario", ""))
    if not scen.exists() or scen.suffix != ".toml":
        raise HTTPException(400, "Pick a scenario.")
    py = sys.executable
    sid = f"{datetime.now():%Y%m%d-%H%M%S}"
    if mode in ("voice", "phone", "iphone"):
        cmd = [py, "-m", "agent.bot", str(scen.relative_to(ROOT))]
        if mode == "phone":
            cmd.append("--phone")
        if mode == "iphone":
            number = re.sub(r"[^\d+]", "", str(body.get("number") or ""))
            if not re.fullmatch(r"\+\d{8,15}", number):
                raise HTTPException(400, "Enter the number to call with the country code, e.g. +39 06 1234567.")
            cmd += ["--iphone", number]
    elif mode in ("text", "script"):
        cmd = [py, "-m", "agent.textchat", str(scen.relative_to(ROOT))]
        if mode == "script":
            script = SCEN / str(body.get("script") or "")
            if not script.exists():
                raise HTTPException(400, "This scenario has no practice script.")
            cmd += ["--script", str(script.relative_to(ROOT))]
    else:
        raise HTTPException(400, f"Unknown mode {mode}")
    if body.get("reset"):
        cmd.append("--reset")
    if body.get("provider"):
        cmd += ["--provider", body["provider"]]
    if body.get("model"):
        cmd += ["--model", body["model"]]
    if mode in ("voice", "phone", "iphone") and body.get("tts"):
        cmd += ["--tts", body["tts"]]
    if body.get("calendar") in ("mock", "google"):
        cmd += ["--calendar", body["calendar"]]
    meta = {k: body.get(k) for k in ("scenario", "mode", "provider", "model", "tts", "reset", "calendar", "number")}
    overrides = {k: v for k, v in (body.get("overrides") or {}).items() if v is not None}
    extra_env = {}
    if overrides:
        _scenario_preview(scen, body.get("calendar"), overrides)  # validate before starting (400 on bad values)
        extra_env["CALLAGENT_OVERRIDES"] = json.dumps(overrides)
        meta["overrides"] = overrides
    await runner.start(cmd, "voice" if mode in ("phone", "iphone") else mode, meta, sid, stdin=(mode == "text"),
                       extra_env=extra_env)
    return {"ok": True, "session_id": sid}


@app.post("/api/stop")
async def stop() -> dict:
    await runner.stop()
    return {"ok": True}


@app.post("/api/say")
async def say(body: dict) -> dict:
    text = str(body.get("text", "")).strip()
    if not text:
        raise HTTPException(400, "Empty line.")
    await runner.say(text)
    return {"ok": True}


@app.post("/api/eval")
async def run_eval(body: dict) -> dict:
    models = [m.strip() for m in str(body.get("models", "")).split(",") if m.strip()]
    if not models:
        raise HTTPException(400, "Add at least one model.")
    cmd = [sys.executable, "scripts/eval.py", "--models", ",".join(models), "--runs", str(int(body.get("runs") or 1))]
    if body.get("provider"):
        cmd += ["--provider", body["provider"]]
    if body.get("only"):
        cmd += ["--only", body["only"]]
    await runner.start(cmd, "eval", {"models": models, "provider": body.get("provider")}, None, stdin=False)
    return {"ok": True}


@app.get("/api/evals")
def evals() -> dict:
    out = []
    for d in sorted(LOGS.glob("eval-*"), reverse=True):
        f = d / "results.json"
        if f.exists():
            try:
                out.append({"id": d.name, "results": json.loads(f.read_text())})
            except json.JSONDecodeError:
                pass
    return {"evals": out[:20]}


# ----------------------------------------------------------------------------- sessions
@app.get("/api/sessions")
def sessions() -> dict:
    out = []
    if LOGS.exists():
        for d in sorted((p for p in LOGS.iterdir() if p.is_dir() and not p.name.startswith("eval-")), reverse=True):
            s = d / "summary.json"
            item = {"id": d.name, "outcome": "unfinished"}
            if s.exists():
                try:
                    j = json.loads(s.read_text())
                    sc = j.get("scenario") or {}
                    item.update({
                        "outcome": j.get("outcome"), "summary": j.get("summary"),
                        "business": sc.get("business_name"), "language": sc.get("language"),
                        "scenario": sc.get("id"), "duration_s": j.get("duration_s"),
                        "latency": (j.get("latency_s") or {}).get("median"),
                        "booking": (j.get("booking") or {}).get("start"),
                    })
                except json.JSONDecodeError:
                    pass
            elif (d / "transcript.jsonl").exists():
                first = (d / "transcript.jsonl").read_text(encoding="utf-8").splitlines()[:1]
                if first:
                    try:
                        item["scenario"] = json.loads(first[0]).get("scenario")
                    except json.JSONDecodeError:
                        pass
            out.append(item)
    return {"sessions": out}


@app.get("/api/sessions/{sid}")
def session(sid: str) -> dict:
    d = (LOGS / sid).resolve()
    if LOGS.resolve() not in d.parents or not d.is_dir():
        raise HTTPException(404, "No such session")
    recs = []
    t = d / "transcript.jsonl"
    if t.exists():
        for line in t.read_text(encoding="utf-8").splitlines():
            try:
                recs.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    s = d / "summary.json"
    return {"id": sid, "records": recs, "summary": json.loads(s.read_text()) if s.exists() else None}


@app.post("/api/sessions/{sid}/reveal")
def reveal(sid: str) -> dict:
    d = (LOGS / sid).resolve()
    if LOGS.resolve() not in d.parents or not d.is_dir():
        raise HTTPException(404, "No such session")
    if sys.platform == "darwin":
        subprocess.Popen(["open", str(d)])
    return {"ok": True, "path": str(d)}


# ----------------------------------------------------------------------------- live stream
@app.get("/api/events")
async def events() -> StreamingResponse:
    q: asyncio.Queue = asyncio.Queue()
    runner.subscribers.add(q)

    async def gen():
        try:
            yield _sse(runner.status())
            for line in runner.logs[-400:]:
                yield _sse({"type": "log", "line": line, "backlog": True})
            for rec in runner.records:
                yield _sse({"type": "record", "record": rec, "backlog": True})
            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=15)
                    yield _sse(ev)
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        finally:
            runner.subscribers.discard(q)

    return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


def _sse(obj: dict) -> str:
    return f"data: {json.dumps(obj, ensure_ascii=False, default=str)}\n\n"


@app.get("/api/state")
def state() -> JSONResponse:
    return JSONResponse(runner.status())


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC / "index.html")


@app.on_event("shutdown")
async def _shutdown() -> None:
    await runner.stop()
