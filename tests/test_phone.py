"""Phone plumbing without Asterisk: AudioSocket protocol, resampling, AMI client and the transport."""

import asyncio
import math
import struct
import uuid

import numpy as np
import pytest

from agent.telephony.protocol import FRAME_BYTES, KIND_AUDIO, KIND_HANGUP, KIND_UUID, pack, read_message


def test_pack_and_read():
    async def go():
        r = asyncio.StreamReader()
        r.feed_data(pack(KIND_UUID, b"x" * 16) + pack(KIND_AUDIO, b"\1\0" * 160) + pack(KIND_HANGUP))
        r.feed_eof()
        return [await read_message(r) for _ in range(3)]

    msgs = asyncio.run(go())
    assert [k for k, _ in msgs] == [KIND_UUID, KIND_AUDIO, KIND_HANGUP]
    assert len(msgs[1][1]) == FRAME_BYTES and msgs[2][1] == b""


def test_phone2x_keeps_the_tone_and_length():
    pytest.importorskip("pipecat")
    from agent.telephony.audiosocket import Phone2x

    p = Phone2x()
    tone8 = (np.sin(2 * np.pi * 440 * np.arange(8000) / 8000) * 8000).astype(np.int16).tobytes()
    up = b"".join(p.up(tone8[i:i + 320]) for i in range(0, len(tone8), 320))
    assert len(up) == 2 * len(tone8)
    a = np.frombuffer(up, dtype=np.int16)[1000:]
    assert abs(np.fft.rfftfreq(len(a), 1 / 16000)[np.abs(np.fft.rfft(a)).argmax()] - 440) < 3
    down = b"".join(p.down(up[i:i + 640]) for i in range(0, len(up), 640))
    assert len(down) == len(tone8)
    d = np.frombuffer(down, dtype=np.int16)[500:]
    assert 6000 < np.abs(d).max() < 9000  # same level, no aliasing blow-up


async def _fake_ami_server(responses: dict):
    """A tiny AMI server: banner, accepts Login, answers actions, emits OriginateResponse."""
    async def handle(reader, writer):
        writer.write(b"Asterisk Call Manager/9.0.0\r\n")
        while True:
            msg = {}
            while True:
                line = await reader.readline()
                if not line:
                    return
                line = line.decode().strip()
                if not line:
                    break
                k, _, v = line.partition(":")
                msg[k.strip()] = v.strip()
            act, aid = msg.get("Action"), msg.get("ActionID")
            out = f"Response: Success\r\nActionID: {aid}\r\n"
            if act == "Login" and msg.get("Secret") != "s3cret":
                out = f"Response: Error\r\nActionID: {aid}\r\nMessage: Authentication failed\r\n"
            writer.write((out + "\r\n").encode())
            if act == "Originate":
                responses["originate"] = msg
                writer.write((f"Event: OriginateResponse\r\nActionID: {aid}\r\nResponse: Success\r\n"
                              f"Channel: PJSIP/business-00000001\r\nReason: 4\r\n\r\n").encode())
            if act == "PlayDTMF":
                responses.setdefault("dtmf", []).append(msg["Digit"])
            await writer.drain()

    return await asyncio.start_server(handle, "127.0.0.1", 0)


def test_ami_originate_and_dtmf():
    from agent.telephony.ami import AMI, AMIError

    async def go():
        seen: dict = {}
        srv = await _fake_ami_server(seen)
        port = srv.sockets[0].getsockname()[1]
        bad = AMI("127.0.0.1", port, "callagent", "wrong")
        with pytest.raises(AMIError, match="refused"):
            await bad.connect()
        ami = AMI("127.0.0.1", port, "callagent", "s3cret")
        await ami.connect()
        call = await ami.originate("PJSIP/business", "callagent-out", variables={"CALLAGENT_UUID": "u1", "X": "y"})
        assert await call.answered(2) and call.channel == "PJSIP/business-00000001" and call.reason == "answered"
        await call.dtmf("2#")
        await ami.close()
        srv.close()
        return seen

    seen = asyncio.run(go())
    assert seen["originate"]["Context"] == "callagent-out" and seen["originate"]["Async"] == "true"
    assert seen["dtmf"] == ["2", "#"]


def test_ami_unreachable_message():
    from agent.telephony.ami import AMI, AMIError

    with pytest.raises(AMIError, match="agent.phone start"):
        asyncio.run(AMI("127.0.0.1", 1, "x", "y").connect(timeout=1))


def test_transport_with_fake_asterisk():
    """A fake Asterisk connects, streams a tone in, and gets our audio back at real-time pace."""
    pytest.importorskip("pipecat")
    from pipecat.frames.frames import EndFrame, InputAudioRawFrame, OutputAudioRawFrame
    from pipecat.pipeline.pipeline import Pipeline
    from pipecat.pipeline.runner import PipelineRunner
    from pipecat.pipeline.task import PipelineParams, PipelineTask
    from pipecat.processors.frame_processor import FrameProcessor

    from agent.telephony.audiosocket import AudioSocketParams, AudioSocketTransport

    got = bytearray()

    class Rec(FrameProcessor):
        async def process_frame(self, frame, direction):
            await super().process_frame(frame, direction)
            if isinstance(frame, InputAudioRawFrame):
                got.extend(frame.audio)
            await self.push_frame(frame, direction)

    async def go():
        cid = str(uuid.uuid4())
        tr = AudioSocketTransport(AudioSocketParams(port=0, expected_uuid=cid))
        tr.input()._asp.port = 0
        task = PipelineTask(Pipeline([tr.input(), Rec(), tr.output()]),
                            params=PipelineParams(audio_in_sample_rate=16000, audio_out_sample_rate=16000))
        result = {}

        @tr.event_handler("on_call_connected")
        async def _c(_t, u):
            result["uuid"] = u
            tone = (np.sin(2 * np.pi * 300 * np.arange(8000) / 16000) * 5000).astype(np.int16).tobytes()  # 0.5 s
            for i in range(0, len(tone), 640):
                await task.queue_frame(OutputAudioRawFrame(audio=tone[i:i + 640], sample_rate=16000, num_channels=1))

        async def asterisk():
            await tr.listening.wait()
            port = tr.input()._as_server.sockets[0].getsockname()[1]
            r, w = await asyncio.open_connection("127.0.0.1", port)
            w.write(pack(KIND_UUID, uuid.UUID(cid).bytes))
            frame = b"".join(struct.pack("<h", int(4000 * math.sin(2 * math.pi * 500 * i / 8000))) for i in range(160))
            t0 = asyncio.get_running_loop().time()
            received = 0
            for _ in range(40):  # 0.8 s in
                w.write(pack(KIND_AUDIO, frame))
                await w.drain()
                await asyncio.sleep(0.02)
            while received < 20:
                k, p = await asyncio.wait_for(read_message(r), 2)
                if k == KIND_AUDIO:
                    received += 1
                    assert len(p) == FRAME_BYTES
            result["paced_secs"] = asyncio.get_running_loop().time() - t0
            w.write(pack(KIND_HANGUP))
            w.close()
            await asyncio.sleep(0.3)
            await task.queue_frame(EndFrame())

        asyncio.get_running_loop().create_task(asterisk())
        await asyncio.wait_for(PipelineRunner(handle_sigint=False).run(task), 15)
        return result

    result = asyncio.run(go())
    assert result["uuid"]
    assert len(got) >= 0.7 * 16000 * 2  # ~0.8 s arrived, upsampled to 16 kHz
    assert result["paced_secs"] >= 0.75  # we read only after sending 0.8 s; our 20 frames kept pace too
