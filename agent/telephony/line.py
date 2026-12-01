"""One outgoing call for agent.bot: dial through Asterisk, stream the audio, press keys, hang up."""

from __future__ import annotations

import asyncio
import uuid

from loguru import logger
from pipecat.frames.frames import EndFrame

from ..config import Config
from ..session import CallSession
from .ami import AMI, AMIError, Call
from .audiosocket import AudioSocketParams, AudioSocketTransport

RING_SECS = 45


class PhoneLine:
    def __init__(self, cfg: Config, session: CallSession, endpoint: str | None = None):
        self.cfg = cfg
        self.session = session
        self.endpoint = endpoint or cfg.phone_endpoint
        self.call_id = str(uuid.uuid4())
        self.transport = AudioSocketTransport(
            AudioSocketParams(port=cfg.audiosocket_port, expected_uuid=self.call_id)
        )
        self.ami: AMI | None = None
        self.call: Call | None = None
        self._task = None
        self._closing = False

    async def check(self) -> None:
        """Before anything loads: is Asterisk up, and is the softphone connected?"""
        self.ami = AMI(self.cfg.ami_host, self.cfg.ami_port, self.cfg.ami_user, self.cfg.ami_secret)
        try:
            await self.ami.connect()
        except AMIError as e:
            raise SystemExit(str(e))
        if self.endpoint.startswith("PJSIP/") and "@" not in self.endpoint:
            name = self.endpoint.split("/", 1)[1]
            if not await self.ami.endpoint_contacts(name):
                await self.ami.close()
                raise SystemExit(
                    f"Your softphone ('{name}') isn't connected to Asterisk. Open the app and check it says "
                    "Registered. Settings: python -m agent.phone softphone"
                )

    def attach(self, task, toolbox) -> None:
        """Hook the call's events to the pipeline task, and start dialing once we're listening."""
        self._task = task
        t = self.transport

        @t.event_handler("on_call_connected")
        async def _connected(_t, call_uuid):
            self.session.log("system", event="answered", call=call_uuid)
            print("\n  \033[90m[answered: listening]\033[0m")

        @t.event_handler("on_call_ended")
        async def _ended(_t, reason):
            if self._closing:
                return
            self.session.log("system", event="hangup", by="callee", reason=reason)
            print(f"\n  \033[90m[{reason}]\033[0m")
            if not toolbox.ended and not self.session.summary:
                self.session.summary = "The business hung up before the call finished."
            await task.queue_frame(EndFrame())

        @t.event_handler("on_dtmf")
        async def _dtmf(_t, digit):
            self.session.log("system", event="dtmf_in", digit=digit)

        asyncio.get_running_loop().create_task(self._dial())

    async def _dial(self) -> None:
        assert self.ami
        await self.transport.listening.wait()
        self.session.log("system", event="dialing", endpoint=self.endpoint)
        try:
            self.call = await self.ami.originate(
                self.endpoint, "callagent-out",
                variables={"CALLAGENT_UUID": self.call_id, "AUDIOSOCKET_TARGET": self.cfg.audiosocket_target},
                timeout_s=RING_SECS,
            )
            ok = await self.call.answered(RING_SECS + 15)
        except (AMIError, asyncio.TimeoutError) as e:
            ok, self.call = False, self.call
            logger.error(f"Dialing failed: {e}")
        if not ok:
            reason = self.call.reason if self.call else "failed"
            self.session.log("system", event="not_answered", reason=reason)
            self.session.outcome = "no_answer"
            self.session.summary = f"Called {self.endpoint}: {reason}."
            print(f"\n  \033[31m[call not answered: {reason}]\033[0m")
            await self._task.queue_frame(EndFrame())
            return
        try:
            await asyncio.wait_for(self.transport.connected.wait(), 10)
        except asyncio.TimeoutError:
            msg = (f"The call was answered but Asterisk couldn't reach the agent at {self.cfg.audiosocket_target}. "
                   "Run `python -m agent.phone test` to check the audio path.")
            logger.error(msg)
            self.session.summary = msg
            await self.call.hangup()
            await self._task.queue_frame(EndFrame())

    async def dtmf(self, digits: str) -> None:
        if not self.call:
            raise AMIError("No call in progress")
        await self.call.dtmf(digits)
        self.session.log("system", event="dtmf_out", digits=digits)

    async def close(self) -> None:
        self._closing = True
        await self.transport.hang_up()
        if self.call and self.call.channel and not self.call.hung_up.is_set():
            await self.call.hangup()
        if self.ami:
            await self.ami.close()
