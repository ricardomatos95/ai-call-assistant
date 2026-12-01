import json
from datetime import datetime

import pytest

from agent.config import Config  # noqa: F401
from agent.prompts import build_system_prompt
from agent.scenario import Scenario
from agent.tools import TOOL_SPECS
from tests.conftest import ROOT, TZ


def test_all_scenarios_load():
    for p in (ROOT / "scenarios").glob("*.toml"):
        sc = Scenario.from_file(p)
        assert sc.business_name and sc.goal


def test_specs_match_toolbox_methods(box):
    for spec in TOOL_SPECS:
        assert callable(getattr(box, spec["name"]))
        assert set(spec["required"]) <= set(spec["properties"])


def test_free_windows_respect_busy_and_hours(box):
    free = box.check_calendar("2026-11-09", "2026-11-13")["owner_is_free"]
    assert "2026-11-11" not in free  # busy all day
    assert "2026-11-09" not in free  # only 30 min left, 45 needed
    assert free["2026-11-10"] == ["13:00-16:00", "17:00-18:00"]
    assert free["2026-11-12"] == ["09:00-14:00", "16:30-18:00"]


def test_check_calendar_clamps_to_scenario_window(box):
    free = box.check_calendar("2026-11-01", "2026-11-30")["owner_is_free"]
    assert min(free) >= "2026-11-09" and max(free) <= "2026-11-20"


def test_check_slot_rules(box):
    assert box.check_slot("2026-11-12T17:00")["ok"] is True
    assert box.check_slot("2026-11-10T17:30")["ok"] is False  # would end 18:15 > 18h
    assert box.check_slot("2026-11-11T10:00")["ok"] is False  # busy
    assert box.check_slot("2026-11-14T10:00")["ok"] is False  # Saturday
    assert box.check_slot("2026-11-25T10:00")["ok"] is False  # after window


def test_book_requires_confirmation_and_is_single(box):
    r = box.call("book_event", {"start": "2026-11-12T17:00", "confirmed_by_callee": False})
    assert r["ok"] is False and box.s.booking is None
    box.s.log_turn("callee", "Fica marcado. A referência é M452.")
    r = box.call("book_event", {"start": "2026-11-12T17:00", "confirmed_by_callee": True, "confirmation_reference": "M452"})
    assert r["ok"] is True and box.s.booking["confirmation_reference"] == "M452"
    r = box.call("book_event", {"start": "2026-11-10T13:00", "confirmed_by_callee": True})
    assert r["ok"] is False  # one booking per call
    saved = json.loads(box.cal.path.read_text())
    assert any(e.get("created_by") == "callagent" for e in saved)


def test_book_rejects_bad_slot(box):
    r = box.call("book_event", {"start": "2026-11-11T10:00", "confirmed_by_callee": True})
    assert r["ok"] is False and "does not work" in r["error"]


def test_end_call_booked_without_booking_is_downgraded(box):
    box.call("end_call", {"outcome": "booked", "summary": "marcado"})
    assert box.s.outcome == "other" and box.ended


def test_unknown_tool_and_bad_args_are_logged_not_raised(box):
    assert box.call("pay_bill", {})["ok"] is False
    assert box.call("check_slot", {"wrong": 1})["ok"] is False
    lines = (box.s.dir / "transcript.jsonl").read_text().splitlines()
    assert len(lines) == 2 and json.loads(lines[0])["kind"] == "tool"


def test_dtmf_filters_digits(box):
    assert box.send_dtmf("prima 2#")["sent"] == "2#"


def test_session_summary(box):
    box.s.record_latency(0.9)
    box.s.record_latency(1.4)
    box.s.log_turn("callee", "Bom dia")
    data = json.loads(box.s.finish().read_text())
    assert data["latency_s"]["turns"] == 2 and data["outcome"] == "unfinished"


def test_prompt_contains_disclosure_and_limits(cfg, dentist):
    p = build_system_prompt(cfg, dentist, now=datetime(2026, 11, 5, 10, 0, tzinfo=TZ))
    assert "assistente automático a ligar em nome de Alex Rossi" in p
    assert "quinta-feira, 2026-11-05" in p
    assert "pagamento" in p and "send_dtmf" in p
    assert "telefone" in p


def test_support_prompt_asks_for_ticket(cfg):
    sc = Scenario.from_file(ROOT / "scenarios" / "isp.toml")
    p = build_system_prompt(cfg, sc)
    assert "ticket" in p and "123456789" in p and not sc.needs_calendar()


def test_italian_prompt(cfg):
    sc = Scenario.from_file(ROOT / "scenarios" / "it_dentista.toml")
    p = build_system_prompt(cfg, sc, now=datetime(2026, 11, 5, 10, 0, tzinfo=TZ))
    assert sc.language == "it"
    assert "assistente automatico e chiamo per conto di Alex Rossi" in p
    assert "giovedì, 2026-11-05" in p
    assert "solo giorni feriali" in p and "send_dtmf" in p
    assert "Português" not in p and "Dados que" not in p


def test_every_scenario_language_has_prompt(cfg):
    for path in (ROOT / "scenarios").glob("*.toml"):
        sc = Scenario.from_file(path)
        assert build_system_prompt(cfg, sc)


def test_unsupported_language_fails_fast(tmp_path):
    f = tmp_path / "x.toml"
    f.write_text('id="x"\nlanguage="fr"\ntask_type="appointment"\nbusiness_name="b"\ngoal="g"\n')
    with pytest.raises(ValueError, match="unsupported language"):
        Scenario.from_file(f)


def test_resolve_voice(tmp_path, monkeypatch):
    from agent import languages

    monkeypatch.delenv("VOICE_PATH", raising=False)
    monkeypatch.delenv("VOICE_PATH_IT", raising=False)
    monkeypatch.delenv("POCKET_MODEL_IT", raising=False)
    it = languages.get("it")
    # missing clone -> built-in voice + base model
    monkeypatch.setattr(languages, "ROOT", tmp_path)
    assert languages.resolve_voice(it) == ("giovanni", "italian")
    # clone present, no sidecar -> base model
    (tmp_path / "voices").mkdir()
    clone = tmp_path / "voices" / "my_voice_it.safetensors"
    clone.write_bytes(b"x")
    assert languages.resolve_voice(it) == (str(clone), "italian")
    # sidecar from export_voice.py wins
    clone.with_suffix(".json").write_text('{"language": "italian_24l"}')
    assert languages.resolve_voice(it) == (str(clone), "italian_24l")
    # explicit built-in override
    assert languages.resolve_voice(it, "giovanni")[0] == "giovanni"


def test_business_timezone_conversion(cfg, tmp_path):
    """Italian business speaks Rome time; the calendar (seed) is Lisbon time, one hour behind."""
    from agent.calendar_mock import MockCalendar
    from agent.session import CallSession
    from agent.tools import ToolBox

    seed = json.loads((ROOT / "data" / "mock_calendar.seed.json").read_text())
    (tmp_path / "cal.json").write_text(json.dumps(seed))
    sc = Scenario.from_file(ROOT / "scenarios" / "it_dentista.toml")
    tb = ToolBox(CallSession(cfg, sc, MockCalendar(cfg.calendar_file, "Europe/Lisbon")))
    # Lisbon meeting 14:00-16:30 on the 12th == 15:00-17:30 Rome
    assert tb.check_calendar("2026-11-12", "2026-11-12")["owner_is_free"]["2026-11-12"] == ["09:00-15:00"]
    r = tb.check_slot("2026-11-12T17:00")
    assert r["ok"] is False and "15:00-17:30" in r["_reason"] and r["free_that_day"] == ["09:00-15:00"]
    assert tb.check_slot("2026-11-12T11:00")["ok"] is True
    ok = tb.call("book_event", {"start": "2026-11-12T11:00", "confirmed_by_callee": True})
    assert ok["ok"] and ok["reference"] is None and "never invent" in ok["say"]
    assert tb.s.booking["start"].endswith("+01:00")  # stored with Rome offset = 10:00 Lisbon

    sc2 = Scenario.from_file(ROOT / "scenarios" / "it_ristorante.toml")
    (tmp_path / "cal.json").write_text(json.dumps(seed))
    tb2 = ToolBox(CallSession(cfg, sc2, MockCalendar(cfg.calendar_file, "Europe/Lisbon")))
    assert "too late" in tb2.check_slot("2026-11-13T21:30")["_reason"]  # 2 h dinner ends 23:30
    assert "busy" in tb2.check_slot("2026-11-13T20:00")["_reason"]  # Lisbon 19-20 call == 20-21 Rome
    assert tb2.check_slot("2026-11-14T20:30")["ok"] is True


def test_prompts_forbid_narration_and_invented_refs(cfg):
    for f in ("dentist.toml", "it_dentista.toml"):
        p = build_system_prompt(cfg, Scenario.from_file(ROOT / "scenarios" / f))
        assert ("Nunca inventes números" in p) or ("Non inventare mai codici" in p)


def test_reason_hidden_from_llm_but_logged(box):
    r = box.call("check_slot", {"start": "2026-11-11T10:00"})
    assert r["ok"] is False and "_reason" not in r and "reason" not in r
    log = json.loads((box.s.dir / "transcript.jsonl").read_text().splitlines()[-1])
    assert "busy" in log["result"]["_reason"]


def test_day_table_weekdays(cfg):
    from datetime import date

    from agent.languages import get
    from agent.prompts import day_table

    sc = Scenario.from_file(ROOT / "scenarios" / "it_dentista.toml")
    rows = day_table(sc, get("it"), date(2026, 11, 5))
    assert rows[0] == "lunedì 9 novembre (2026-11-09)"
    assert rows[4] == "venerdì 13 novembre (2026-11-13)"
    assert rows[5].endswith("✗")  # Saturday excluded (no weekends)


def test_strip_narration_and_farewell():
    from agent.speech import is_farewell, strip_narration

    s = strip_narration("Grazie per la proposta. Verifico la disponibilità per giovedì. Perfetto, va bene.", "it")
    assert s == "Grazie per la proposta. Perfetto, va bene."
    assert strip_narration("Grazie. Procedo con la prenotazione. Il codice è B71.", "it") == "Grazie. Il codice è B71."
    assert strip_narration("Obrigado. Vou verificar a disponibilidade. Pode ser às dez.", "pt") == "Obrigado. Pode ser às dez."
    assert "calendário" not in strip_narration("Fica registado no calendário do Alex. Obrigado!", "pt")
    assert is_farewell("Grazie, arrivederci!", "it") and is_farewell("Obrigado, boa tarde.", "pt")
    assert not is_farewell("Per sabato alle otto?", "it")


def test_auto_end(box):
    box.s.log_turn("callee", "Referência M quatro cinco dois.")
    box.call("book_event", {"start": "2026-11-12T17:00", "confirmed_by_callee": True, "confirmation_reference": "M452"})
    box.auto_end()
    assert box.ended and box.s.outcome == "booked" and "M452" in box.s.summary


def test_strip_stage_directions():
    from agent.speech import strip_narration

    assert strip_narration("*espera em silêncio*", "pt") == ""
    assert strip_narration("Certo. [pausa] Pode ser às dez.", "pt") == "Certo. Pode ser às dez."


def test_fix_weekdays():
    from datetime import date

    from agent.dates import fix_weekdays

    ws = date(2026, 11, 9)
    assert fix_weekdays("Martedì undici novembre, alle nove e mezza?", "it", ws) == "Mercoledì undici novembre, alle nove e mezza?"
    assert fix_weekdays("giovedì dodici alle undici", "it", ws) == "giovedì dodici alle undici"
    assert fix_weekdays("venerdì 9", "it", ws) == "lunedì 9"
    assert fix_weekdays("Terça-feira, dia doze de novembro", "pt", ws) == "Quinta-feira, dia doze de novembro"
    assert fix_weekdays("na sexta dia nove", "pt", ws) == "na segunda dia nove"
    assert fix_weekdays("sábado, dia vinte e um de novembro", "pt", ws) == "sábado, dia vinte e um de novembro"


def test_reference_must_be_heard(box):
    box.s.log_turn("callee", "Fica marcado, quinta-feira dia doze às cinco. A referência é a M quatro cinco dois.")
    r = box.call("book_event", {"start": "2026-11-12T17:00", "confirmed_by_callee": True, "confirmation_reference": "M quatro cinco dois"})
    assert r["reference"] == "M452" and "reference_note" not in r


def test_invented_reference_dropped(box):
    box.s.log_turn("callee", "Perfetto, sabato alle otto e mezza, a suo nome.")
    r = box.call("book_event", {"start": "2026-11-12T17:00", "confirmed_by_callee": True, "confirmation_reference": "REF12345"})
    assert r["reference"] is None and "not saved" in r["reference_note"]
    assert box.s.booking["confirmation_reference"] == ""


def test_parenthetical_stage_direction():
    from agent.speech import strip_narration

    assert strip_narration("(quietly waiting)", "pt") == ""


def test_auto_book_after_confirmation(box):
    assert box.check_slot("2026-11-12T17:00")["ok"]
    assert box.maybe_auto_book("Mais alguma coisa?") is False
    assert box.maybe_auto_book("Pode ser, mas às seis?") is False
    assert box.maybe_auto_book("Combinado, fica marcado para quinta às cinco.") is True
    assert box.s.booking["start"].startswith("2026-11-12T17:00")
    assert box.maybe_auto_book("Combinado.") is False  # only once


def test_no_time_that_day_hint(box):
    r = box.check_slot("2026-11-11T10:00")  # busy all day
    assert r["free_that_day"] == [] and "NO free time" in r["say"]


def test_hold_requests():
    from agent.speech import is_hold_request

    assert is_hold_request("Ok, un secondo, lasciami vedere il calendario", "it")
    assert is_hold_request("Ok, un secondo sto a vedere.", "it")
    assert is_hold_request("Só um momento, por favor.", "pt")
    assert not is_hold_request("Un attimo: venerdì alle nove va bene?", "it")  # an offer, answer it
    assert not is_hold_request("Venerdì siamo pieni.", "it")


def test_textchat_hold_is_acknowledged_once(cfg, box):
    from types import SimpleNamespace as NS

    from agent.textchat import converse

    lines = ["Bom dia.", "Um momento, vou ver.", "Só um segundo, estou a ver."]
    calls = []

    class Client:
        chat = NS(completions=NS(create=lambda **kw: calls.append(1) or NS(
            choices=[NS(message=NS(content="Sono un assistente automatico.", tool_calls=None))])))

    stats = converse(cfg, box.sc, box.s, box, Client(), lambda: lines.pop(0) if lines else None, echo=False)
    assert len(calls) == 0  # opening written in code, holds handled in code: the model never ran
    assert "assistente automático" in stats["agent_turns"][0] and "higiene oral" in stats["agent_turns"][0]
    assert stats["agent_turns"][1:] == ["Claro, eu aguardo.", ""]


def test_reservation_start_window_and_evening_times(cfg, tmp_path):
    from agent.calendar_mock import MockCalendar
    from agent.session import CallSession
    from agent.tools import ToolBox

    seed = json.loads((ROOT / "data" / "mock_calendar.seed.json").read_text())
    (tmp_path / "cal.json").write_text(json.dumps(seed))
    sc = Scenario.from_file(ROOT / "scenarios" / "it_ristorante.toml")
    tb = ToolBox(CallSession(cfg, sc, MockCalendar(tmp_path / "cal.json", "Europe/Lisbon")))
    assert sc.limit_start
    assert tb.check_calendar("2026-11-13", "2026-11-14")["owner_is_free"] == {
        "2026-11-13": ["21:00"], "2026-11-14": ["19:00-21:00"]}
    assert tb.check_slot("2026-11-13T21:00")["ok"]  # 2 h dinner may run past 21:00
    assert "too late" in tb.check_slot("2026-11-14T10:30")["_reason"]  # "dieci e mezza" = 22:30
    assert tb.check_slot("2026-11-14T08:30")["ok"]  # "otto e mezza" = 20:30


def test_opening_line_and_ivr():
    from datetime import datetime

    from agent.prompts import opening_line
    from agent.speech import is_ivr

    sc = Scenario.from_file(ROOT / "scenarios" / "it_ristorante.toml")
    line = opening_line(Config.load(), sc, now=datetime(2026, 11, 6, 19, 0))
    assert line.startswith("Buonasera. Sono un assistente automatico") and "venerdì tredici" in line
    assert is_ivr("Bem-vindo ao apoio ao cliente. Para avarias, prima 2.", "pt")
    assert not is_ivr("Trattoria Il Girasole, buonasera.", "it")


def test_timeparse():
    from datetime import date

    from agent.timeparse import find_proposals, find_times

    a, fri = date(2026, 11, 9), date(2026, 11, 13)
    assert find_times("ok, otto mezza non è possibile, ma dieci mezza, va bene per te?", "it") == [(8, 30), (10, 30)]
    assert find_times("Ok, sabato solo possiamo alle 10.30", "it") == [(10, 30)]
    assert find_times("un tavolo per due persone", "it") == []
    assert find_times("para duas pessoas", "pt") == []
    assert find_times("às 21h30 pode ser", "pt") == [(21, 30)]
    assert find_times("alle nove meno un quarto", "it") == [(8, 45)]
    p = find_proposals("ok, otto mezza, alle nove, va bene?", "it", a, date(2026, 11, 14))
    assert [x.iso() for x in p] == ["2026-11-14T08:30", "2026-11-14T09:00"]  # day from context
    p = find_proposals("E na quinta dia doze às dez da manhã?", "pt", a, None)
    assert p[0].iso() == "2026-11-12T10:00" and p[0].period == "am"
    assert find_proposals("Sabato alle nove", "it", a, fri)[0].day == date(2026, 11, 14)
    assert find_proposals("venerdì dieci e mezza", "it", a, None)[0].iso() == "2026-11-13T10:30"
    assert find_proposals("venerdì tredici alle nove", "it", a, None)[0].iso() == "2026-11-13T09:00"
    assert find_proposals("alle nove", "it", a, None) == []  # no day known: don't guess


def test_precheck_catches_the_saturday_nine(cfg, tmp_path):
    """The live call: restaurant offered Saturday 21:00 and the model refused without checking."""
    from agent.calendar_mock import MockCalendar
    from agent.session import CallSession
    from agent.tools import ToolBox

    seed = json.loads((ROOT / "data" / "mock_calendar.seed.json").read_text())
    (tmp_path / "cal.json").write_text(json.dumps(seed))
    sc = Scenario.from_file(ROOT / "scenarios" / "it_ristorante.toml")
    tb = ToolBox(CallSession(cfg, sc, MockCalendar(tmp_path / "cal.json", "Europe/Lisbon")))
    n1 = tb.precheck("ok, otto mezza non è possibile, ma venerdì dieci mezza, va bene per te?")
    assert "Friday 2026-11-13 22:30: does NOT work" in n1
    n2 = tb.precheck("Sabato, otto mezza, alle nove, va bene?")
    assert "Saturday 2026-11-14 20:30: WORKS" in n2 and "Saturday 2026-11-14 21:00: WORKS" in n2
    assert tb.pending_slot.startswith("2026-11-14T21:00")
    assert tb.precheck("Buonasera, Trattoria Il Girasole") is None


def test_english_support(cfg):
    from datetime import date

    from agent.speech import is_farewell, is_hold_request, strip_narration
    from agent.timeparse import find_proposals, find_times

    sc = Scenario.from_file(ROOT / "scenarios" / "en_restaurant.toml")
    assert sc.language == "en" and sc.tts == "elevenlabs" and sc.limit_start
    p = build_system_prompt(cfg, sc, now=datetime(2026, 11, 5, 10, 0, tzinfo=TZ))
    assert "automated assistant calling on behalf of Alex Rossi" in p and "Friday 13 November (2026-11-13)" in p
    assert find_times("a table for two", "en") == []
    assert find_times("half past eight or quarter to nine", "en") == [(8, 30), (8, 45)]
    assert find_times("we have 8pm", "en") == [(8, 0)]
    pr = find_proposals("What about Saturday the fourteenth at nine?", "en", date(2026, 11, 9), None)
    assert pr[0].iso() == "2026-11-14T09:00"
    assert is_hold_request("Let me just check, one moment.", "en")
    assert is_farewell("Thank you, have a lovely evening.", "en")
    assert strip_narration("Thanks. Let me check that for you. Saturday works.", "en") == "Thanks. Saturday works."


def test_english_precheck_and_reference(cfg, tmp_path):
    from agent.calendar_mock import MockCalendar
    from agent.session import CallSession
    from agent.tools import ToolBox

    seed = json.loads((ROOT / "data" / "mock_calendar.seed.json").read_text())
    (tmp_path / "cal.json").write_text(json.dumps(seed))
    sc = Scenario.from_file(ROOT / "scenarios" / "en_restaurant.toml")
    tb = ToolBox(CallSession(cfg, sc, MockCalendar(tmp_path / "cal.json", "Europe/Lisbon")))
    tb.note_day(sc.opening)
    assert "Friday 2026-11-13 21:30: does NOT work" in tb.precheck("Fully booked at half past eight. We could do half past nine?")
    assert "Saturday 2026-11-14 20:30: WORKS" in tb.precheck("What about Saturday at half past eight?")
    tb.s.log_turn("callee", "Lovely, booked. Your reference is G four two.")
    r = tb.call("book_event", {"start": "2026-11-14T20:30", "confirmed_by_callee": True, "confirmation_reference": "G42"})
    assert r["ok"] and r["reference"] == "G42"


def test_empty_env_values_mean_defaults(monkeypatch):
    from agent import clock
    from agent.config import Config

    for k in ("LLM_PROVIDER", "ELEVENLABS_MODEL", "VAD_STOP_SECS", "TTS_PROVIDER", "PRACTICE_NOW"):
        monkeypatch.setenv(k, "")
    cfg = Config.load()
    assert cfg.llm_provider == "ollama" and cfg.elevenlabs_model == "eleven_flash_v2_5"
    assert cfg.vad_stop_secs == 0.2 and cfg.tts_provider == "pocket"
    assert clock.now().date().isoformat() == "2026-11-05"  # empty = default practice date
    monkeypatch.setenv("PRACTICE_NOW", "off")
    assert clock.now().year >= 2026 and clock.now().date().isoformat() != "2026-11-05"
