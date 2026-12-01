"""Real calls through your iPhone, placed from this Mac.

    python -m agent.iphone check            # is everything in place? (BlackHole, SwitchAudioSource, permissions)
    python -m agent.iphone inspect          # list the buttons macOS shows in the Phone/FaceTime app (for debugging)
    python -m agent.iphone test +39...      # call a number, route the audio, show levels, hang up after 20 s

A real call with the agent:
    python -m agent.bot scenarios/live_it_ristorante.toml --iphone +390612345678

One-time setup: see README > Real calls through your iPhone.
"""

from __future__ import annotations

import argparse
import asyncio
import shutil
import sys
import time

from .telephony.iphone import AGENT_IN, AGENT_OUT, AudioRoute, MacPhone, find_device, switch_audio


def check() -> list[tuple[bool, str]]:
    out: list[tuple[bool, str]] = []
    if sys.platform != "darwin":
        return [(False, "This only works on macOS.")]
    for name, want in ((AGENT_IN, "input"), (AGENT_OUT, "output")):
        ok = find_device(name, want) is not None
        out.append((ok, f"{name}: {'found' if ok else 'missing (brew install blackhole-2ch blackhole-16ch)'}"))
    if shutil.which("SwitchAudioSource"):
        try:
            out.append((True, f"SwitchAudioSource: ok (current output: {switch_audio('output')})"))
        except RuntimeError as e:
            out.append((False, f"SwitchAudioSource: {e}"))
    else:
        out.append((False, "SwitchAudioSource: missing (brew install switchaudio-osx)"))
    try:
        asyncio.run(MacPhone().in_call())
        out.append((True, "Accessibility (clicking Call/End): allowed"))
    except RuntimeError as e:
        out.append((False, str(e)))
    out.append((True, "Also needed: iPhone > Settings > Apps > Phone > Calls on Other Devices > this Mac ON, "
                      "same Apple Account and Wi-Fi. Test by calling any number from the Mac's Phone app."))
    return out


async def _test(number: str, seconds: int) -> None:
    import numpy as np
    import pyaudio

    phone, route = MacPhone(), AudioRoute()
    route.apply()
    pa = pyaudio.PyAudio()
    stream = pa.open(format=pyaudio.paInt16, channels=1, rate=16000, input=True,
                     input_device_index=find_device(AGENT_IN, "input"), frames_per_buffer=1600)
    try:
        print(f"Calling {number} through your iPhone...")
        await phone.dial(number)
        started = False
        for i in range(30):
            await asyncio.sleep(1)
            if await phone.in_call():
                started = True
                break
            if i in (1, 3, 6, 10):
                hit = await phone.click_call()
                if hit:
                    print(f"  clicked: {hit}")
            if i == 12:
                print("  Couldn't start the call by itself: click Call on the Mac.")
        if not started:
            print("The call didn't start. Run `python -m agent.iphone inspect` while the call window is open "
                  "and send me the output.")
            return
        print(f"Call in progress: showing what the agent hears for {seconds} s (then hanging up).")
        peak, t_end = 0, time.monotonic() + seconds
        while time.monotonic() < t_end:
            data = await asyncio.to_thread(stream.read, 1600, False)
            level = int(np.abs(np.frombuffer(data, dtype=np.int16)).max())
            peak = max(peak, level)
            print(f"\r  call audio: {'#' * min(40, level // 500):<40}", end="", flush=True)
        print()
        ok = await phone.hang_up()
        print("Hung up." if ok else "Couldn't find the End button: hang up on the Mac or iPhone.")
        print("OK: the agent can hear the call." if peak > 800 else
              "The agent heard (almost) nothing. Check that the Phone app uses the default speaker, "
              "or pick 'BlackHole 16ch' as its output.")
    finally:
        stream.close()
        pa.terminate()
        route.restore()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=["check", "inspect", "test"])
    ap.add_argument("number", nargs="?")
    ap.add_argument("--seconds", type=int, default=20)
    args = ap.parse_args()
    if args.action == "check":
        results = check()
        for ok, msg in results:
            print(("  ok   " if ok else "  FIX  ") + msg)
        sys.exit(0 if all(ok for ok, _ in results) else 1)
    if args.action == "inspect":
        print(asyncio.run(MacPhone().dump()) or "No Phone/FaceTime windows open.")
        return
    if not args.number:
        sys.exit("Which number? python -m agent.iphone test +39...")
    asyncio.run(_test(args.number, args.seconds))


if __name__ == "__main__":
    main()
