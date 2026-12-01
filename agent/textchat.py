"""Text-only role-play: same prompt, same tools, no audio. Fast way to iterate on behaviour.

    python -m agent.textchat scenarios/dentist.toml                 # you type as the business
    python -m agent.textchat scenarios/dentist.toml --script s.txt   # replay scripted callee lines

Talks to Ollama's OpenAI-compatible endpoint (the `openai` package ships with pipecat).
"""

from __future__ import annotations

import argparse
from dataclasses import replace
import json
import re
import time
from collections.abc import Callable
from pathlib import Path

from openai import OpenAI

from . import calendars
from .calendar_google import GoogleNotConnected
from .config import Config
from .dates import fix_weekdays
from .prompts import build_system_prompt, opening_line
from .scenario import Scenario
from .session import CallSession
from .speech import HOLD_ACK, is_farewell, is_hold_request, is_ivr, is_still_holding, strip_narration
from .tools import TOOL_SPECS, ToolBox

SILENT_AFTER = {"send_dtmf", "end_call"}


def openai_tools() -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t["description"],
                "parameters": {"type": "object", "properties": t["properties"], "required": t["required"]},
            },
        }
        for t in TOOL_SPECS
    ]


def agent_turn(
    client: OpenAI,
    cfg: Config,
    messages: list[dict],
    toolbox: ToolBox,
    max_hops: int = 6,
    stats: dict | None = None,
    echo: bool = True,
) -> str:
    """Run the LLM until it produces speech (or goes silent after a tool). Returns spoken text."""
    stats = stats if stats is not None else {}
    spoken: list[str] = []
    for _ in range(max_hops):
        t0 = time.perf_counter()
        resp = client.chat.completions.create(messages=messages, tools=openai_tools(), **cfg.chat_kwargs())
        stats.setdefault("llm_secs", []).append(time.perf_counter() - t0)
        msg = resp.choices[0].message
        entry: dict = {"role": "assistant", "content": msg.content or ""}
        if msg.tool_calls:
            entry["tool_calls"] = [tc.model_dump() for tc in msg.tool_calls]
        messages.append(entry)
        raw = re.sub(r"<think>.*?</think>", "", msg.content or "", flags=re.S).strip()
        text = fix_weekdays(strip_narration(raw, toolbox.sc.language), toolbox.sc.language, toolbox.sc.window_start)
        if text != raw:
            stats["narration_removed"] = stats.get("narration_removed", 0) + 1
        if text:
            spoken.append(text)
        if not msg.tool_calls:
            break
        silent = False
        for tc in msg.tool_calls:
            try:
                args = json.loads(tc.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {}
            result = toolbox.call(tc.function.name, args)
            stats.setdefault("tools", []).append(tc.function.name)
            if echo:
                print(f"  \033[90m[tool] {tc.function.name}({args}) -> {result}\033[0m")
            messages.append({"role": "tool", "tool_call_id": tc.id, "content": json.dumps(result, ensure_ascii=False)})
            silent |= tc.function.name in SILENT_AFTER
        if silent:
            break
    return " ".join(spoken)


def converse(
    cfg: Config,
    sc: Scenario,
    session: CallSession,
    toolbox: ToolBox,
    client: OpenAI,
    next_line: Callable[[], str | None],
    echo: bool = True,
) -> dict:
    """Drive one call. next_line() returns the callee's next line, or None/'' to stop. Returns stats."""
    messages: list[dict] = [{"role": "system", "content": build_system_prompt(cfg, sc)}]
    stats: dict = {"agent_turns": []}
    pending_end = False  # model said goodbye after a result but didn't call end_call
    opener = opening_line(cfg, replace(sc, opening=toolbox.checked_opening(sc.opening)))
    try:
        while not toolbox.ended:
            callee = next_line()
            if not callee:
                break
            session.log_turn("callee", callee)
            if pending_end:
                break  # they answered our goodbye: hang up
            messages.append({"role": "user", "content": callee})
            if opener and not is_ivr(callee, sc.language) and not is_hold_request(callee, sc.language):
                said, opener = opener, ""  # first words to a person: written in code, not by the model
                toolbox.note_agent(said)
                messages.append({"role": "assistant", "content": said})
                stats["agent_turns"].append(said)
                session.log_turn("agent", said)
                if echo:
                    print(f"\033[33mAGENT:\033[0m {said}")
                continue
            if is_hold_request(callee, sc.language):
                # Code, not the model: acknowledge once, then wait silently for them to come back.
                already = bool(stats["agent_turns"]) and stats["agent_turns"][-1] in (HOLD_ACK[sc.language], "")
                said = "" if already else HOLD_ACK[sc.language]
                if said:
                    messages.append({"role": "assistant", "content": said})
                stats["agent_turns"].append(said)
                stats["holds"] = stats.get("holds", 0) + 1
                if said:
                    session.log_turn("agent", said)
                    if echo:
                        print(f"\033[33mAGENT:\033[0m {said}")
                continue
            recent = stats["agent_turns"][-2:]
            on_hold = bool(recent) and recent[-1] in (HOLD_ACK[sc.language], "")
            if on_hold and recent.count("") < 2 and is_still_holding(callee, sc.language):
                stats["agent_turns"].append("")  # still checking ("let me look at the screen..."): stay quiet
                stats["holds"] = stats.get("holds", 0) + 1
                continue
            note = toolbox.precheck(callee)
            if note:
                messages[-1]["content"] = f"{callee}\n{note}"
                stats["prechecks"] = stats.get("prechecks", 0) + 1
                if echo:
                    print(f"  \033[90m{note}\033[0m")
            said = agent_turn(client, cfg, messages, toolbox, stats=stats, echo=echo)
            if toolbox.maybe_auto_book(callee):
                stats["auto_book"] = True
                if echo:
                    print("  \033[90m[auto-booked the slot the business confirmed]\033[0m")
            stats["agent_turns"].append(said)
            if said:
                toolbox.note_agent(said)
                session.log_turn("agent", said)
                if echo:
                    print(f"\033[33mAGENT:\033[0m {said}")
            if not toolbox.ended and toolbox.has_result() and is_farewell(said, sc.language):
                pending_end = True
    except (KeyboardInterrupt, EOFError):
        pass
    stats["auto_end"] = False
    if not toolbox.ended and toolbox.has_result():
        toolbox.auto_end()
        stats["auto_end"] = True
        if echo:
            print("  \033[90m[auto hang-up: the model said goodbye without calling end_call]\033[0m")
    return stats


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("scenario")
    ap.add_argument("--script", help="text file, one callee line per line")
    ap.add_argument("--reset", action="store_true", help="reset the mock calendar to the seed first")
    ap.add_argument("--provider", help="ollama (default) | anthropic | openai | openrouter | custom")
    ap.add_argument("--model", help="model name for that provider")
    ap.add_argument("--calendar", choices=calendars.BACKENDS, help="mock (practice) | google (your real calendar)")
    args = ap.parse_args()

    cfg = Config.load()
    try:
        sc, cal = calendars.prepare(cfg, args.scenario, args.calendar, reset=args.reset)
    except GoogleNotConnected as e:
        raise SystemExit(str(e))
    session = CallSession(cfg, sc, cal)
    session.log("system", event="start", scenario=sc.id, calendar=calendars.describe(cal))
    toolbox = ToolBox(session)
    cfg = cfg.with_llm(args.provider, args.model)
    client = cfg.client()

    lines = Path(args.script).read_text(encoding="utf-8").splitlines() if args.script else None

    def next_line() -> str | None:
        if lines is not None:
            if not lines:
                return None
            line = lines.pop(0).strip()
            print(f"\033[36mCALLEE:\033[0m {line}")
            return line
        return input("\033[36mCALLEE:\033[0m ").strip()

    print(f"=== Text role-play: you are '{sc.business_name}' | brain: {cfg.llm_provider}/{cfg.llm_model} | "
          f"calendar: {calendars.describe(cal)}. Empty line or Ctrl+C to stop. ===")
    converse(cfg, sc, session, toolbox, client, next_line)
    path = session.finish()
    print(f"\nOutcome: {session.outcome or 'unfinished'} | {session.summary or ''}\nLogs: {path.parent}")


if __name__ == "__main__":
    main()
