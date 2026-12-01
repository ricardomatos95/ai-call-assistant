"""Request parsing, business lookup, the WhatsApp bot and the iPhone dialer, all with fakes (no network)."""

import asyncio
import hashlib
import hmac
import json
from datetime import date

import httpx
import pytest

from agent import lookup, request as rq
from agent.scenario import Scenario
from tests.conftest import ROOT


class FakeLLM:
    """OpenAI-style client: returns the queued replies in order."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.prompts = []
        self.chat = self
        self.completions = self

    def create(self, **kw):
        self.prompts.append(kw["messages"][-1]["content"])
        content = self.replies.pop(0)
        msg = type("M", (), {"content": content if isinstance(content, str) else json.dumps(content)})
        return type("R", (), {"choices": [type("C", (), {"message": msg})]})


PARSED = {
    "business_query": "Trattoria Il Girasole Trastevere Roma", "phone": "", "task_type": "reservation",
    "call_language": "it", "goal": "prenotare un tavolo per cena",
    "window_start": "2026-11-13", "window_end": "2026-11-13", "earliest_hour": 20, "latest_hour": 21,
    "hours_limit": "start", "allow_weekends": True, "duration_minutes": 120, "party_size": 2,
    "preferences": "verso le otto e mezza", "opening": "Vorrei prenotare un tavolo per due venerdì tredici alle otto e mezza.",
    "notes": "table outside if possible", "missing": [],
}


def test_parse_cleans_dates_and_hours(cfg):
    bad = {**PARSED, "window_start": "2026-11-01", "window_end": "not a date", "latest_hour": 99, "task_type": "x"}
    req = rq.parse("tavolo da Enzo venerdì", cfg, FakeLLM(bad))
    d = req.data
    assert d["window_start"] == "2026-11-05"  # never before today (practice clock: 5 Nov)
    assert d["window_end"] == "2026-11-12" and d["latest_hour"] == 23 and d["task_type"] == "appointment"


def test_scenario_roundtrip_and_language(cfg, tmp_path):
    req = rq.CallRequest(rq._clean(PARSED, cfg), {"name": "Osteria del Girasole", "phone": "+39065550101"})
    assert req.language == "it"
    sc = rq.to_scenario(req, cfg, "t1")
    path = rq.write_scenario(sc, tmp_path / "t1.toml")
    back = Scenario.from_file(path)
    assert back.business_name == "Osteria del Girasole" and back.window_start == date(2026, 11, 13)
    assert back.allowed_details["nome"] == "$OWNER_NAME" and back.timezone == "Europe/Rome"
    assert back.limit_start and back.party_size == 2 and back.notes == "table outside if possible"
    pt = rq.CallRequest(req.data, {"name": "X", "phone": "+351213456789"})
    assert pt.language == "pt"
    txt = rq.plan_text(req)
    assert "Osteria del Girasole" in txt and "+39065550101" in txt and "Reply *yes*" in txt


def test_e164_and_phone_candidates():
    assert lookup.e164("+39 06 555 0101") == "+39065550101"
    assert lookup.e164("06 5550101") == "+39065550101"
    assert lookup.e164("0039 333 123 4567") == "+393331234567"
    c = lookup.phone_candidates("Prenota: tel. 06 555 0101 · info 06 555 0101 · nato il 20261129 · cell 333 123 4567")
    assert c[0]["phone"] == "+39065550101" and c[0]["count"] == 2
    assert all(x["phone"] != "+3920261129" for x in c)


def test_places_search_parses_response(monkeypatch):
    seen = {}

    def handler(req: httpx.Request):
        seen["mask"] = req.headers["X-Goog-FieldMask"]
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={"places": [{
            "displayName": {"text": "Osteria del Girasole"}, "formattedAddress": "Via dei Fiori 29, Roma",
            "internationalPhoneNumber": "+39 06 555 0101", "businessStatus": "OPERATIONAL",
            "currentOpeningHours": {"openNow": False, "nextOpenTime": "2026-11-29T11:30:00Z"},
            "regularOpeningHours": {"weekdayDescriptions": ["lunedì: 12:30–15:00, 19:00–23:00"]},
            "googleMapsUri": "https://maps.google.com/?cid=1"}]})

    out = lookup.places_search("Il Girasole Trastevere", "KEY", near=(41.9, 12.5),
                               client=httpx.Client(transport=httpx.MockTransport(handler)))
    b = out[0]
    assert b.phone == "+39065550101" and b.open_now is False and b.next_open.startswith("2026-11-29")
    assert "places.internationalPhoneNumber" in seen["mask"] and seen["body"]["regionCode"] == "IT"
    assert "locationBias" in seen["body"]


def test_web_fallback_picks_a_number_from_the_pages(cfg, monkeypatch):
    ddg = ('<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fosteria-girasole.example%2F">Osteria del Girasole</a>'
           '<a class="result__snippet" href="#">Trattoria romana a Trastevere</a>')
    page = '<html><body><a href="tel:+390665550101">Chiama</a> Prenotazioni: 06 6555 0101</body></html>'

    def handler(req: httpx.Request):
        if "duckduckgo" in req.url.host:
            return httpx.Response(200, text=ddg)
        return httpx.Response(200, text=page, headers={"content-type": "text/html"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.delenv("GOOGLE_PLACES_API_KEY", raising=False)
    monkeypatch.setenv("LOOKUP_OSM", "false")
    llm = FakeLLM({"name": "Osteria del Girasole", "phone": "+39 06 6555 0101", "confident": True, "why": "official site"})
    found, notes = lookup.find_business("Osteria del Girasole Roma", cfg, llm, client=client)
    assert found[0].phone == "+390665550101" and found[0].source == "web"
    # a number the model invents is rejected; falls back to the most frequent one
    llm2 = FakeLLM({"name": "x", "phone": "+39 06 0000 0000", "confident": True})
    found2, _ = lookup.find_business("Osteria del Girasole Roma", cfg, llm2, client=client)
    assert found2[0].phone == "+390665550101" and "double-check" in found2[0].note


# ----------------------------------------------------------------------------- WhatsApp
class FakeSender:
    def __init__(self):
        self.sent = []

    async def text(self, to, body):
        self.sent.append((to, body))


class FakeRunner:
    def __init__(self):
        self.calls = []

    async def run(self, scenario, rid, number):
        self.calls.append((scenario, number))
        return {"outcome": "booked", "summary": "Table booked, they hold it 15 min.",
                "booking": {"start": "2026-11-13T21:00:00+01:00", "calendar": "google", "link": "https://cal/x",
                            "confirmation_reference": ""}, "duration_s": 95, "latency_s": {"median": 1.4}}

    async def stop(self):
        pass


def make_bot(cfg, tmp_path, monkeypatch, llm, found):
    from agent import whatsapp as w

    monkeypatch.setattr(w, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(w, "REQUESTS_DIR", tmp_path / "requests")
    wa = w.WAConfig(token="t", phone_number_id="1", verify_token="v", app_secret="s", allowed={"393331112222"})
    bot = w.Bot(wa, FakeSender(), cfg=cfg, llm=llm, runner=FakeRunner(), finder=lambda q, region: (found, []))
    bot.convos = w.Conversations(tmp_path / "state.json")
    return bot


def test_whatsapp_flow_confirm_switch_call_report(cfg, tmp_path, monkeypatch):
    found = [lookup.Business("Osteria del Girasole", "+39065550101", "Via dei Fiori 29", source="google"),
             lookup.Business("Enzo Pizzeria", "+39065550000", "Via Roma 1", source="google")]
    bot = make_bot(cfg, tmp_path, monkeypatch, FakeLLM(PARSED), found)
    who = "393331112222"

    async def go():
        await bot.handle(who, "Book a table for 2 at Il Girasole in Trastevere on the 13th around 8:30")
        assert "Osteria del Girasole" in bot.send.sent[-1][1] and "Other matches" in bot.send.sent[-1][1]
        await bot.handle(who, "2")
        assert "Enzo Pizzeria" in bot.send.sent[-1][1]
        await bot.handle(who, "1")
        await bot.handle(who, "yes")
        await asyncio.sleep(0.05)  # the call runs in the background

    asyncio.run(go())
    (scenario_path, number), = bot.runner.calls
    assert number == "+39065550101"
    sc = Scenario.from_file(scenario_path)
    assert sc.business_name == "Osteria del Girasole" and sc.party_size == 2
    report = bot.send.sent[-1][1]
    assert "✅" in report and "Fri 13 Nov, 21:00" in report and "https://cal/x" in report
    assert bot.convos.get(who)["stage"] == "idle"


def test_whatsapp_cancel_clarify_and_missing_number(cfg, tmp_path, monkeypatch):
    missing = {**PARSED, "business_query": "", "missing": ["Which restaurant?"]}
    llm = FakeLLM(missing, PARSED)
    bot = make_bot(cfg, tmp_path, monkeypatch, llm, [])
    who = "393331112222"

    async def go():
        await bot.handle(who, "book dinner for two on friday")
        assert bot.send.sent[-1][1] == "Which restaurant?"
        await bot.handle(who, "Il Girasole in Trastevere")  # answers the question -> lookup finds nothing
        assert "couldn't find a phone number" in bot.send.sent[-1][1]
        await bot.handle(who, "+39 06 555 0101")
        assert "+39065550101" in bot.send.sent[-1][1]
        await bot.handle(who, "no")
        assert "Cancelled" in bot.send.sent[-1][1]

    asyncio.run(go())
    assert not bot.runner.calls


def test_webhook_signature_allowlist_and_verify(cfg, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from agent import whatsapp as w

    bot = make_bot(cfg, tmp_path, monkeypatch, FakeLLM(), [])
    handled = []

    async def fake_handle(who, text):
        handled.append((who, text))

    bot.handle = fake_handle
    app = w.create_app(bot=bot, wa=bot.wa)
    c = TestClient(app)
    assert c.get("/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "v", "hub.challenge": "42"}).text == "42"
    assert c.get("/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "nope", "hub.challenge": "42"}).status_code == 403

    def payload(sender, mid):
        return json.dumps({"entry": [{"changes": [{"value": {"messages": [
            {"id": mid, "from": sender, "type": "text", "text": {"body": "ciao"}}]}}]}]}).encode()

    body = payload("393331112222", "m1")
    assert c.post("/whatsapp", content=body, headers={"X-Hub-Signature-256": "sha256=bad"}).status_code == 401
    sig = "sha256=" + hmac.new(b"s", body, hashlib.sha256).hexdigest()
    assert c.post("/whatsapp", content=body, headers={"X-Hub-Signature-256": sig}).status_code == 200
    c.post("/whatsapp", content=body, headers={"X-Hub-Signature-256": sig})  # Meta retry: ignored
    stranger = payload("390000000000", "m2")
    c.post("/whatsapp", content=stranger,
           headers={"X-Hub-Signature-256": "sha256=" + hmac.new(b"s", stranger, hashlib.sha256).hexdigest()})
    assert handled == [("393331112222", "ciao")]


# ----------------------------------------------------------------------------- iPhone dialer
def test_iphone_line_checks_and_dial_flow(cfg, monkeypatch):
    from agent.telephony import iphone as ip

    monkeypatch.setattr(ip, "find_device", lambda name, want: None)
    line = ip.IPhoneLine(cfg, None, "+39065550101")
    with pytest.raises(SystemExit, match="blackhole-2ch"):
        asyncio.run(line.check())

    calls = []

    async def fake_osascript(src, *args, timeout=15):
        calls.append(args)
        if args[0] == "find":
            return 0, "Phone | End Call | " if len(calls) > 3 else ""
        return 0, "Phone | Call | "

    monkeypatch.setattr(ip, "osascript", fake_osascript)
    phone = ip.MacPhone()

    async def go():
        assert not await phone.in_call()
        assert (await phone.click_call()).startswith("Phone | Call")
        await phone.in_call()
        return await phone.in_call()

    assert asyncio.run(go()) is True
    assert calls[0][0] == "find" and "End Call" in calls[0] and "Chiama" in calls[1]


def test_accessibility_hint():
    from agent.telephony.iphone import accessibility_hint

    assert "Accessibility" in accessibility_hint("osascript is not allowed assistive access. (-1719)")


def test_openstreetmap_lookup_first_without_a_google_key(cfg, monkeypatch):
    osm = [{"name": "Osteria del Girasole", "osm_type": "node", "osm_id": 123, "type": "restaurant",
            "address": {"road": "Via dei Fiori", "house_number": "29", "suburb": "Trastevere", "city": "Roma"},
            "extratags": {"phone": "+39 06 555 0101", "opening_hours": "Mo-Sa 12:30-15:00,19:00-23:00"}},
           {"name": "Enzo bar", "osm_type": "node", "osm_id": 9, "extratags": {}}]
    seen = {}

    def handler(req: httpx.Request):
        assert "nominatim" in req.url.host
        seen["ua"] = req.headers["User-Agent"]
        seen["q"] = dict(req.url.params)
        return httpx.Response(200, json=osm)

    monkeypatch.delenv("GOOGLE_PLACES_API_KEY", raising=False)
    found, notes = lookup.find_business("Osteria del Girasole Roma", cfg, None, near=(41.9, 12.5),
                                        client=httpx.Client(transport=httpx.MockTransport(handler)))
    b, = found  # the one without a phone is dropped
    assert b.phone == "+39065550101" and b.source == "openstreetmap" and "Fiori 29" in b.address
    assert b.hours == ["Mo-Sa 12:30-15:00,19:00-23:00"]
    assert seen["q"]["countrycodes"] == "it" and "viewbox" in seen["q"] and "callagent" in seen["ua"]


# ----------------------------------------------------------------------------- Telegram
def test_telegram_poll_allowlist_and_markdown_fallback(cfg, tmp_path, monkeypatch):
    from agent import telegram as t

    sent, handled = [], []

    def handler(req: httpx.Request):
        method = req.url.path.rsplit("/", 1)[-1]
        if method == "getUpdates":
            return httpx.Response(200, json={"ok": True, "result": [
                {"update_id": 10, "message": {"chat": {"id": 555}, "from": {"id": 555}, "text": "/start"}},
                {"update_id": 11, "message": {"chat": {"id": 777}, "from": {"id": 777}, "text": "hi"}},
            ]})
        body = json.loads(req.content or b"{}")
        if method == "sendMessage":
            sent.append(body)
            if body.get("parse_mode") and "_bad" in body["text"]:
                return httpx.Response(400, json={"ok": False, "description": "can't parse entities"})
        return httpx.Response(200, json={"ok": True, "result": {}})

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("TELEGRAM_ALLOWED", "555")
    tg = t.TGConfig()
    sender = t.TelegramSender(tg.token, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))

    class FakeBot:
        async def handle(self, who, text):
            handled.append((who, text))

    async def go():
        await t.poll(tg, FakeBot(), sender, once=True)
        await asyncio.sleep(0.01)
        await sender.text("555", "a _bad name")  # Markdown rejected -> resent as plain text

    asyncio.run(go())
    assert handled == [("555", "start")]  # the stranger (777) is not handled...
    assert any("Your Telegram user id is 777" in m["text"] for m in sent)  # ...but told their id
    assert [m.get("parse_mode") for m in sent if m["text"] == "a _bad name"] == ["Markdown", None]


def test_telegram_drives_the_shared_assistant(cfg, tmp_path, monkeypatch):
    from agent import telegram as t

    found = [lookup.Business("Osteria del Girasole", "+39065550101", "Via dei Fiori 29", source="openstreetmap")]
    bot = make_bot(cfg, tmp_path, monkeypatch, FakeLLM(PARSED), found)
    monkeypatch.setenv("TELEGRAM_ALLOWED", "555")
    tg = t.TGConfig()
    bot.wa = tg

    async def go():
        for text in ("Table for 2 at Il Girasole, Friday 20:30", "yes"):
            await bot.handle("555", text)
        await asyncio.sleep(0.05)

    asyncio.run(go())
    assert bot.runner.calls and bot.runner.calls[0][1] == "+39065550101"
    assert "✅" in bot.send.sent[-1][1]


def test_web_search_falls_back_to_bing():
    bing = ('<li class="b_algo"><h2><a href="https://osteria-belvedere.example/">Osteria Belvedere - Roma</a></h2>'
            '<div><p>Cucina umbra a Roma. Tel 06 123 4567</p></div></li>')

    def handler(req: httpx.Request):
        if "duckduckgo" in req.url.host:
            raise httpx.ConnectError("[SSL] record layer failure")
        return httpx.Response(200, text=bing)

    res = lookup.web_search("Osteria Belvedere Roma", client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert res[0]["url"] == "https://osteria-belvedere.example/" and "Tel 06" in res[0]["snippet"]


def test_failed_start_is_explained(tmp_path):
    from agent import whatsapp as w

    log = tmp_path / "console.log"
    log.write_text("2026-12-01 | INFO | pipecat - hello\nGoogle sign-in expired (RefreshError). Reconnect: python -m agent.gcal connect\n")
    req = rq.CallRequest({"business_query": "Osteria Belvedere"}, {"name": "Osteria Belvedere"})
    msg = w.report_text({"error": w.last_error(log)}, req)
    assert "didn't start" in msg and "agent.gcal connect" in msg


def test_bing_redirect_links_are_decoded():
    import base64

    real = "https://www.pastificio-aurora.example/contatti"
    href = "https://www.bing.com/ck/a?!&amp;&amp;p=abc&amp;u=a1" + base64.urlsafe_b64encode(real.encode()).decode().rstrip("=")
    assert lookup._bing_url(href) == real


def test_pages_that_dont_mention_the_business_are_ignored(cfg, monkeypatch):
    ddg = ('<a class="result__a" href="https://www.paginegialle.it/eboli/pastifici.html">Pastifici a Eboli</a>'
           '<a class="result__snippet" href="#">Tel 0828 303762</a>'
           '<a class="result__a" href="https://pastificio-aurora.example/">Pastificio Aurora - Roma</a>'
           '<a class="result__snippet" href="#">Via della Croce 8</a>')
    pages = {"paginegialle.it": "<p>Pastificio Rossi tel 0828 303762</p>",
             "pastificio-aurora.example": "<p>Pastificio Aurora, Via della Croce 8, Roma. Tel 06 555 0202</p>"}

    def handler(req: httpx.Request):
        if "duckduckgo" in req.url.host:
            return httpx.Response(200, text=ddg)
        host = req.url.host.replace("www.", "")
        return httpx.Response(200, text=pages.get(host, ""), headers={"content-type": "text/html"})

    monkeypatch.delenv("GOOGLE_PLACES_API_KEY", raising=False)
    monkeypatch.setenv("LOOKUP_OSM", "false")
    found, _ = lookup.find_business("Pastificio Aurora Roma", cfg, None,
                                    client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert found[0].phone == "+39065550202".replace(" ", "")
    assert lookup.key_words("Pastificio Aurora Roma") == ["aurora"]
