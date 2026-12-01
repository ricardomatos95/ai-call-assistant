"""The app's server: .env round-trips keep comments, secrets are masked, sessions are listed."""
import json

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

import ui.server as srv  # noqa: E402


@pytest.fixture
def client(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text('# comment kept\nOWNER_NAME="Alex Rossi"\nANTHROPIC_API_KEY=sk-ant-secret1234\n# TTS_PROVIDER=pocket\n')
    monkeypatch.setattr(srv, "ENV", env)
    monkeypatch.setattr(srv, "LOGS", tmp_path / "logs")
    return TestClient(srv.app), env


def test_settings_mask_and_roundtrip(client):
    c, env = client
    s = c.get("/api/settings").json()
    assert s["values"]["OWNER_NAME"] == "Alex Rossi"
    assert s["values"]["ANTHROPIC_API_KEY"].endswith("1234") and "secret" not in s["values"]["ANTHROPIC_API_KEY"]
    r = c.put("/api/settings", json={"ANTHROPIC_API_KEY": s["values"]["ANTHROPIC_API_KEY"],
                                     "TTS_PROVIDER": "elevenlabs", "OWNER_NAME": "Alex R", "NOT_A_FIELD": "x"}).json()
    assert r["saved"] == ["OWNER_NAME", "TTS_PROVIDER"]  # masked key untouched, unknown key ignored
    text = env.read_text()
    assert "# comment kept" in text and "sk-ant-secret1234" in text
    assert 'OWNER_NAME="Alex R"' in text and "TTS_PROVIDER=elevenlabs" in text and "NOT_A_FIELD" not in text


def test_sessions_listing(client, tmp_path):
    c, _ = client
    d = tmp_path / "logs" / "20261117-101010"
    d.mkdir(parents=True)
    (d / "transcript.jsonl").write_text(json.dumps({"seq": 1, "kind": "turn", "speaker": "callee", "text": "Ciao"}) + "\n")
    (d / "summary.json").write_text(json.dumps({"outcome": "booked", "scenario": {"business_name": "Trattoria", "language": "it"},
                                                "booking": {"start": "2026-11-14T21:00"}, "latency_s": {"median": 1.1}}))
    (tmp_path / "logs" / "eval-20261117-000000").mkdir()
    lst = c.get("/api/sessions").json()["sessions"]
    assert [s["id"] for s in lst] == ["20261117-101010"] and lst[0]["outcome"] == "booked"
    detail = c.get("/api/sessions/20261117-101010").json()
    assert detail["records"][0]["text"] == "Ciao"
    assert c.get("/api/sessions/..%2F..%2Fetc").status_code == 404


def test_run_validates_scenario(client):
    c, _ = client
    assert c.post("/api/run", json={"scenario": "nope.toml"}).status_code == 400


def test_save_does_not_write_blank_defaults(client):
    c, env = client
    r = c.put("/api/settings", json={"LLM_PROVIDER": "", "ELEVENLABS_MODEL": "", "PRACTICE_NOW": "",
                                     "OWNER_NAME": "Alex Rossi"}).json()
    assert r["saved"] == []  # nothing changed, and no empty KEY= lines added
    text = env.read_text()
    assert "LLM_PROVIDER" not in text and "ELEVENLABS_MODEL" not in text and "PRACTICE_NOW" not in text


def test_calendar_sources_and_google_status(client, monkeypatch):
    c, _ = client
    assert c.get("/api/calendar").json()["source"] == "mock"

    async def fake_gcal(*args, timeout=30):
        assert args[0] == "status"
        return 0, json.dumps({"connected": True, "upcoming": [{"start": "2026-11-18T10:00:00+01:00",
                                                                "end": "2026-11-18T11:00:00+01:00", "title": "Work"}],
                              "write": False, "calendars": []})

    monkeypatch.setattr(srv, "_gcal", fake_gcal)
    srv._gstatus.update(at=0.0, data=None)
    g = c.get("/api/calendar?source=google").json()
    assert g["connected"] and g["events"][0]["title"] == "Work" and g["write"] is False
    opts = c.get("/api/options").json()
    live = [s for s in opts["scenarios"] if s["stem"] == "live_it_dentista"][0]
    assert live["relative"] and live["calendar"] is None and live["window"] == ["+1", "+14"]
    assert [s for s in opts["scenarios"] if s["stem"] == "dentist"][0]["calendar"] == "mock"
