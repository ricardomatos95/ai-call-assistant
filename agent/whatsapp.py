"""WhatsApp front door (Meta WhatsApp Cloud API).

You message the bot: "Book a table for 2 at Il Girasole in Trastevere on Friday around 8:30".
It works out the request, finds the business's number (Google Places, then the web), replies with the plan,
and calls only after you answer "yes". When the call ends it reports back: booked or not, when, reference.

    python -m agent.whatsapp              # webhook on http://127.0.0.1:8766/whatsapp
    ngrok http --url=<your-static-domain> 8766    # makes it reachable for Meta (see README)

Only this small server is exposed to the internet: it checks Meta's signature on every request and only
talks to the numbers in WHATSAPP_ALLOWED. The app (python -m ui) stays private on 127.0.0.1.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import signal
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import PlainTextResponse
from loguru import logger

from . import lookup, request as rq
from .config import ROOT, Config

STATE_FILE = ROOT / "data" / "whatsapp_state.json"
REQUESTS_DIR = ROOT / "requests"
YES = re.compile(r"^\s*(y|yes|yep|ok|okay|go|call|do it|s[iì]|va bene|vai|chiama|procedi|sim|pode|liga)\b[\s!.]*$", re.I)
NO = re.compile(r"^\s*(n|no|nope|cancel|stop|annulla|lascia stare|não|nao|cancela)\b[\s!.]*$", re.I)
HELP = ("Tell me what to book and where, e.g.:\n"
        "• _Table for 2 at Il Girasole in Trastevere, Friday around 20:30_\n"
        "• _Dentist cleaning at Studio Bianchi, next week, late afternoon_\n"
        "I'll find the number, show you the plan, and call only after you reply *yes*.\n"
        "During a call: *stop* hangs up. *status* shows what I'm doing.")


# ----------------------------------------------------------------------------- settings
@dataclass
class WAConfig:
    token: str = ""
    phone_number_id: str = ""
    verify_token: str = ""
    app_secret: str = ""
    allowed: set[str] = field(default_factory=set)  # sender numbers, digits only (e.g. 393331234567)
    graph_version: str = "v22.0"
    call_via: str = "iphone"  # iphone (real call) | softphone (rings your softphone instead: for testing)
    call_provider: str = ""
    call_model: str = ""

    @classmethod
    def load(cls) -> "WAConfig":
        Config.load()  # loads .env into the environment
        env = os.getenv
        return cls(
            token=env("WHATSAPP_TOKEN", "").strip(),
            phone_number_id=env("WHATSAPP_PHONE_NUMBER_ID", "").strip(),
            verify_token=env("WHATSAPP_VERIFY_TOKEN", "").strip(),
            app_secret=env("WHATSAPP_APP_SECRET", "").strip(),
            allowed={re.sub(r"\D", "", x) for x in env("WHATSAPP_ALLOWED", "").split(",") if x.strip()},
            graph_version=env("WHATSAPP_GRAPH_VERSION", "v22.0").strip() or "v22.0",
            call_via=(env("WHATSAPP_CALL_VIA", "iphone").strip().lower() or "iphone"),
            call_provider=env("WHATSAPP_CALL_PROVIDER", "").strip(),
            call_model=env("WHATSAPP_CALL_MODEL", "").strip(),
        )

    def problems(self) -> list[str]:
        out = []
        for k, v in (("WHATSAPP_TOKEN", self.token), ("WHATSAPP_PHONE_NUMBER_ID", self.phone_number_id),
                     ("WHATSAPP_VERIFY_TOKEN", self.verify_token), ("WHATSAPP_APP_SECRET", self.app_secret)):
            if not v:
                out.append(f"{k} is not set")
        if not self.allowed:
            out.append("WHATSAPP_ALLOWED is empty (your own WhatsApp number, e.g. +393331234567)")
        return out


# ----------------------------------------------------------------------------- sending
class Sender:
    def __init__(self, wa: WAConfig, client: httpx.AsyncClient | None = None):
        self.wa = wa
        self.client = client or httpx.AsyncClient(timeout=15)

    async def text(self, to: str, body: str) -> None:
        url = f"https://graph.facebook.com/{self.wa.graph_version}/{self.wa.phone_number_id}/messages"
        for i in range(0, max(len(body), 1), 4000):  # WhatsApp's limit is 4096 characters
            r = await self.client.post(url, headers={"Authorization": f"Bearer {self.wa.token}"}, json={
                "messaging_product": "whatsapp", "to": to, "type": "text",
                "text": {"preview_url": False, "body": body[i:i + 4000]},
            })
            if r.status_code >= 300:
                logger.error(f"WhatsApp send failed: HTTP {r.status_code} {r.text[:300]}")


def valid_signature(app_secret: str, body: bytes, header: str | None) -> bool:
    if not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header[7:])


# ----------------------------------------------------------------------------- conversations
class Conversations:
    """What each sender is in the middle of. Saved to disk so a restart doesn't lose a pending plan."""

    def __init__(self, path: Path = STATE_FILE):
        self.path = path
        self.state: dict[str, dict] = {}
        if path.exists():
            try:
                self.state = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                self.state = {}

    def get(self, who: str) -> dict:
        return self.state.setdefault(who, {"stage": "idle"})

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.state, ensure_ascii=False, indent=1), encoding="utf-8")


class Bot:
    def __init__(self, wa: WAConfig, sender: Sender, cfg: Config | None = None, llm=None, runner=None,
                 finder=None):
        self.wa, self.send = wa, sender
        self.cfg = cfg or Config.load()
        self.parse_cfg = self._parse_cfg(self.cfg)
        self.llm = llm or self.parse_cfg.client()
        self.convos = Conversations()
        self.runner = runner or CallRunner(self)
        self.finder = finder or (lambda q, region: lookup.find_business(
            q, self.parse_cfg, self.llm, language="it" if region == "IT" else "pt" if region == "PT" else "en",
            region=region, near=lookup.home_location()))
        self.lock = asyncio.Lock()

    @staticmethod
    def _parse_cfg(cfg: Config) -> Config:
        """Understanding requests: Claude if there's a key (more reliable), else the local model."""
        prov = os.getenv("REQUEST_LLM_PROVIDER", "").strip()
        model = os.getenv("REQUEST_LLM_MODEL", "").strip()
        if not prov and os.getenv("ANTHROPIC_API_KEY"):
            prov, model = "anthropic", model or "claude-sonnet-4-6"
        return cfg.with_llm(prov or None, model or None)

    async def handle(self, who: str, text: str) -> None:
        async with self.lock:
            try:
                await self._handle(who, text.strip())
            except Exception as e:  # never leave the user hanging
                logger.exception("handling message failed")
                await self.send.text(who, f"Something went wrong on my side: {e.__class__.__name__}: {str(e)[:200]}")
            finally:
                self.convos.save()

    async def _handle(self, who: str, text: str) -> None:
        st = self.convos.get(who)
        low = text.lower()
        if low in ("help", "?", "aiuto", "ajuda", "start", "hi", "hello", "ciao", "olá", "ola"):
            await self.send.text(who, HELP)
            return
        if low == "status":
            await self.send.text(who, {"idle": "Nothing in progress. Tell me what to book.",
                                       "clarify": "Waiting for your answer to my question.",
                                       "need_phone": "Waiting for the business's phone number.",
                                       "confirm": "Waiting for your *yes* to call.",
                                       "calling": "On the phone now. I'll report back."}.get(st["stage"], st["stage"]))
            return
        if st["stage"] == "calling":
            if NO.match(text) or low in ("hang up", "riaggancia"):
                await self.runner.stop()
                await self.send.text(who, "Hanging up.")
            else:
                await self.send.text(who, "I'm on the phone right now; I'll report back when it's done. (*stop* hangs up)")
            return
        if st["stage"] == "confirm":
            req = rq.CallRequest.from_json(st["request"])
            if YES.match(text):
                if not req.business.get("phone"):
                    st["stage"] = "need_phone"
                    await self.send.text(who, "I still need the phone number. Send it and I'll call.")
                    return
                await self._start_call(who, st, req)
                return
            if NO.match(text):
                self.convos.state[who] = {"stage": "idle"}
                await self.send.text(who, "Cancelled. Nothing was called.")
                return
            if re.fullmatch(r"[1-3]", text) and st.get("candidates"):
                i = int(text) - 1
                if i < len(st["candidates"]):
                    req.business = st["candidates"][i]
                    st["request"] = req.to_json()
                    await self.send.text(who, rq.plan_text(req))
                    return
            await self._revise(who, st, req, text)
            return
        if st["stage"] == "need_phone":
            req = rq.CallRequest.from_json(st["request"])
            phone = lookup.e164(text)
            if phone and len(re.sub(r"\D", "", text)) >= 8 and len(text) < 30:
                req.business = {**req.business, "phone": phone,
                                "name": req.business.get("name") or req.data.get("business_query", ""), "source": "you"}
                st.update(stage="confirm", request=req.to_json())
                await self.send.text(who, rq.plan_text(req))
            else:
                await self._revise(who, st, req, text)
            return
        if st["stage"] == "clarify":
            req = rq.CallRequest.from_json(st["request"])
            req = await asyncio.to_thread(rq.edit, req, text, self.parse_cfg, self.llm)
            await self._after_parse(who, st, req)
            return
        # new request
        await self.send.text(who, "On it: working out the request and looking up the number…")
        req = await asyncio.to_thread(rq.parse, text, self.parse_cfg, self.llm)
        await self._after_parse(who, st, req)

    async def _revise(self, who: str, st: dict, req: rq.CallRequest, change: str) -> None:
        old_query = req.data.get("business_query")
        req = await asyncio.to_thread(rq.edit, req, change, self.parse_cfg, self.llm)
        if req.data.get("business_query") != old_query or req.data.get("phone"):
            req.business = {}  # a different place: look it up again
            await self._after_parse(who, st, req)
            return
        st.update(stage="confirm", request=req.to_json())
        await self.send.text(who, rq.plan_text(req))

    async def _after_parse(self, who: str, st: dict, req: rq.CallRequest) -> None:
        if req.missing:
            st.update(stage="clarify", request=req.to_json())
            await self.send.text(who, " ".join(req.missing))
            return
        if req.data.get("phone"):
            phone = lookup.e164(req.data["phone"])
            req.business = {"name": req.data.get("business_query") or "", "phone": phone, "source": "you"}
            st.update(stage="confirm", request=req.to_json(), candidates=[])
            await self.send.text(who, rq.plan_text(req))
            return
        region = {"pt": "PT", "en": "GB"}.get(req.data.get("call_language", "it"), "IT")
        found, notes = await asyncio.to_thread(self.finder, req.data["business_query"], region)
        found = [b for b in found if b.phone][:3]
        if not found:
            st.update(stage="need_phone", request=req.to_json())
            why = f" ({'; '.join(notes)})" if notes else ""
            await self.send.text(who, f"I couldn't find a phone number for “{req.data['business_query']}”{why}. "
                                      "Send me the number, or a more precise name/area.")
            return
        req.business = found[0].to_dict()
        st.update(stage="confirm", request=req.to_json(), candidates=[b.to_dict() for b in found])
        msg = rq.plan_text(req)
        if len(found) > 1:
            alts = "\n".join(f"{i}. {b.name}, {b.address or b.phone}" for i, b in enumerate(found, 1))
            msg += f"\n\nOther matches (reply the number to switch):\n{alts}"
        await self.send.text(who, msg)

    async def _start_call(self, who: str, st: dict, req: rq.CallRequest) -> None:
        rid = datetime.now().strftime("%Y%m%d-%H%M%S")
        sc = rq.to_scenario(req, self.cfg, rid)
        path = rq.write_scenario(sc, REQUESTS_DIR / f"{rid}.toml")
        st.update(stage="calling", request=req.to_json(), call_id=rid)
        via = "your softphone (test mode)" if self.wa.call_via == "softphone" else "your iPhone"
        await self.send.text(who, f"Calling {req.business.get('name')} ({req.business.get('phone')}) through {via}. "
                                  "I'll report back. (*stop* hangs up)")
        asyncio.get_running_loop().create_task(self._run_and_report(who, path, rid, req))

    async def _run_and_report(self, who: str, path: Path, rid: str, req: rq.CallRequest) -> None:
        summary = await self.runner.run(path, rid, req.business.get("phone", ""))
        st = self.convos.get(who)
        st["stage"] = "idle"
        st.pop("request", None)
        st.pop("candidates", None)
        self.convos.save()
        await self.send.text(who, report_text(summary, req))


def last_error(console: Path) -> str:
    """The line that explains why a call never started (e.g. 'Google sign-in expired ...')."""
    try:
        lines = [l.strip() for l in console.read_text(encoding="utf-8", errors="replace").splitlines() if l.strip()]
    except OSError:
        return ""
    for l in reversed(lines):
        if "| INFO" in l or "| DEBUG" in l or l.startswith("$ "):
            continue
        return re.sub(r"^.*\| (ERROR|WARNING|CRITICAL)\s*\|[^-]*- ", "", l)[:400]
    return ""


def report_text(summary: dict | None, req: rq.CallRequest) -> str:
    name = req.business.get("name") or "the business"
    if not summary or "error" in summary:
        why = (summary or {}).get("error") or "no details in the log"
        return (f"⚠️ The call to {name} didn't start: {why}\n\nNothing was called. Fix it on the Mac and send "
                "the request again.")
    outcome = summary.get("outcome") or "unfinished"
    b = summary.get("booking") or {}
    icon = {"booked": "✅", "no_slot": "🚫", "no_answer": "📵", "escalated": "🙋", "callee_refused": "🚫"}.get(outcome, "ℹ️")
    lines = [f"{icon} *{name}*: {outcome.replace('_', ' ')}"]
    if b.get("start"):
        dt = datetime.fromisoformat(b["start"])
        lines.append(f"When: {dt:%a %d %b, %H:%M}")
        if b.get("confirmation_reference"):
            lines.append(f"Reference: {b['confirmation_reference']}")
        if b.get("dry_run"):
            lines.append("Calendar: NOT saved (dry run is on: GOOGLE_CALENDAR_WRITE=false)")
        elif b.get("link"):
            lines.append(f"Added to your Google Calendar: {b['link']}")
        elif b.get("calendar") != "google":
            lines.append("Saved to the practice calendar (CALENDAR=mock), not Google.")
    if summary.get("summary"):
        lines.append(f"\n{summary['summary']}")
    if summary.get("escalation"):
        lines.append(f"Needs you: {summary['escalation']}")
    lat = (summary.get("latency_s") or {}).get("median")
    dur = summary.get("duration_s")
    if dur:
        lines.append(f"\n_{int(dur // 60)} min {int(dur % 60)} s call" + (f", replies ~{lat:.1f} s_" if lat else "_"))
    return "\n".join(lines)


# ----------------------------------------------------------------------------- the call itself
class CallRunner:
    """Runs one call as `python -m agent.bot <scenario> --iphone <number>` and returns its summary."""

    def __init__(self, bot: Bot):
        self.bot = bot
        self.proc: asyncio.subprocess.Process | None = None

    async def run(self, scenario: Path, rid: str, number: str) -> dict | None:
        wa = self.bot.wa
        cmd = [sys.executable, "-m", "agent.bot", str(scenario)]
        cmd += ["--phone"] if wa.call_via == "softphone" else ["--iphone", number]
        if wa.call_provider:
            cmd += ["--provider", wa.call_provider]
        if wa.call_model:
            cmd += ["--model", wa.call_model]
        env = {**os.environ, "CALLAGENT_SESSION_ID": rid, "PYTHONUNBUFFERED": "1"}
        log_dir = ROOT / "logs" / rid
        log_dir.mkdir(parents=True, exist_ok=True)
        logger.info(f"call {rid}: {' '.join(cmd[1:])}")
        with open(log_dir / "console.log", "ab") as out:
            self.proc = await asyncio.create_subprocess_exec(*cmd, cwd=ROOT, env=env, stdout=out, stderr=out)
            try:
                await asyncio.wait_for(self.proc.wait(), timeout=20 * 60)
            except asyncio.TimeoutError:
                await self.stop()
        self.proc = None
        f = log_dir / "summary.json"
        if f.exists():
            return json.loads(f.read_text())
        return {"error": last_error(log_dir / "console.log")}

    async def stop(self) -> None:
        if self.proc and self.proc.returncode is None:
            self.proc.send_signal(signal.SIGINT)  # the agent hangs up and saves its summary
            try:
                await asyncio.wait_for(self.proc.wait(), 10)
            except asyncio.TimeoutError:
                self.proc.kill()


# ----------------------------------------------------------------------------- web app
def create_app(bot: Bot | None = None, wa: WAConfig | None = None) -> FastAPI:
    wa = wa or WAConfig.load()
    app = FastAPI(title="callagent WhatsApp webhook", docs_url=None, redoc_url=None, openapi_url=None)
    state: dict = {"bot": bot, "seen": {}}

    def get_bot() -> Bot:
        if state["bot"] is None:
            state["bot"] = Bot(wa, Sender(wa))
        return state["bot"]

    @app.get("/health")
    def health() -> dict:
        return {"ok": True, "problems": wa.problems()}

    @app.get("/whatsapp")
    def verify(request: Request):
        q = request.query_params
        if q.get("hub.mode") == "subscribe" and wa.verify_token and hmac.compare_digest(
                q.get("hub.verify_token", ""), wa.verify_token):
            return PlainTextResponse(q.get("hub.challenge", ""))
        raise HTTPException(403, "Verification failed")

    @app.post("/whatsapp")
    async def incoming(request: Request) -> dict:
        body = await request.body()
        if not wa.app_secret or not valid_signature(wa.app_secret, body, request.headers.get("X-Hub-Signature-256")):
            raise HTTPException(401, "Bad signature")
        payload = json.loads(body or b"{}")
        for entry in payload.get("entry", []):
            for change in entry.get("changes", []):
                for msg in (change.get("value") or {}).get("messages", []) or []:
                    mid, who = msg.get("id", ""), re.sub(r"\D", "", msg.get("from", ""))
                    if mid in state["seen"]:
                        continue  # Meta retries deliveries
                    state["seen"][mid] = time.time()
                    if who not in wa.allowed:
                        logger.warning(f"ignoring message from a number not in WHATSAPP_ALLOWED: …{who[-4:]}")
                        continue
                    text = (msg.get("text") or {}).get("body") if msg.get("type") == "text" else None
                    if not text:
                        await get_bot().send.text(who, "I can only read text messages for now.")
                        continue
                    asyncio.get_running_loop().create_task(get_bot().handle(who, text))
        if len(state["seen"]) > 500:  # forget old ids
            cutoff = time.time() - 3600
            state["seen"] = {k: v for k, v in state["seen"].items() if v > cutoff}
        return {"ok": True}  # answer fast: Meta retries if we're slow

    return app


def main() -> None:
    import uvicorn

    from . import clock

    clock.use_real()  # requests are about real dates, never the practice week
    wa = WAConfig.load()
    for p in wa.problems():
        print(f"  ! {p}")
    port = int(os.getenv("WHATSAPP_PORT", "8766"))
    print(f"WhatsApp webhook on http://127.0.0.1:{port}/whatsapp  (calls via: {wa.call_via})")
    uvicorn.run(create_app(wa=wa), host="127.0.0.1", port=port, log_level="info")


if __name__ == "__main__":
    main()
