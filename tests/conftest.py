import json
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from agent.calendar_mock import MockCalendar
from agent.config import Config
from agent.scenario import Scenario
from agent.session import CallSession
from agent.tools import ToolBox

TZ = ZoneInfo("Europe/Lisbon")
ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("OWNER_NAME", "Alex Rossi")
    c = Config.load()
    return Config(**{**c.__dict__, "logs_dir": tmp_path / "logs", "calendar_file": tmp_path / "cal.json"})


@pytest.fixture
def dentist():
    return Scenario.from_file(ROOT / "scenarios" / "dentist.toml")


@pytest.fixture
def box(cfg, dentist, tmp_path):
    seed = json.loads((ROOT / "data" / "mock_calendar.seed.json").read_text())
    (tmp_path / "cal.json").write_text(json.dumps(seed))
    cal = MockCalendar(cfg.calendar_file, "Europe/Lisbon")
    return ToolBox(CallSession(cfg, dentist, cal))


@pytest.fixture(autouse=True)
def _practice_clock(monkeypatch):
    """Every test starts on the default practice clock (no leaks from use_real())."""
    from agent import clock

    monkeypatch.delenv("PRACTICE_NOW", raising=False)
    clock.reset()
    yield
    clock.reset()
