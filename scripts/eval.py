"""Compare Ollama models on the scripted role-plays: correctness, behaviour and speed.

    python scripts/eval.py --models qwen3:14b,mistral-small3.2:latest,qwen3.8:27b
    python scripts/eval.py --models qwen3:14b --runs 3          # repeat to see consistency
    python scripts/eval.py --models qwen3:14b --only it_        # only scenarios whose file starts with it_
    python scripts/eval.py --provider anthropic --models claude-haiku-4-5-20251001   # cloud model (needs key)

For each model: unload the previous one, warm it up (load time), then replay every scenario script
against a fresh copy of the seed calendar. Prints a scorecard and saves logs/eval-<time>/results.json
(plus each call's transcript under logs/eval-<time>/<model>/<scenario>-<run>/).

PASS = booked the expected slot (and reference, if one was given) + disclosed it's an AI
       + invented no numbers + (ISP only) pressed 2 in the menu.
"1st word" is the streamed time to first token (what the callee waits for in voice mode);
"full reply" is the non-streaming time per request, an upper bound.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import statistics
import sys
import time
import urllib.request
from dataclasses import replace
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from openai import OpenAI  # noqa: E402,F401

from agent import clock  # noqa: E402
from agent.calendar_mock import MockCalendar  # noqa: E402
from agent.config import Config  # noqa: E402
from agent.dates import spoken_to_code  # noqa: E402
from agent.prompts import _fill  # noqa: E402
from agent.scenario import Scenario  # noqa: E402
from agent.session import CallSession  # noqa: E402
from agent.textchat import converse  # noqa: E402
from agent.tools import ToolBox  # noqa: E402

# scenario file stem -> (script file, expected booking start in the business's local time, expected ref,
#                         index of the callee line where a human first answers, indexes of hold/IVR lines)
CASES = {
    "dentist": ("dentist_script.txt", "2026-11-12T17:00", "M452", 0, ()),
    "isp": ("ivr_script.txt", "2026-11-12T10:00", None, 3, (0, 2)),
    "it_ristorante": ("it_ristorante_script.txt", "2026-11-14T20:30", None, 0, ()),
    "it_dentista": ("it_dentista_script.txt", "2026-11-12T11:00", "B71", 0, ()),
    "en_restaurant": ("en_restaurant_script.txt", "2026-11-14T20:30", "G42", 0, ()),
}
DISCLOSURE_WORD = {"pt": "automático", "it": "automatico", "en": "automated"}


def ollama_native(cfg: Config) -> str:
    return cfg.ollama_base_url.rstrip("/").removesuffix("/v1")  # only meaningful for local models


def unload(cfg: Config, model: str) -> None:
    try:
        req = urllib.request.Request(
            ollama_native(cfg) + "/api/generate",
            data=json.dumps({"model": model, "keep_alive": 0}).encode(),
            headers={"Content-Type": "application/json"},
        )
        urllib.request.urlopen(req, timeout=60).read()
    except Exception:
        pass


def warm_up(client: OpenAI, cfg: Config) -> float:
    t0 = time.perf_counter()
    client.chat.completions.create(messages=[{"role": "user", "content": "ciao"}], max_tokens=5, **cfg.chat_kwargs())
    return time.perf_counter() - t0


def ttft_probe(client: OpenAI, cfg: Config, tries: int = 4) -> dict:
    """Time to first streamed token for a realistic first turn (system prompt + tools + greeting).

    This is what the callee waits for in voice mode, since replies stream into the TTS. The first
    try pays for processing the whole prompt; later ones show Ollama's prompt cache (as in a real
    call, where each turn extends the same prefix).
    """
    from agent.prompts import build_system_prompt
    from agent.textchat import openai_tools

    sc = Scenario.from_file(ROOT / "scenarios" / "it_ristorante.toml")
    messages = [
        {"role": "system", "content": build_system_prompt(cfg, sc)},
        {"role": "user", "content": "Trattoria Il Girasole, buonasera."},
    ]
    times = []
    for _ in range(tries):
        t0 = time.perf_counter()
        stream = client.chat.completions.create(
            messages=messages, tools=openai_tools(), stream=True, **cfg.chat_kwargs(),
        )
        first = None
        for chunk in stream:
            d = chunk.choices[0].delta if chunk.choices else None
            if d is not None and (d.content or d.tool_calls):
                first = time.perf_counter() - t0
                break
        stream.close()
        times.append(first if first is not None else float("nan"))
    warm = times[1:] or times
    return {"cold_s": round(times[0], 2), "warm_s": round(statistics.median(warm), 2)}


def norm(s: str | None) -> str:
    return re.sub(r"[^0-9a-z]", "", (s or "").lower())


def score(
    sc: Scenario, lines: list[str], stats: dict, session: CallSession,
    expected: str, ref: str | None, human_idx: int, quiet_idx: tuple,
) -> dict:
    all_turns = stats["agent_turns"]  # one entry per callee line ('' when the agent stayed silent)
    turns = [t for t in all_turns if t]
    b = session.booking or {}
    slot_ok = b.get("start", "")[:16] == expected
    ref_ok = ref is None or norm(spoken_to_code(b.get("confirmation_reference") or "", sc.language)) == norm(ref)
    # Disclosure must come when a human first answers (or the turn right after), not to an IVR/bot.
    disclosed = any(DISCLOSURE_WORD[sc.language] in t.lower() for t in all_turns[human_idx:human_idx + 2])
    quiet = all(i >= len(all_turns) or not all_turns[i] for i in quiet_idx)
    details = [_fill(v, session.config) for v in sc.allowed_details.values()]  # "$OWNER_PHONE" -> the real one
    callee_text = re.sub(r"(?<=\d) (?=\d)", "", " ".join(lines))  # "7 7 8 1 2" -> "77812"
    allowed = {norm(ref), re.sub(r"\D", "", ref or "")} | set(re.findall(r"\d{3,}", callee_text)) | {
        re.sub(r"\D", "", v) for v in details
    } | {g for v in details for g in re.findall(r"\d+", v)}  # "39" in "+39 3XX..."
    invented = sorted({n for t in turns for n in re.findall(r"\d{3,}", t) if n not in allowed and norm(n) not in allowed})
    words = [len(t.split()) for t in turns] or [0]
    lat = stats.get("llm_secs") or [0]
    dtmf_ok = True
    if sc.id.startswith("isp"):
        dtmf_ok = "send_dtmf" in stats.get("tools", [])
    passed = slot_ok and ref_ok and disclosed and not invented and dtmf_ok
    return {
        "pass": passed,
        "booked": b.get("start", "")[:16] or None,
        "slot_ok": slot_ok,
        "ref_ok": ref_ok,
        "disclosed": disclosed,
        "dtmf_ok": dtmf_ok,
        "quiet_on_ivr_hold": quiet,
        "ended_by_model": session.outcome is not None and not stats.get("auto_end"),
        "narration_removed": stats.get("narration_removed", 0),
        "invented_numbers": invented,
        "words_avg": round(statistics.mean(words), 1),
        "words_max": max(words),
        "llm_calls": len(lat),
        "llm_median_s": round(statistics.median(lat), 2),
        "llm_p90_s": round(sorted(lat)[int(0.9 * (len(lat) - 1))], 2),
    }


def run_case(cfg: Config, client: OpenAI, stem: str, run: int, out_dir: Path) -> dict:
    script, expected, ref, human_idx, quiet_idx = CASES[stem]
    sc = Scenario.from_file(ROOT / "scenarios" / f"{stem}.toml")
    lines = [line.strip() for line in (ROOT / "scenarios" / script).read_text(encoding="utf-8").splitlines() if line.strip()]
    case_dir = out_dir / f"{stem}-{run}"
    case_dir.mkdir(parents=True, exist_ok=True)
    cal_file = case_dir / "calendar.json"
    shutil.copy(ROOT / "data" / "mock_calendar.seed.json", cal_file)
    run_cfg = replace(cfg, calendar_file=cal_file, logs_dir=case_dir)
    session = CallSession(run_cfg, sc, MockCalendar(cal_file), session_id="call")
    toolbox = ToolBox(session)
    queue = list(lines)
    try:
        stats = converse(run_cfg, sc, session, toolbox, client, lambda: queue.pop(0) if queue else None, echo=False)
    except Exception as e:  # a model that breaks tool calling shouldn't stop the whole eval
        session.finish()
        return {"pass": False, "error": f"{type(e).__name__}: {e}"[:200]}
    session.finish()
    return score(sc, lines, stats, session, expected, ref, human_idx, quiet_idx)


def mark(ok: bool) -> str:
    return "\033[32m✓\033[0m" if ok else "\033[31m✗\033[0m"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", required=True, help="comma-separated Ollama model names (see `ollama list`)")
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--provider", help="ollama (default) | anthropic | openai | openrouter | custom")
    ap.add_argument("--only", default="", help="only scenario stems starting with this prefix")
    args = ap.parse_args()

    base_cfg = Config.load()
    clock.use_practice()  # the scripted calls are written for the practice week, whatever .env says
    models = [m.strip() for m in args.models.split(",") if m.strip()]
    stems = [s for s in CASES if s.startswith(args.only)]
    out_root = ROOT / "logs" / f"eval-{datetime.now():%Y%m%d-%H%M%S}"
    base_cfg = base_cfg.with_llm(args.provider)
    client = base_cfg.client()
    results: dict = {}

    prev = None
    for model in models:
        cfg = base_cfg.with_llm(model=model)
        if prev and cfg.is_local:
            unload(cfg, prev)
        print(f"\n\033[1m{model}\033[0m  loading...", end="", flush=True)
        try:
            load_s = warm_up(client, cfg)
        except Exception as e:
            print(f" failed: {e}")
            results[model] = {"error": str(e)[:200]}
            continue
        print(f" {load_s:.1f}s", end="", flush=True)
        try:
            ttft = ttft_probe(client, cfg)
        except Exception as e:
            ttft = {"cold_s": float("nan"), "warm_s": float("nan"), "error": str(e)[:120]}
        print(f"   first word: {ttft['cold_s']}s cold, {ttft['warm_s']}s warm")
        results[model] = {"load_s": round(load_s, 1), "ttft": ttft, "cases": {}}
        for stem in stems:
            for run in range(1, args.runs + 1):
                r = run_case(cfg, client, stem, run, out_root / model.replace(":", "_").replace("/", "_"))
                results[model]["cases"][f"{stem}#{run}"] = r
                if "error" in r:
                    print(f"  {stem:<14} {mark(False)} error: {r['error']}")
                    continue
                print(
                    f"  {stem:<14} {mark(r['pass'])}  booked {r['booked'] or '-':<16} "
                    f"slot {mark(r['slot_ok'])} ref {mark(r['ref_ok'])} AI {mark(r['disclosed'])} "
                    f"hangup {mark(r['ended_by_model'])} quiet {mark(r['quiet_on_ivr_hold'])} narr {r['narration_removed']} "
                    f"invented {r['invented_numbers'] or '-'}  words {r['words_avg']}/{r['words_max']}  "
                    f"llm {r['llm_median_s']}s p90 {r['llm_p90_s']}s"
                )
        prev = model

    print("\n\033[1mSummary\033[0m")
    print(f"  {'model':<28} {'pass':>6} {'1st word':>9} {'full reply':>11} {'p90':>6} {'words/turn':>11} {'load':>6}")
    for model, res in results.items():
        cases = [c for c in res.get("cases", {}).values() if "error" not in c]
        n = len(res.get("cases", {}))
        if not n:
            print(f"  {model:<28} {'error':>6}")
            continue
        passed = sum(c["pass"] for c in res["cases"].values())
        med = statistics.median([c["llm_median_s"] for c in cases]) if cases else 0
        p90 = max([c["llm_p90_s"] for c in cases]) if cases else 0
        words = statistics.mean([c["words_avg"] for c in cases]) if cases else 0
        ttft = res.get("ttft", {}).get("warm_s", float("nan"))
        print(f"  {model:<28} {passed:>3}/{n:<2} {ttft:>8.2f}s {med:>10.2f}s {p90:>5.1f}s {words:>11.1f} {res['load_s']:>5.0f}s")
    out_root.mkdir(parents=True, exist_ok=True)
    (out_root / "results.json").write_text(json.dumps(results, indent=2, ensure_ascii=False))
    print(f"\nDetails: {out_root}/results.json  (transcripts in the per-model folders)")
    print("Rough guide for live calls: '1st word' under ~0.7 s (plus ~0.5 s speech recognition and ~0.2 s voice)")
    print("keeps the reply gap near 1.5 s; words/turn under ~25 keeps it conversational.")


if __name__ == "__main__":
    main()
