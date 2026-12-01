"""A small asyncio client for the Asterisk Manager Interface (AMI): place calls, send keypresses, hang up.

AMI is a line-based TCP protocol: each message is "Key: Value" lines ending with a blank line.
"""

from __future__ import annotations

import asyncio
import itertools
from collections.abc import Awaitable, Callable

from loguru import logger

# OriginateResponse "Reason" codes
REASONS = {"0": "failed", "1": "hung up", "3": "no answer", "4": "answered", "5": "busy", "8": "congestion"}


class AMIError(RuntimeError):
    pass


class AMI:
    def __init__(self, host: str = "127.0.0.1", port: int = 5038, user: str = "callagent", secret: str = ""):
        self.host, self.port, self.user, self.secret = host, port, user, secret
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._ids = itertools.count(1)
        self._pending: dict[str, asyncio.Future] = {}
        self._listeners: list[Callable[[dict], Awaitable[None] | None]] = []
        self._task: asyncio.Task | None = None

    # ---------- connection ----------
    async def connect(self, timeout: float = 5.0) -> None:
        try:
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port), timeout
            )
            banner = await asyncio.wait_for(self._reader.readline(), timeout)
        except (OSError, asyncio.TimeoutError) as e:
            raise AMIError(
                f"Can't reach Asterisk at {self.host}:{self.port} ({e.__class__.__name__}). "
                "Is the phone system running? Start it with: python -m agent.phone start"
            ) from None
        if b"Asterisk Call Manager" not in banner:
            raise AMIError(f"Unexpected AMI banner: {banner!r}")
        self._task = asyncio.create_task(self._read_loop())
        r = await self.action("Login", Username=self.user, Secret=self.secret, Events="call,dtmf,system,reporting")
        if r.get("Response") != "Success":
            raise AMIError(f"Asterisk refused the AMI login: {r.get('Message', r)}")

    async def close(self) -> None:
        if self._writer:
            try:
                await self.action("Logoff", timeout=2)
            except Exception:
                pass
            self._writer.close()
            self._writer = None
        if self._task:
            self._task.cancel()
            self._task = None

    def on_event(self, fn: Callable[[dict], Awaitable[None] | None]) -> None:
        self._listeners.append(fn)

    # ---------- protocol ----------
    async def action(self, name: str, timeout: float = 10.0, **fields) -> dict:
        if not self._writer:
            raise AMIError("Not connected to AMI")
        aid = f"ca-{next(self._ids)}"
        lines = [f"Action: {name}", f"ActionID: {aid}"]
        for k, v in fields.items():
            for item in v if isinstance(v, (list, tuple)) else [v]:
                lines.append(f"{k}: {item}")
        fut = asyncio.get_running_loop().create_future()
        self._pending[aid] = fut
        self._writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
        await self._writer.drain()
        try:
            return await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(aid, None)

    async def _read_loop(self) -> None:
        assert self._reader
        msg: dict[str, str] = {}
        try:
            while True:
                raw = await self._reader.readline()
                if not raw:
                    break
                line = raw.decode(errors="replace").rstrip("\r\n")
                if line:
                    k, _, v = line.partition(":")
                    msg[k.strip()] = v.strip()
                    continue
                if msg:
                    await self._dispatch(msg)
                    msg = {}
        except (ConnectionError, asyncio.CancelledError):
            pass
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(AMIError("AMI connection closed"))

    async def _dispatch(self, msg: dict) -> None:
        if "Response" in msg and msg.get("ActionID") in self._pending:
            fut = self._pending[msg["ActionID"]]
            if not fut.done():
                fut.set_result(msg)
        if "Event" in msg:
            for fn in list(self._listeners):
                try:
                    r = fn(msg)
                    if asyncio.iscoroutine(r):
                        await r
                except Exception as e:  # a listener bug must not kill the connection
                    logger.warning(f"AMI listener error: {e}")

    # ---------- calls ----------
    async def originate(
        self,
        channel: str,
        context: str,
        exten: str = "s",
        variables: dict[str, str] | None = None,
        timeout_s: int = 45,
        caller_id: str = "",
    ) -> "Call":
        """Start a call (non-blocking). Await call.answered() to know how it went."""
        call = Call(self)
        aid_holder: dict = {}

        async def listener(ev: dict) -> None:
            if ev.get("Event") == "OriginateResponse" and ev.get("ActionID") == aid_holder.get("id"):
                call._resolve(ev)
            elif ev.get("Event") in ("Hangup",) and call.channel and ev.get("Channel") == call.channel:
                call.hung_up.set()

        self.on_event(listener)
        aid = f"ca-{next(self._ids)}"
        aid_holder["id"] = aid
        lines = {
            "Channel": channel, "Context": context, "Exten": exten, "Priority": "1", "Async": "true",
            "Timeout": str(timeout_s * 1000),
            "Variable": [f"{k}={v}" for k, v in (variables or {}).items()],
        }
        if caller_id:
            lines["CallerID"] = caller_id
        # Originate's first reply only says "queued"; the OriginateResponse event carries the result.
        out = [f"Action: Originate", f"ActionID: {aid}"]
        for k, v in lines.items():
            for item in v if isinstance(v, list) else [v]:
                out.append(f"{k}: {item}")
        assert self._writer
        self._writer.write(("\r\n".join(out) + "\r\n\r\n").encode())
        await self._writer.drain()
        return call

    async def play_dtmf(self, channel: str, digits: str, duration_ms: int = 200) -> None:
        for d in digits:
            r = await self.action("PlayDTMF", Channel=channel, Digit=d, Duration=str(duration_ms))
            if r.get("Response") != "Success":
                raise AMIError(f"PlayDTMF failed: {r.get('Message', r)}")
            await asyncio.sleep(duration_ms / 1000 + 0.12)

    async def hangup(self, channel: str) -> None:
        await self.action("Hangup", Channel=channel)

    async def endpoint_contacts(self, endpoint: str) -> list[dict]:
        """Registered devices for a PJSIP endpoint (empty = the softphone isn't connected)."""
        events: list[dict] = []
        done = asyncio.Event()

        async def listener(ev: dict) -> None:
            if ev.get("Event") == "ContactStatusDetail" and ev.get("AOR") == endpoint:
                events.append(ev)
            elif ev.get("Event") == "EndpointDetailComplete":
                done.set()

        self.on_event(listener)
        try:
            r = await self.action("PJSIPShowEndpoint", Endpoint=endpoint)
            if r.get("Response") != "Success":
                return []
            try:
                await asyncio.wait_for(done.wait(), 3)
            except asyncio.TimeoutError:
                pass
        finally:
            self._listeners.remove(listener)
        return [e for e in events if e.get("Status") not in ("Unavailable", "Removed")]


class Call:
    def __init__(self, ami: AMI):
        self.ami = ami
        self.channel: str | None = None
        self.reason: str | None = None
        self._done = asyncio.Event()
        self.ok = False
        self.hung_up = asyncio.Event()

    def _resolve(self, ev: dict) -> None:
        self.channel = ev.get("Channel") or self.channel
        self.ok = ev.get("Response") == "Success"
        self.reason = REASONS.get(ev.get("Reason", ""), ev.get("Reason", "unknown"))
        self._done.set()

    async def answered(self, timeout: float | None = None) -> bool:
        await asyncio.wait_for(self._done.wait(), timeout)
        return self.ok

    async def dtmf(self, digits: str) -> None:
        if not self.channel:
            raise AMIError("No call channel yet")
        await self.ami.play_dtmf(self.channel, digits)

    async def hangup(self) -> None:
        if self.channel:
            try:
                await self.ami.hangup(self.channel)
            except Exception:
                pass
