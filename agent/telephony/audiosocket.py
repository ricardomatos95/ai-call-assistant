"""Pipecat transport over Asterisk's AudioSocket protocol.

Wire format: see protocol.py.

We listen on a TCP port; Asterisk connects when the callee answers. Incoming audio is resampled to
the pipeline's rate (16 kHz for Whisper/VAD); outgoing audio is resampled to 8 kHz and sent in
20 ms frames at real-time pace, so interruptions cut the agent off immediately.
"""

from __future__ import annotations

import asyncio
import time
import uuid as uuidlib

from loguru import logger
import numpy as np
from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    Frame,
    InputAudioRawFrame,
    InterruptionFrame,
    OutputAudioRawFrame,
    StartFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.transports.base_input import BaseInputTransport
from pipecat.transports.base_output import BaseOutputTransport
from pipecat.transports.base_transport import BaseTransport, TransportParams

from .protocol import (  # noqa: F401  (re-exported)
    FRAME_BYTES, FRAME_SECS, KIND_AUDIO, KIND_DTMF, KIND_ERROR, KIND_HANGUP, KIND_UUID, PHONE_RATE, pack, read_message,
)

PIPELINE_RATE = 16000  # the pipeline runs at 16 kHz (Whisper, VAD); the phone line is 8 kHz
MAX_LEAD_SECS = 0.06  # how far ahead of real time we let audio run (smooths scheduling jitter)


class Phone2x:
    """8 kHz <-> 16 kHz with a small FIR filter that keeps its state between 20 ms frames.

    Pipecat's streaming resampler emits audio in ~100 ms blocks, which delays voice detection;
    this is a plain 2x interpolator/decimator with ~2 ms of delay.
    """

    TAPS = 47

    def __init__(self) -> None:
        n = np.arange(self.TAPS) - (self.TAPS - 1) / 2
        h = np.sinc(0.45 * n) * 0.45 * np.hamming(self.TAPS)  # low-pass at 0.45 x 8 kHz = 3.6 kHz
        self.h = (h / h.sum()).astype(np.float64)
        self._up_state = np.zeros(self.TAPS - 1)
        self._down_state = np.zeros(self.TAPS - 1)
        self._down_phase = 0

    def up(self, pcm8: bytes) -> bytes:
        x = np.frombuffer(pcm8, dtype=np.int16).astype(np.float64)
        if not len(x):
            return b""
        z = np.zeros(len(x) * 2)
        z[::2] = x * 2.0
        buf = np.concatenate([self._up_state, z])
        y = np.convolve(buf, self.h, mode="valid")
        self._up_state = buf[-(self.TAPS - 1):]
        return np.clip(y, -32768, 32767).astype(np.int16).tobytes()

    def down(self, pcm16: bytes) -> bytes:
        x = np.frombuffer(pcm16, dtype=np.int16).astype(np.float64)
        if not len(x):
            return b""
        buf = np.concatenate([self._down_state, x])
        y = np.convolve(buf, self.h, mode="valid")
        self._down_state = buf[-(self.TAPS - 1):]
        out = y[self._down_phase::2]
        self._down_phase = (self._down_phase + len(y)) % 2
        return np.clip(out, -32768, 32767).astype(np.int16).tobytes()

    def reset_down(self) -> None:
        self._down_state[:] = 0


class AudioSocketParams(TransportParams):
    audio_in_enabled: bool = True
    audio_out_enabled: bool = True
    audio_in_sample_rate: int | None = PIPELINE_RATE
    audio_out_sample_rate: int | None = PIPELINE_RATE
    audio_out_end_silence_secs: int = 0  # we hang up ourselves; no trailing silence needed
    host: str = "0.0.0.0"
    port: int = 9092
    expected_uuid: str | None = None  # accept only this call (None = the first one)


class AudioSocketTransport(BaseTransport):
    """Events: on_call_connected(transport, uuid), on_call_ended(transport, reason), on_dtmf(transport, digit)."""

    def __init__(self, params: AudioSocketParams, **kwargs):
        super().__init__(**kwargs)
        self._params = params
        self._input: AudioSocketInput | None = None
        self._output: AudioSocketOutput | None = None
        self.writer: asyncio.StreamWriter | None = None
        self.call_uuid: str | None = None
        self.connected = asyncio.Event()
        self.listening = asyncio.Event()
        self.frames_in = 0  # 20 ms frames received from / sent to Asterisk (diagnostics)
        self.frames_out = 0
        self._register_event_handler("on_call_connected")
        self._register_event_handler("on_call_ended")
        self._register_event_handler("on_dtmf")

    def input(self) -> FrameProcessor:
        if not self._input:
            self._input = AudioSocketInput(self, self._params)
        return self._input

    def output(self) -> FrameProcessor:
        if not self._output:
            self._output = AudioSocketOutput(self, self._params)
        return self._output

    async def send(self, kind: int, payload: bytes = b"") -> bool:
        w = self.writer
        if not w or w.is_closing():
            return False
        try:
            w.write(pack(kind, payload))
            await w.drain()
            return True
        except (ConnectionError, RuntimeError):
            return False

    async def hang_up(self) -> None:
        if self.writer and not self.writer.is_closing():
            await self.send(KIND_HANGUP)
            try:
                self.writer.close()
            except Exception:
                pass
        self.writer = None


class AudioSocketInput(BaseInputTransport):
    def __init__(self, transport: AudioSocketTransport, params: AudioSocketParams, **kwargs):
        super().__init__(params, **kwargs)
        self._ast = transport
        self._asp = params
        self._as_server: asyncio.base_events.Server | None = None
        self._phone_resampler = Phone2x()
        self._as_reader_task: asyncio.Task | None = None

    async def start(self, frame: StartFrame):
        await super().start(frame)
        if not self._as_server:
            self._as_server = await asyncio.start_server(self._on_connection, self._asp.host, self._asp.port)
            logger.info(f"AudioSocket listening on {self._asp.host}:{self._asp.port}")
        self._ast.listening.set()
        await self.set_transport_ready(frame)

    async def stop(self, frame: EndFrame):
        await super().stop(frame)
        await self._close()

    async def cancel(self, frame: CancelFrame):
        await super().cancel(frame)
        await self._close()

    async def _close(self):
        if self._as_server:
            self._as_server.close()
            self._as_server = None

    async def _on_connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            kind, payload = await asyncio.wait_for(read_message(reader), timeout=5)
        except Exception:
            writer.close()
            return
        call_id = str(uuidlib.UUID(bytes=payload)) if kind == KIND_UUID and len(payload) == 16 else ""
        want = self._asp.expected_uuid
        if self._ast.writer is not None or (want and call_id != want):
            logger.warning(f"AudioSocket: refusing extra/unknown call {call_id or '?'}")
            writer.write(pack(KIND_HANGUP))
            writer.close()
            return
        self._ast.writer, self._ast.call_uuid = writer, call_id
        self._ast.connected.set()
        logger.info(f"AudioSocket: call {call_id} connected")
        await self._ast._call_event_handler("on_call_connected", call_id)
        reason = "callee hung up"
        try:
            while True:
                kind, payload = await read_message(reader)
                if kind == KIND_AUDIO:
                    self._ast.frames_in += 1
                    audio = self._phone_resampler.up(payload)
                    if audio:
                        await self.push_audio_frame(
                            InputAudioRawFrame(audio=audio, sample_rate=self.sample_rate, num_channels=1)
                        )
                elif kind == KIND_DTMF and payload:
                    await self._ast._call_event_handler("on_dtmf", payload[:1].decode(errors="replace"))
                elif kind == KIND_HANGUP:
                    break
                elif kind == KIND_ERROR:
                    reason = f"asterisk error {payload.hex()}"
                    break
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        except asyncio.CancelledError:
            raise
        finally:
            was_ours = self._ast.writer is writer
            if was_ours:
                self._ast.writer = None
                logger.info(f"AudioSocket: call ended ({reason})")
                await self._ast._call_event_handler("on_call_ended", reason)


class AudioSocketOutput(BaseOutputTransport):
    def __init__(self, transport: AudioSocketTransport, params: AudioSocketParams, **kwargs):
        super().__init__(params, **kwargs)
        self._ast = transport
        self._phone_resampler = Phone2x()
        self._out_buf = bytearray()
        self._due = 0.0  # monotonic time the next 20 ms frame is due

    async def start(self, frame: StartFrame):
        await super().start(frame)
        if self.sample_rate != PIPELINE_RATE:
            raise ValueError(f"AudioSocket output needs a {PIPELINE_RATE} Hz pipeline, got {self.sample_rate}")
        await self.set_transport_ready(frame)

    async def stop(self, frame: EndFrame):
        await super().stop(frame)
        await self._drain()
        await asyncio.sleep(0.4)  # let the last words reach the phone before hanging up
        await self._ast.hang_up()

    async def cancel(self, frame: CancelFrame):
        await super().cancel(frame)
        await self._ast.hang_up()

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if isinstance(frame, InterruptionFrame):
            self._out_buf.clear()
            self._phone_resampler.reset_down()
            self._due = 0.0

    async def write_audio_frame(self, frame: OutputAudioRawFrame) -> bool:
        if not self._ast.writer:
            return True  # nobody on the line yet: drop it
        # The base transport has already resampled to our output rate (frame.sample_rate may still say
        # the TTS's own rate, as in Pipecat's websocket transport).
        audio = self._phone_resampler.down(frame.audio)
        self._out_buf.extend(audio)
        while len(self._out_buf) >= FRAME_BYTES:
            chunk = bytes(self._out_buf[:FRAME_BYTES])
            del self._out_buf[:FRAME_BYTES]
            if not await self._send_paced(chunk):
                return False
        return True

    async def _drain(self):
        if self._out_buf and self._ast.writer:
            pad = (-len(self._out_buf)) % FRAME_BYTES
            chunk = bytes(self._out_buf) + b"\x00" * pad
            self._out_buf.clear()
            for i in range(0, len(chunk), FRAME_BYTES):
                await self._send_paced(chunk[i:i + FRAME_BYTES])

    async def _send_paced(self, chunk: bytes) -> bool:
        now = time.monotonic()
        if self._due < now - FRAME_SECS:  # fell behind (or first frame): restart the clock
            self._due = now
        ahead = self._due - now
        if ahead > MAX_LEAD_SECS:
            await asyncio.sleep(ahead - MAX_LEAD_SECS)
        self._due += FRAME_SECS
        self._ast.frames_out += 1
        return await self._ast.send(KIND_AUDIO, chunk)
