<p align="center">
  <img src="docs/images/banner.svg" alt="AI Call Assistant" width="100%">
</p>

<p align="center">
  <img alt="Python" src="https://img.shields.io/badge/python-3.11%20|%203.12-3776AB?logo=python&logoColor=white">
  <img alt="Platform" src="https://img.shields.io/badge/macOS-Apple%20Silicon-black?logo=apple">
  <img alt="Languages" src="https://img.shields.io/badge/calls%20in-IT%20·%20PT%20·%20EN-8b5cf6">
  <img alt="License" src="https://img.shields.io/badge/license-MIT-22c55e">
</p>

**AI Call Assistant** makes the phone calls you keep putting off. Tell it, in a chat message, what you want
booked: a table, a dentist appointment, a technician visit. It finds the business's number, shows you the plan,
and after your *yes* it calls, talks to whoever answers (in Italian, Portuguese or English, in your own cloned
voice), checks your Google Calendar before agreeing to any time, books it, and reports back.

Everything runs on your Mac: the speech recognition, the voice, and (optionally) the language model. Your
calendar, recordings and transcripts stay on your machine.

<table>
<tr>
<td width="42%" valign="top"><img src="docs/images/chat.png" alt="Example conversation with the bot"></td>
<td valign="top">

### What it does

- **Understands a request in plain words** and turns it into dates, hours, party size and what may be shared.
- **Finds the number**: Google Places, then OpenStreetMap, then a web search (it never invents a number).
- **Asks before calling.** You see the business, number, hours and the exact first sentence, and you can edit it.
- **Calls** through your iPhone (your real number), a SIP phone system, or your Mac's mic for practice.
- **Holds a natural conversation**: one time slot at a time, waits quietly when asked to wait, presses keys in
  phone menus, says it's an AI assistant, reads the booking back before confirming.
- **Checks your calendar in code** before accepting any time the business proposes, and books it in Google Calendar.
- **Reports back** in the chat: booked or not, when, reference, and anything you should know.
- **Logs every call**: the transcript, each calendar check and tool call, and reply times, browsable in a desktop app.

</td>
</tr>
</table>

---

## How it works

```mermaid
flowchart LR
    you(["📱 You<br/>Telegram · WhatsApp · app"])
    req["1 · Understand<br/><i>plain words → request</i>"]
    find["2 · Find the number<br/><i>Places → OpenStreetMap → web</i>"]
    plan{"3 · Plan<br/>you say yes"}
    agent["4 · Call agent<br/><i>listen · think · speak</i>"]
    line["☎️ Phone line<br/>iPhone · Asterisk · mic"]
    biz(["🏪 Business"])
    cal[("📅 Calendar")]
    logs[("🗂 Logs")]

    you --> req --> find --> plan -- yes --> agent
    agent <--> line <--> biz
    agent <-. check / book .-> cal
    agent --> logs
    agent -. "5 · report" .-> you
```

### Inside a call

The call agent is a real-time voice pipeline built on [Pipecat](https://github.com/pipecat-ai/pipecat).
Each stage runs locally on Apple Silicon except the language model, which can be local (Ollama) or Claude.

```mermaid
flowchart LR
    mic(["call audio in"]) --> vad["Silero VAD<br/>+ smart-turn"]
    vad --> stt["Whisper<br/>(MLX)"]
    stt --> gate["Hold gate<br/>+ calendar pre-check"]
    gate --> llm["LLM + tools<br/>Claude or Ollama"]
    llm --> tts["Pocket-TTS<br/>your cloned voice<br/>(or ElevenLabs)"]
    tts --> spk(["call audio out"])
    llm <-. tools .-> tools["check_calendar · check_slot<br/>book_event · send_dtmf<br/>escalate · end_call"]
```

Small and fast models are good at conversation and bad at rules, so the rules live in code, not in the prompt:

| Guard | What it prevents |
| --- | --- |
| Scripted opening (checked against your calendar first) | Rambling openings, or asking for a time you can't make |
| Calendar pre-check of every time the business mentions | Accepting a time you're busy, or refusing one you're free |
| "One moment, I'll check" → one acknowledgement, then silence | Repeating the question while they look |
| Declined times are remembered | Proposing the same time again after they said no |
| A reference only counts if the business said it | Invented booking numbers |
| Weekday/date correction, narration filter | "Tuesday the 12th" when the 12th is a Thursday; "let me check my calendar…" |
| Auto-book on a clear confirmation, auto hang-up after goodbye | Calls that end without saving the booking, or never end |

### A call, step by step

```mermaid
sequenceDiagram
    autonumber
    actor You
    participant Bot as Chat bot
    participant Agent as Call agent
    participant Cal as Google Calendar
    participant Biz as Business

    You->>Bot: "Table for 2 at Il Girasole, Friday ~20:30"
    Bot->>Bot: parse request, find number
    Bot-->>You: plan (number, hours, first sentence)
    You->>Bot: yes
    Bot->>Agent: start call
    Agent->>Biz: dials
    Biz-->>Agent: "Trattoria Il Girasole, buonasera"
    Agent->>Cal: is Fri 20:30 free?
    Cal-->>Agent: yes
    Agent->>Biz: greeting, AI disclosure, the request
    Biz-->>Agent: "Friday 20:30 is full, 21:30?"
    Agent->>Cal: Fri 21:30?
    Cal-->>Agent: too late
    Agent->>Biz: "That's a bit late. Saturday at 20:30?"
    Biz-->>Agent: "Yes, confirmed, reference T17"
    Agent->>Cal: book Sat 20:30 (ref T17)
    Agent->>Biz: thanks, goodbye
    Agent-->>Bot: outcome + summary
    Bot-->>You: ✅ booked Sat 20:30, ref T17
```

---

## The desktop app

A local web app (`python -m ui`, only on 127.0.0.1) to start calls, edit the request, browse every call and change settings.
The command line keeps working the same way.

<p align="center"><img src="docs/images/sessions.png" alt="Sessions: every call with its transcript, calendar checks, tool calls and reply times" width="100%"></p>

<table>
<tr>
<td width="62%"><img src="docs/images/call.png" alt="New call: pick a scenario, mode, brain, voice and calendar"></td>
<td><img src="docs/images/request.png" alt="Request panel: dates, hours, instructions and the exact prompt the agent gets"></td>
</tr>
<tr>
<td><b>New call.</b> Scenario, mode (mic, softphone, iPhone, text, scripted), brain, voice, calendar.</td>
<td><b>Request.</b> Change dates, hours or add instructions for one call, and see exactly what the agent is told.</td>
</tr>
</table>

---

## Quick start (10 minutes, no phone needed)

You play the business through your Mac's microphone; the agent is the caller.

**Requirements:** a Mac with Apple Silicon, Python 3.12, and either [Ollama](https://ollama.com) or an
[Anthropic API key](https://console.anthropic.com).

```bash
git clone https://github.com/<your-user>/ai-call-assistant.git
cd ai-call-assistant
python3.12 -m venv .venv && source .venv/bin/activate
brew install portaudio            # needed by pyaudio
pip install -e ".[dev]"
cp .env.example .env              # then set OWNER_NAME, OWNER_PHONE, TIMEZONE
```

Pick a brain (in `.env`):

```bash
# local and free: a model with tool calling, e.g.
ollama pull qwen3:30b-a3b-instruct-2507-q4_K_M      # OLLAMA_MODEL in .env

# or Claude: better at the unexpected, ~2 s replies
LLM_PROVIDER=anthropic
ANTHROPIC_API_KEY=sk-ant-...
LLM_MODEL=claude-sonnet-4-6
```

Try it:

```bash
pytest -q                                                    # all tests, no audio or network needed
python -m agent.textchat scenarios/it_ristorante.toml        # text role-play: type as the restaurant
python -m ui                                                 # the app: pick a scenario > Voice > Start call
```

Use headphones in voice mode, otherwise the agent hears itself. Answer like the business would
(*"Trattoria Il Girasole, buonasera"*). The practice scenarios use a practice calendar and a pinned date, so
they always behave the same.

---

## Full setup

Each step is optional and builds on the previous one.

<details>
<summary><b>1. Your own voice (Pocket-TTS clone, free, local)</b></summary>

1. Accept the model terms at <https://huggingface.co/kyutai/pocket-tts>, then `hf auth login` with a read token.
2. Record 30 seconds in a quiet room and check the quality:
   ```bash
   python scripts/record_voice.py --lang it          # or pt; writes voices/sample_it.wav
   python scripts/export_voice.py voices/sample_it.wav --language italian
   afplay voices/my_voice_it_test.wav                 # does it sound like you?
   ```
3. The agent picks `voices/my_voice_<lang>.safetensors` automatically. Without a clone it uses a built-in voice.

Prefer a cloud voice? Set `TTS_PROVIDER=elevenlabs`, `ELEVENLABS_API_KEY` and a voice id per language
(`python scripts/elevenlabs_voices.py` lists the ones your key can use; the free plan only allows premade voices).
</details>

<details>
<summary><b>2. Your Google Calendar</b></summary>

1. In the [Google Cloud console](https://console.cloud.google.com): create a project, enable the **Google Calendar API**,
   set up the OAuth consent screen (External, add yourself as a test user), and create an OAuth client of type
   **Desktop app**. Download its JSON to `secrets/google_client.json`.
2. Connect and check:
   ```bash
   python -m agent.gcal connect     # opens the browser once
   python -m agent.gcal status      # your calendars and the next 14 days
   python -m agent.gcal free        # free time, as the agent sees it
   ```
3. In `.env`: `CALENDAR=google`. Bookings are a **dry run** until `GOOGLE_CALENDAR_WRITE=true`.

Events marked "Free", declined events, working-location and birthday entries don't block time. While the Google app
is in *Testing*, the sign-in expires after 7 days: click **Publish app** under *Audience* to avoid that.
</details>

<details>
<summary><b>3. A practice phone line (Asterisk in Docker + a softphone)</b></summary>

Real phone audio (8 kHz, network delay, keypad tones) without calling anyone: the agent rings a softphone app
on your iPhone and you answer as the business.

```bash
python -m agent.phone start             # needs OrbStack or Docker Desktop; prints the softphone settings
python -m agent.phone status            # is the softphone connected?
python -m agent.phone test              # audio self-test, no phone needed
python -m agent.phone test --softphone  # rings you: a beep, then you hear yourself
python -m agent.bot scenarios/it_ristorante.toml --phone --reset
```

In Linphone or Zoiper choose **third-party SIP account**: user `business`, the printed password, your Mac's LAN
address, UDP. Keep the phone on the same Wi-Fi.
</details>

<details>
<summary><b>4. Real calls through your iPhone</b></summary>

The Mac places the call through your iPhone (Apple's *Calls on Other Devices*), and two virtual audio cables
connect the call to the agent.

1. On the iPhone: *Settings › Apps › Phone › Calls on Other Devices* on, with your Mac allowed. Your phone number
   must show a tick in *Settings › Apps › FaceTime*, and the Mac's FaceTime settings must have **Calls from iPhone** on.
   Make one call by hand from the Mac first.
2. `brew install blackhole-2ch blackhole-16ch switchaudio-osx`, then log out and back in.
3. `python -m agent.iphone check`: grant **Accessibility** to your terminal when asked (it clicks *Call* and *End*).
4. `python -m agent.iphone test +39…` with a friend's number, then:
   ```bash
   python -m agent.bot scenarios/live_it_ristorante.toml --iphone +390612345678
   ```
Set `IPHONE_MONITOR_DEVICE="MacBook Pro Speakers"` (or your headphones) to listen in.
</details>

<details>
<summary><b>5. Ask by Telegram (recommended)</b></summary>

No public server needed: the bot polls Telegram from your Mac.

1. Talk to [@BotFather](https://t.me/BotFather), `/newbot`, and put the token in `.env` as `TELEGRAM_BOT_TOKEN`.
2. `python -m agent.telegram`, open your bot and press **Start**: it replies with your user id. Put it in
   `.env` as `TELEGRAM_ALLOWED` and restart. Nobody else can use it.
3. Write what you want booked. Reply **yes**, **no**, a change, or 1–3 to pick another match; **stop** hangs up.

`TELEGRAM_CALL_VIA=softphone` rings your practice softphone instead of the business, for testing the whole flow.
</details>

<details>
<summary><b>6. Ask by WhatsApp (optional)</b></summary>

Uses the official WhatsApp Cloud API with Meta's free test number. It needs a Meta Business portfolio and a public
HTTPS address for the webhook (e.g. an ngrok static domain). See the comments in `.env.example` and `agent/whatsapp.py`.
Only the webhook is exposed; it verifies Meta's signature and ignores numbers not in `WHATSAPP_ALLOWED`.
</details>

<details>
<summary><b>7. Better business lookup (optional)</b></summary>

Without a key the lookup uses OpenStreetMap and a web search. With a Google Places key it's more complete:
enable **Places API (New)** in your Cloud project, create an API key restricted to it, set a budget alert, and put it in
`.env` as `GOOGLE_PLACES_API_KEY`. Test with `python -m agent.lookup "Trattoria in Monti, Roma" --debug`.
</details>

---

## Configuration

Everything lives in `.env` (copy `.env.example`), and the app's **Settings** page edits the same file.

| Setting | What it does |
| --- | --- |
| `OWNER_NAME`, `OWNER_PHONE`, `TIMEZONE` | Who the agent calls for, and where you live |
| `LLM_PROVIDER`, `LLM_MODEL`, `OLLAMA_MODEL` | The brain: `ollama` (local) or `anthropic` / `openai` / `openrouter` |
| `TTS_PROVIDER`, `ELEVENLABS_*` | Your Pocket-TTS clone (default) or ElevenLabs |
| `CALENDAR`, `GOOGLE_CALENDAR_WRITE` | Practice or Google calendar; dry run until you allow writes |
| `PHONE_*` | The Asterisk practice line (generated by `agent.phone start`) |
| `IPHONE_MONITOR_DEVICE` | Listen to real calls on this output device |
| `TELEGRAM_*`, `WHATSAPP_*` | Chat front ends and how their calls are placed |
| `GOOGLE_PLACES_API_KEY`, `HOME_LOCATION` | Business lookup |

## Project layout

```
agent/
  bot.py            voice pipeline (mic, --phone or --iphone)      textchat.py   text role-play / scripted replay
  prompts.py        system prompt per language                     tools.py      tools + guards enforced in code
  calendar_*.py     practice and Google calendars                  calendars.py  picks the calendar and the clock
  request.py        plain words → request → scenario               lookup.py     find a business's phone and hours
  telegram.py       Telegram bot                                   whatsapp.py   the shared assistant + WhatsApp webhook
  phone.py          Asterisk practice line CLI                     iphone.py     iPhone calling CLI
  telephony/        AudioSocket transport, AMI client, iPhone dialer
ui/                 desktop app (FastAPI + vanilla JS)
telephony/          Asterisk Docker image and config
scenarios/          example requests (practice ones have fixed dates; live_* use relative dates)
scripts/            voice recording/export, model evaluation, secret check
tests/              85 tests: calendar, guards, parsing, lookup, bots, telephony (all offline)
```

## Evaluate models

```bash
python scripts/eval.py --models qwen3:30b-a3b-instruct-2507-q4_K_M,qwen3:14b
python scripts/eval.py --provider anthropic --models claude-sonnet-4-6,claude-haiku-4-5-20251001
```

It replays scripted calls (restaurant, dentist, phone menu with hold) against each model and scores them: right booking, AI disclosure, no
invented numbers, silence during menus and hold, reply time.

## Privacy, safety and the law

- **It says it's an AI** at the start of every call, and that the call is recorded. Keep it that way: rules on
  automated calls and recording differ by country, and it's your responsibility to follow them.
- It only shares the details you list in the request (`allowed_details`), and escalates to you for anything else.
- It always shows you the number and plan and waits for your **yes** before calling. Use it for your own bookings,
  not for calling lists of businesses.
- Transcripts, recordings, your voice clone and tokens stay on your Mac (`logs/`, `voices/`, `secrets/`, `.env`),
  and are git-ignored. Run `python scripts/check_secrets.py` before pushing.

## Limitations

- macOS on Apple Silicon only (MLX Whisper and the iPhone dialer).
- Calling through the iPhone relies on Apple's Continuity calling and UI automation; button names depend on your
  macOS language (`IPHONE_CALL_BUTTONS` / `IPHONE_END_BUTTONS` override them).
- One call at a time, and your Mac has to be awake.
- Pocket-TTS Portuguese tends to sound Brazilian; ElevenLabs is the workaround.

## License

[MIT](LICENSE)
