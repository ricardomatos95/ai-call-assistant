"""Calls through your iPhone, placed from the Mac (Continuity: "Calls on Other Devices").

How the audio gets in and out (two free virtual audio cables, BlackHole):

    the business ──cellular──▶ iPhone ──Wi-Fi──▶ Mac Phone/FaceTime app
         Phone app speaker  = BlackHole 16ch ──▶ agent's ears   (system default output during the call)
         Phone app mic      = BlackHole 2ch  ◀── agent's voice  (system default input during the call)

During the call the Mac's default input/output are switched to the BlackHole devices (SwitchAudioSource)
and put back afterwards. The call is started with a tel: link and the "Call" button is clicked with
AppleScript (System Events), so the app running this needs Accessibility permission. Keypresses for
phone menus are played as tones into the call. Optionally both sides are mirrored to your headphones
(IPHONE_MONITOR_DEVICE) so you can listen in.
"""

from __future__ import annotations

import asyncio
import os
import queue
import shutil
import subprocess
import threading

from loguru import logger

# Button labels (name or accessibility description) in the Phone / FaceTime app and call notifications.
# Your macOS language decides which one appears; override with IPHONE_CALL_BUTTONS / IPHONE_END_BUTTONS.
CALL_BUTTONS = ["Call", "Chiama", "Ligar", "Llamar", "Appeler", "Anrufen"]
END_BUTTONS = ["End Call", "End", "Termina chiamata", "Termina", "Fine chiamata", "Riaggancia",
               "Terminar chamada", "Terminar", "Encerrar", "Colgar", "Raccrocher", "Auflegen"]
APPS = ["Phone", "FaceTime", "Telefono", "Telefone", "NotificationCenter"]

AGENT_IN = "BlackHole 16ch"  # the call's audio, as the agent hears it
AGENT_OUT = "BlackHole 2ch"  # the agent's voice, as the call's microphone


def _env_list(name: str, default: list[str]) -> list[str]:
    raw = os.getenv(name, "").strip()
    return [x.strip() for x in raw.split(",") if x.strip()] if raw else default


# ----------------------------------------------------------------------------- AppleScript
_FIND = r'''
on run argv
  set mode to item 1 of argv
  set wanted to rest of argv
  set appNames to {%APPS%}
  tell application "System Events"
    repeat with pname in appNames
      if exists process (pname as text) then
        tell process (pname as text)
          repeat with win in windows
            try
              set els to entire contents of win
            on error
              set els to {}
            end try
            repeat with e in els
              try
                if role of e is "AXButton" then
                  set n to ""
                  set d to ""
                  try
                    set n to name of e as text
                  end try
                  try
                    set d to description of e as text
                  end try
                  repeat with w in wanted
                    set w to w as text
                    if n is w or d is w or n starts with w or d starts with w then
                      if mode is "click" then click e
                      return (pname as text) & " | " & n & " | " & d
                    end if
                  end repeat
                end if
              end try
            end repeat
          end repeat
        end tell
      end if
    end repeat
  end tell
  return ""
end run
'''

_DUMP = r'''
on run argv
  set out to ""
  set appNames to {%APPS%}
  tell application "System Events"
    repeat with pname in appNames
      if exists process (pname as text) then
        tell process (pname as text)
          repeat with win in windows
            set out to out & "== " & (pname as text) & " window: " & (name of win as text) & linefeed
            try
              set els to entire contents of win
            on error
              set els to {}
            end try
            set i to 0
            repeat with e in els
              set i to i + 1
              if i > 250 then exit repeat
              try
                set r to role of e as text
                if r is in {"AXButton", "AXStaticText", "AXMenuButton", "AXPopUpButton"} then
                  set n to ""
                  set d to ""
                  try
                    set n to name of e as text
                  end try
                  try
                    set d to description of e as text
                  end try
                  set out to out & r & " | " & n & " | " & d & linefeed
                end if
              end try
            end repeat
          end repeat
        end tell
      end if
    end repeat
  end tell
  return out
end run
'''


def _script(src: str) -> str:
    return src.replace("%APPS%", ", ".join(f'"{a}"' for a in APPS))


async def osascript(src: str, *args: str, timeout: float = 15) -> tuple[int, str]:
    if not shutil.which("osascript"):
        return 127, "osascript not found (this only works on macOS)"
    proc = await asyncio.create_subprocess_exec(
        "osascript", "-", *args, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(src.encode()), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        return -1, "timed out"
    text = (out or b"").decode(errors="replace").strip()
    if proc.returncode:
        text = (err or b"").decode(errors="replace").strip() or text
    return proc.returncode or 0, text


def accessibility_hint(msg: str) -> str:
    if "not allowed assistive access" in msg or "-1719" in msg or "-25211" in msg or "1002" in msg:
        return ("macOS blocked the clicks: give Accessibility permission to the app running this project "
                "(Terminal, iTerm or your editor): System Settings > Privacy & Security > Accessibility.")
    return msg


class MacPhone:
    """Starts, watches and ends a call in the Mac's Phone/FaceTime app."""

    def __init__(self) -> None:
        self.call_buttons = _env_list("IPHONE_CALL_BUTTONS", CALL_BUTTONS)
        self.end_buttons = _env_list("IPHONE_END_BUTTONS", END_BUTTONS)

    async def dial(self, number: str) -> None:
        clean = "".join(c for c in number if c.isdigit() or c == "+")
        proc = await asyncio.create_subprocess_exec("open", f"tel://{clean}")
        await proc.wait()

    async def click_call(self) -> str:
        code, out = await osascript(_script(_FIND), "click", *self.call_buttons)
        if code:
            raise RuntimeError(accessibility_hint(out))
        return out

    async def in_call(self) -> bool:
        code, out = await osascript(_script(_FIND), "find", *self.end_buttons)
        if code:
            raise RuntimeError(accessibility_hint(out))
        return bool(out)

    async def hang_up(self) -> bool:
        code, out = await osascript(_script(_FIND), "click", *self.end_buttons)
        return code == 0 and bool(out)

    async def dump(self) -> str:
        code, out = await osascript(_script(_DUMP), timeout=30)
        return accessibility_hint(out) if code else out


# ----------------------------------------------------------------------------- audio
def switch_audio(kind: str, name: str | None = None) -> str:
    """Get (name=None) or set the Mac's default 'input' or 'output' device. Needs SwitchAudioSource."""
    exe = shutil.which("SwitchAudioSource")
    if not exe:
        raise RuntimeError("SwitchAudioSource is missing: brew install switchaudio-osx")
    args = [exe, "-t", kind] + (["-s", name] if name else ["-c"])
    r = subprocess.run(args, capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(r.stderr.strip() or r.stdout.strip())
    return r.stdout.strip()


def list_audio_devices() -> list[dict]:
    import pyaudio

    p = pyaudio.PyAudio()
    try:
        return [
            {"index": i, "name": d["name"], "inputs": d["maxInputChannels"], "outputs": d["maxOutputChannels"]}
            for i in range(p.get_device_count()) for d in [p.get_device_info_by_index(i)]
        ]
    finally:
        p.terminate()


def find_device(name: str, want: str) -> int | None:
    key = "inputs" if want == "input" else "outputs"
    for d in list_audio_devices():
        if d["name"].strip().lower() == name.lower() and d[key] > 0:
            return d["index"]
    for d in list_audio_devices():
        if name.lower() in d["name"].lower() and d[key] > 0:
            return d["index"]
    return None


class AudioRoute:
    """Point the Mac's default mic/speaker at the BlackHole cables for the call, then restore them."""

    def __init__(self) -> None:
        self.saved: dict[str, str] = {}

    def apply(self) -> None:
        import atexit

        self.saved = {"input": switch_audio("input"), "output": switch_audio("output")}
        atexit.register(self.restore)  # even if the agent crashes, give the Mac its mic and speakers back
        switch_audio("output", AGENT_IN)  # the call's audio goes into the agent's ears
        switch_audio("input", AGENT_OUT)  # the agent's voice becomes the call's microphone
        logger.info(f"Audio routed through BlackHole (was: in={self.saved['input']}, out={self.saved['output']})")

    def restore(self) -> None:
        for kind, name in self.saved.items():
            try:
                switch_audio(kind, name)
            except Exception as e:
                logger.warning(f"Couldn't restore the {kind} device to {name}: {e}")
        if self.saved:
            logger.info("Audio devices restored")
        self.saved = {}


# ----------------------------------------------------------------------------- listen in
class Monitor:
    """Mirror audio to a device of your choice (e.g. headphones) without blocking the pipeline."""

    def __init__(self, device_index: int, rate: int):
        import pyaudio

        self._pa = pyaudio.PyAudio()
        self._stream = self._pa.open(format=pyaudio.paInt16, channels=1, rate=rate, output=True,
                                     output_device_index=device_index)
        self._q: queue.Queue[bytes | None] = queue.Queue(maxsize=500)
        self._t = threading.Thread(target=self._run, daemon=True)
        self._t.start()

    def _run(self) -> None:
        while True:
            chunk = self._q.get()
            if chunk is None:
                break
            try:
                self._stream.write(chunk)
            except Exception:
                break

    def feed(self, chunk: bytes) -> None:
        try:
            self._q.put_nowait(chunk)
        except queue.Full:
            pass

    def clear(self) -> None:
        try:
            while True:
                self._q.get_nowait()
        except queue.Empty:
            pass

    def close(self) -> None:
        self._q.put(None)
        self._t.join(timeout=1)
        try:
            self._stream.close()
            self._pa.terminate()
        except Exception:
            pass


# ----------------------------------------------------------------------------- one call
class IPhoneLine:
    """Same surface as telephony.line.PhoneLine, for agent.bot --iphone."""

    def __init__(self, cfg, session, number: str):
        self.cfg = cfg
        self.session = session
        self.number = number
        self.phone = MacPhone()
        self.route = AudioRoute()
        self.transport = None
        self._task = None
        self._watch: asyncio.Task | None = None
        self._closing = False
        self.monitors: list[Monitor] = []

    async def check(self) -> None:
        missing = [n for n, w in ((AGENT_IN, "input"), (AGENT_OUT, "output")) if find_device(n, w) is None]
        if missing:
            raise SystemExit(f"Missing virtual audio device(s): {', '.join(missing)}. "
                             "Install: brew install blackhole-2ch blackhole-16ch (then log out and in).")
        try:
            switch_audio("output")
            await self.phone.in_call()  # also proves Accessibility permission
        except RuntimeError as e:
            raise SystemExit(str(e))
        from pipecat.transports.local.audio import LocalAudioTransport, LocalAudioTransportParams

        self.transport = LocalAudioTransport(LocalAudioTransportParams(
            audio_in_enabled=True, audio_out_enabled=True,
            input_device_index=find_device(AGENT_IN, "input"),
            output_device_index=find_device(AGENT_OUT, "output"),
        ))

    def monitor_taps(self):
        """(after input, after TTS) processors that mirror both sides to IPHONE_MONITOR_DEVICE, or (None, None)."""
        name = os.getenv("IPHONE_MONITOR_DEVICE", "").strip()
        if not name:
            return None, None
        idx = find_device(name, "output")
        if idx is None:
            logger.warning(f"IPHONE_MONITOR_DEVICE '{name}' not found; not mirroring the call")
            return None, None
        from pipecat.frames.frames import InputAudioRawFrame, InterruptionFrame, TTSAudioRawFrame
        from pipecat.processors.frame_processor import FrameProcessor

        line = self

        class Tap(FrameProcessor):
            def __init__(self, frame_type, **kw):
                super().__init__(**kw)
                self._type = frame_type
                self._mon: Monitor | None = None

            async def process_frame(self, frame, direction):
                await super().process_frame(frame, direction)
                if isinstance(frame, self._type):
                    if not self._mon:
                        self._mon = Monitor(idx, frame.sample_rate)
                        line.monitors.append(self._mon)
                    self._mon.feed(frame.audio)
                elif isinstance(frame, InterruptionFrame) and self._mon and self._type is TTSAudioRawFrame:
                    self._mon.clear()
                await self.push_frame(frame, direction)

        return Tap(InputAudioRawFrame), Tap(TTSAudioRawFrame)

    def attach(self, task, toolbox) -> None:
        self._task = task
        self._toolbox = toolbox
        asyncio.get_running_loop().create_task(self._dial())

    async def _dial(self) -> None:
        try:
            self.route.apply()
        except Exception as e:
            self.session.summary = f"Couldn't route the audio: {e}"
            await self._end()
            return
        self.session.log("system", event="dialing", via="iphone", number=self.number)
        print(f"\n  \033[90m[calling {self.number} through your iPhone...]\033[0m")
        await self.phone.dial(self.number)
        started = False
        for i in range(40):  # ~40 s to get the call going
            await asyncio.sleep(1)
            try:
                if await self.phone.in_call():
                    started = True
                    break
                if i in (1, 3, 6, 10):
                    hit = await self.phone.click_call()
                    if hit:
                        logger.info(f"clicked: {hit}")
            except RuntimeError as e:
                self.session.summary = str(e)
                print(f"\n  \033[31m[{e}]\033[0m")
                break
            if i == 12:
                print("  \033[33m[couldn't start the call by itself: click Call on the Mac to continue]\033[0m")
        if not started:
            self.session.log("system", event="not_answered", reason="call didn't start")
            self.session.outcome = self.session.outcome or "no_answer"
            self.session.summary = self.session.summary or "The call through the iPhone didn't start."
            await self._end()
            return
        self.session.log("system", event="call_started", via="iphone")
        print("  \033[90m[call in progress: the agent is listening]\033[0m")
        self._watch = asyncio.get_running_loop().create_task(self._watch_call())

    async def _watch_call(self) -> None:
        """When the call disappears from the Mac (they hung up), end the session."""
        misses = 0
        while not self._closing:
            await asyncio.sleep(1.5)
            try:
                live = await self.phone.in_call()
            except RuntimeError:
                live = True  # can't tell: keep going
            misses = 0 if live else misses + 1
            if misses >= 2 and not self._closing:
                self.session.log("system", event="hangup", by="callee", reason="call ended on the phone")
                print("\n  \033[90m[the call ended]\033[0m")
                if not self._toolbox.ended and not self.session.summary:
                    self.session.summary = "The business hung up before the call finished."
                await self._end()
                return

    async def _end(self) -> None:
        from pipecat.frames.frames import EndFrame

        if self._task:
            await self._task.queue_frame(EndFrame())

    async def dtmf(self, digits: str) -> None:
        """Phone menus: play the keypad tones into the call (in-band)."""
        from pipecat.frames.frames import OutputDTMFUrgentFrame

        if not self._task:
            raise RuntimeError("No call in progress")
        await self._task.queue_frame(OutputDTMFUrgentFrame.from_string(digits))
        self.session.log("system", event="dtmf_out", digits=digits, mode="in-band")

    async def close(self) -> None:
        self._closing = True
        if self._watch:
            self._watch.cancel()
        try:
            if await self.phone.in_call():
                await asyncio.sleep(1.0)  # let the goodbye finish
                if await self.phone.hang_up():
                    self.session.log("system", event="hangup", by="agent")
                else:
                    print("  \033[33m[couldn't hang up by itself: end the call on the Mac or iPhone]\033[0m")
        except RuntimeError:
            pass
        self.route.restore()
        for m in self.monitors:
            m.close()
