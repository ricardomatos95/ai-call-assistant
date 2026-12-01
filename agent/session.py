"""One call (in phase 1: one role-play) and everything logged about it.

Writes to logs/<session_id>/:
  transcript.jsonl  one line per turn / tool event, with timestamps (ms since start)
  summary.json      outcome, booking, latency stats
The same records become rows in the `turns` / `tool_events` / `calls` tables later.
"""

from __future__ import annotations

import json
import os
import statistics
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from .calendar_mock import BaseCalendar
from .config import Config
from .scenario import Scenario


@dataclass
class CallSession:
    config: Config
    scenario: Scenario
    calendar: BaseCalendar
    # The UI passes CALLAGENT_SESSION_ID so it knows which logs/<id>/ folder to follow live.
    session_id: str = field(
        default_factory=lambda: os.getenv("CALLAGENT_SESSION_ID") or datetime.now().strftime("%Y%m%d-%H%M%S")
    )
    started_monotonic: float = field(default_factory=time.monotonic)
    outcome: str | None = None
    summary: str | None = None
    booking: dict | None = None
    escalation: str | None = None
    latencies: list[float] = field(default_factory=list)
    callee_lines: list[str] = field(default_factory=list)
    _seq: int = 0

    @property
    def dir(self) -> Path:
        d = self.config.logs_dir / self.session_id
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _t_ms(self) -> int:
        return int((time.monotonic() - self.started_monotonic) * 1000)

    def log(self, kind: str, **data) -> None:
        """kind: 'turn' | 'tool' | 'system' | 'latency'."""
        self._seq += 1
        rec = {"seq": self._seq, "t_ms": self._t_ms(), "kind": kind, **data}
        with (self.dir / "transcript.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")

    def log_turn(self, speaker: str, text: str, interrupted: bool = False) -> None:
        """speaker: 'agent' (our bot) or 'callee' (the business; you, in role-play)."""
        if text and text.strip():
            self.log("turn", speaker=speaker, text=text.strip(), interrupted=interrupted)
            if speaker == "callee":
                self.callee_lines.append(text.strip())

    def record_latency(self, seconds: float) -> None:
        self.latencies.append(seconds)
        self.log("latency", seconds=round(seconds, 3))

    def finish(self) -> Path:
        lat = self.latencies
        out = {
            "session_id": self.session_id,
            "scenario": asdict(self.scenario),
            "outcome": self.outcome or "unfinished",
            "summary": self.summary,
            "booking": self.booking,
            "escalation": self.escalation,
            "duration_s": round(self._t_ms() / 1000, 1),
            "latency_s": {
                "turns": len(lat),
                "median": round(statistics.median(lat), 3) if lat else None,
                "p90": round(sorted(lat)[int(0.9 * (len(lat) - 1))], 3) if lat else None,
                "max": round(max(lat), 3) if lat else None,
            },
        }
        path = self.dir / "summary.json"
        path.write_text(json.dumps(out, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
        return path
