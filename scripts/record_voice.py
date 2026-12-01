"""Record a clean voice sample for Pocket-TTS cloning, with quality checks.

    python scripts/record_voice.py                 # 30 s, default mic -> voices/sample_pt.wav
    python scripts/record_voice.py --seconds 25 --device 2
    python scripts/record_voice.py --check my.wav  # only analyse an existing file

    python scripts/record_voice.py --lang it       # Italian passage -> voices/sample_it.wav

Read the passage shown on screen, naturally, as if you were on the phone.
The clone copies everything in the sample: your tone, pace, room echo and background noise.
"""

from __future__ import annotations

import argparse
import sys
import time
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
SR = 24000  # Pocket-TTS works at 24 kHz

PASSAGES = {
    "pt": """\
Bom dia. Estou a ligar porque queria marcar uma consulta
para a próxima semana. De preferência ao fim da tarde, depois das cinco,
mas se não for possível, também posso de manhã cedo. Pode ser na terça ou
na quinta-feira? Ah, e já agora, o meu número de telemóvel continua o mesmo.
Muito obrigado, fico a aguardar a confirmação. Tenha um bom dia!""",
    "it": """\
Buongiorno. La chiamo perché vorrei prenotare un appuntamento
per la settimana prossima. Preferirei nel tardo pomeriggio, dopo le cinque,
ma se non è possibile va bene anche la mattina presto. Potrebbe essere martedì
o giovedì? Ah, e comunque il mio numero di cellulare è sempre lo stesso.
La ringrazio molto, aspetto la conferma. Buona giornata!""",
}


def analyse(x: np.ndarray, sr: int = SR) -> tuple[np.ndarray, list[str]]:
    """Trim silence, normalise, and return (clean_audio, warnings)."""
    warnings: list[str] = []
    x = x.astype(np.float32)
    if x.size == 0:
        return x, ["empty recording"]
    if np.mean(np.abs(x) > 0.99) > 0.001:
        warnings.append("clipping: you were too loud or too close. Move back a little or lower the input gain")
    x = x - np.mean(x)  # remove DC

    # 20 ms frame energy for silence trimming / noise estimate
    f = int(0.02 * sr)
    n = len(x) // f
    if n == 0:
        return x, ["recording too short"]
    rms = np.sqrt(np.mean(x[: n * f].reshape(n, f) ** 2, axis=1) + 1e-12)
    db = 20 * np.log10(rms + 1e-12)
    speech_level = np.percentile(db, 90)
    noise_floor = np.percentile(db, 10)
    voiced = np.where(db > speech_level - 30)[0]
    if voiced.size:
        a = max(0, (voiced[0] - 10) * f)  # keep ~200 ms margin
        b = min(len(x), (voiced[-1] + 10) * f)
        x = x[a:b]

    dur = len(x) / sr
    if dur < 8:
        warnings.append(f"only {dur:.1f}s of speech; aim for 15-30 s")
    elif dur > 40:
        warnings.append(f"{dur:.1f}s is long; 15-30 s is enough (it is fine, just slower to process)")
    snr = speech_level - noise_floor
    if snr < 30:
        warnings.append(
            f"background noise is high (speech is only {snr:.0f} dB above it). Try a quieter room, close windows, "
            "turn off fans/AC, or clean it with Adobe Podcast Enhance"
        )
    if speech_level < -35:
        warnings.append("very quiet recording: get closer to the mic or raise the input level")

    peak = np.max(np.abs(x)) or 1.0
    x = x / peak * 10 ** (-1 / 20)  # peak-normalise to -1 dBFS
    print(f"  duration {dur:.1f}s | speech level {speech_level:.0f} dBFS | noise floor {noise_floor:.0f} dBFS | SNR ~{snr:.0f} dB")
    return x, warnings


def save_wav(path: Path, x: np.ndarray, sr: int = SR) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    pcm = (np.clip(x, -1, 1) * 32767).astype(np.int16)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())


def load_wav(path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path), "rb") as w:
        sr, ch, width = w.getframerate(), w.getnchannels(), w.getsampwidth()
        raw = w.readframes(w.getnframes())
    if width != 2:
        sys.exit("expected 16-bit WAV; convert first: afconvert -f WAVE -d LEI16@24000 -c 1 in.m4a out.wav")
    x = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    return x, sr


def record(seconds: int, device: int | None, lang: str = "pt") -> np.ndarray:
    import pyaudio

    pa = pyaudio.PyAudio()
    stream = pa.open(format=pyaudio.paInt16, channels=1, rate=SR, input=True,
                     input_device_index=device, frames_per_buffer=1024)
    print("\nRead this aloud, naturally, like on a phone call:\n")
    print("\033[1m" + PASSAGES[lang] + "\033[0m\n")
    for i in (3, 2, 1):
        print(f"  starting in {i}...", end="\r")
        time.sleep(1)
    print("  \033[31m● recording\033[0m — speak now" + " " * 20)
    frames, t0 = [], time.time()
    try:
        while time.time() - t0 < seconds:
            frames.append(stream.read(1024, exception_on_overflow=False))
            left = seconds - (time.time() - t0)
            print(f"  \033[31m●\033[0m {left:4.1f}s left  (Ctrl+C to stop early)", end="\r")
    except KeyboardInterrupt:
        pass
    print("\n  done.")
    stream.stop_stream()
    stream.close()
    pa.terminate()
    return np.frombuffer(b"".join(frames), dtype=np.int16).astype(np.float32) / 32768


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=int, default=30)
    ap.add_argument("--device", type=int, help="input device index (scripts/list_audio_devices.py)")
    ap.add_argument("--lang", choices=sorted(PASSAGES), default="pt", help="passage language (pt or it)")
    ap.add_argument("--out", help="default: voices/sample_<lang>.wav")
    ap.add_argument("--check", help="analyse an existing 16-bit WAV instead of recording")
    args = ap.parse_args()

    if args.check:
        x, sr = load_wav(Path(args.check))
        clean, warns = analyse(x, sr)
        out = Path(args.check).with_name(Path(args.check).stem + "_clean.wav")
        save_wav(out, clean, sr)
    else:
        clean, warns = analyse(record(args.seconds, args.device, args.lang))
        out = Path(args.out) if args.out else ROOT / "voices" / f"sample_{args.lang}.wav"
        save_wav(out, clean)

    print(f"\nSaved -> {out}")
    if warns:
        print("\n\033[33mWarnings:\033[0m")
        for w in warns:
            print(f"  - {w}")
        print("Consider re-recording; the clone copies these flaws.")
    else:
        print("\033[32mLooks clean.\033[0m")
    lang_flag = "" if args.check or args.lang == "pt" else " --language italian"
    print(f"\nListen to it (afplay {out}), then:\n  python scripts/export_voice.py {out}{lang_flag}")


if __name__ == "__main__":
    main()
