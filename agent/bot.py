"""Phase 1 voice loop: you play the business through your mic; the agent is the caller.

    mic -> Silero VAD -> MLX Whisper -> Ollama (tools) -> Pocket-TTS (your voice) -> speakers

The scenario's `language` ("pt" or "it") picks Whisper's language, your clone for that language
and the prompt.

Run:  python -m agent.bot scenarios/dentist.toml
      python -m agent.bot scenarios/it_ristorante.toml
Use headphones, otherwise the agent hears itself and interrupts itself.
"""

from __future__ import annotations

import argparse
from dataclasses import replace
import asyncio
import sys

from loguru import logger
from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.frames.frames import (
    EndFrame,
    EndWorkerFrame,
    ErrorFrame,
    Frame,
    FunctionCallResultProperties,
    LLMContextFrame,
    TTSSpeakFrame,
)
from pipecat.observers.user_bot_latency_observer import UserBotLatencyObserver
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.llm_service import FunctionCallParams
from pipecat.services.ollama.llm import OLLamaLLMService
from pipecat.services.openai.llm import OpenAILLMService
from pipecat.services.pocket_tts.tts import PocketTTSService
from pipecat.services.whisper.stt import WhisperSTTServiceMLX
from pipecat.transcriptions.language import Language

from . import languages
from . import calendars
from .calendar_google import GoogleNotConnected
from .config import Config
from .dates import fix_weekdays
from .prompts import build_system_prompt, opening_line, whisper_prompt
from .scenario import Scenario
from .session import CallSession
from .speech import HOLD_ACK, is_farewell, is_hold_request, is_ivr, is_still_holding, strip_narration
from .telephony.line import PhoneLine
from .tools import TOOL_SPECS, ToolBox

# After these tools, the agent should stay silent and wait for the other side.
SILENT_AFTER = {"send_dtmf", "end_call"}

PIPECAT_LANG = {"pt": Language.PT, "it": Language.IT, "en": Language.EN}
# Said while a calendar check runs, so the line isn't silent for the 1-2 s a tool round trip takes.
FILLER = {"pt": "Um momento.", "it": "Un attimo.", "en": "One moment."}
FILLER_AFTER = {"check_calendar", "check_slot", "book_event"}


def _check_elevenlabs_voice(api_key: str, voice_id: str, lang_code: str) -> None:
    """Fail fast with a clear message instead of pipecat's reconnect loop on a bad key/voice id."""
    import urllib.error
    import urllib.request

    req = urllib.request.Request(f"https://api.elevenlabs.io/v1/voices/{voice_id}", headers={"xi-api-key": api_key})
    try:
        urllib.request.urlopen(req, timeout=10).read()
    except urllib.error.HTTPError as e:
        if e.code in (400, 404):
            raise SystemExit(
                f"ElevenLabs can't use voice {voice_id} with this key.\n"
                "- Free plan: Voice Library voices don't work through the API; pick a premade (default) voice.\n"
                "- Paid plan: add the library voice to My Voices first "
                f"(python scripts/elevenlabs_voices.py --add {voice_id}).\n"
                "List the voices this key can use:  python scripts/elevenlabs_voices.py"
            ) from None
        if e.code == 401:
            raise SystemExit("ElevenLabs rejected ELEVENLABS_API_KEY (401). Check the key in .env.") from None
        logger.warning(f"ElevenLabs voice check returned HTTP {e.code}; continuing")
    except Exception as e:  # offline etc.: let pipecat try anyway
        logger.warning(f"Couldn't verify the ElevenLabs voice ({e}); continuing")


def build_tts(cfg: Config, lang, voice: str, pocket_model: str):
    """ElevenLabs (cloud) voice. Needs ELEVENLABS_API_KEY and a voice id per language in .env."""
    from pipecat.services.elevenlabs.tts import ElevenLabsTTSService

    if not cfg.elevenlabs_api_key:
        raise SystemExit("TTS_PROVIDER=elevenlabs needs ELEVENLABS_API_KEY in .env")
    voice_id = cfg.elevenlabs_voices.get(lang.code)
    if not voice_id:
        raise SystemExit(f"Set ELEVENLABS_VOICE_{lang.code.upper()} in .env (the voice id from elevenlabs.io > Voices)")
    _check_elevenlabs_voice(cfg.elevenlabs_api_key, voice_id, lang.code)
    logger.info(f"Using ElevenLabs voice {voice_id} ({cfg.elevenlabs_model})")
    return ElevenLabsTTSService(
        api_key=cfg.elevenlabs_api_key,
        settings=ElevenLabsTTSService.Settings(
            voice=voice_id, model=cfg.elevenlabs_model, language=PIPECAT_LANG[lang.code]
        ),
    )


def build_llm(cfg: Config):
    """Local Ollama by default; any OpenAI-compatible cloud model (Claude, OpenAI, OpenRouter) on request."""
    if cfg.is_local:
        return OLLamaLLMService(
            base_url=cfg.llm_base_url,
            settings=OLLamaLLMService.Settings(
                model=cfg.llm_model,
                temperature=cfg.llm_temperature,
                extra={"extra_body": cfg.llm_extra_body()} if cfg.llm_extra_body() else {},
            ),
        )
    if not cfg.llm_api_key:
        raise SystemExit(f"No API key for provider '{cfg.llm_provider}': set it in .env (see .env.example).")
    if not cfg.llm_model:
        raise SystemExit(f"Set LLM_MODEL (or --model) for provider '{cfg.llm_provider}'.")
    settings = OpenAILLMService.Settings(model=cfg.llm_model)
    if cfg.llm_temperature_or_none() is not None:
        settings = OpenAILLMService.Settings(model=cfg.llm_model, temperature=cfg.llm_temperature)
    return OpenAILLMService(api_key=cfg.llm_api_key, base_url=cfg.llm_base_url, settings=settings)


def prewarm_prompt(cfg: Config, system_prompt: str) -> float:
    """Make Ollama process the system prompt + tools before the call is answered (while it rings).

    Ollama caches the prompt prefix, so the callee's first turn starts from a warm cache instead of
    re-reading ~2k tokens (seconds on bigger models). Uses the same tool JSON pipecat sends.
    """
    import time

    from .textchat import openai_tools

    t0 = time.perf_counter()
    client = cfg.client()
    stream = client.chat.completions.create(
        messages=[{"role": "system", "content": system_prompt}, {"role": "user", "content": "..."}],
        tools=openai_tools(),
        stream=True,
        max_tokens=1,
        **cfg.chat_kwargs(),
    )
    for _ in stream:
        break
    stream.close()
    return time.perf_counter() - t0
GREETING = {"pt": "Bom dia", "it": "Buongiorno", "en": "Good evening"}


class PocketTTS(PocketTTSService):
    """PocketTTSService pinned to an explicit Pocket-TTS model (e.g. "portuguese_24l").

    A cloned voice state only works with the model that exported it, so we take the model name
    from the voice's sidecar file instead of pipecat's fixed language -> model mapping.

    tts_mode="sentence" (default) synthesises each sentence completely before playing it. Chunk
    streaming starts ~0.2 s sooner, but when the LLM and Whisper are busy on the same Mac the chunks
    arrive late and playback stutters: the "cut-off" voice.
    """

    def __init__(self, *, pocket_model: str, tts_mode: str = "sentence", **kwargs):
        self._pocket_model = pocket_model
        self._tts_mode = tts_mode
        super().__init__(**kwargs)

    def language_to_service_language(self, language: Language) -> str:
        return self._pocket_model

    async def run_tts(self, text: str, context_id: str):
        if self._tts_mode == "stream":
            async for frame in super().run_tts(text, context_id):
                yield frame
            return
        import torch

        try:
            await self.start_tts_usage_metrics(text)
            voice_state = await self._get_voice_state()
            audio = await asyncio.to_thread(self._model.generate_audio, voice_state, text)
            pcm = (audio.flatten().clamp(-1.0, 1.0) * 32767).to(torch.int16).numpy().tobytes()

            async def whole():
                yield pcm

            async for frame in self._stream_audio_frames_from_iterator(
                whole(), in_sample_rate=self._model.sample_rate, context_id=context_id
            ):
                await self.stop_ttfb_metrics()
                yield frame
        except Exception as e:
            logger.error(f"{self} exception: {e}")
            yield ErrorFrame(error=f"TTS error: {e}")
        finally:
            await self.stop_ttfb_metrics()


class PromptedWhisperMLX(WhisperSTTServiceMLX):
    """MLX Whisper with an initial prompt: the business name and time words, so a phone-quality
    "Trattoria Il Girasole" isn't heard as "trattori il gira sole". Same logic as pipecat's run_stt."""

    def __init__(self, *, initial_prompt: str = "", **kwargs):
        super().__init__(**kwargs)
        self._initial_prompt = initial_prompt or None

    async def run_stt(self, audio: bytes):
        import mlx_whisper
        import numpy as np
        from pipecat.frames.frames import TranscriptionFrame
        from pipecat.utils.time import time_now_iso8601

        try:
            await self.start_processing_metrics()
            audio_float = np.frombuffer(audio, dtype=np.int16).astype(np.float32) / 32768.0
            language = self._settings.language
            result = await asyncio.to_thread(
                mlx_whisper.transcribe,
                audio_float,
                path_or_hf_repo=self._settings.model,
                temperature=self._settings.temperature,
                language=language,
                initial_prompt=self._initial_prompt,
                condition_on_previous_text=False,
            )
            threshold = self._settings.no_speech_prob
            text = ""
            for seg in result.get("segments", []):
                if seg.get("compression_ratio") == 0.5555555555555556:
                    continue  # pipecat's hallucination filter
                if threshold is None or seg.get("no_speech_prob", 0.0) < threshold:
                    text += f"{seg.get('text', '')} "
            await self.stop_processing_metrics()
            # Whisper sometimes echoes the prompt back on silence: drop that.
            if text.strip() and not (self._initial_prompt and text.strip() in self._initial_prompt):
                yield TranscriptionFrame(text, self._user_id, time_now_iso8601(), language)
        except Exception as e:
            yield ErrorFrame(error=f"Whisper error: {e}")


def _last_user_text(context: LLMContext) -> str:
    for m in reversed(context.get_messages()):
        if isinstance(m, dict) and m.get("role") == "user":
            c = m.get("content")
            if isinstance(c, list):
                return " ".join(p.get("text", "") for p in c if isinstance(p, dict))
            return c or ""
    return ""


class HoldGate(FrameProcessor):
    """Between the user aggregator and the LLM, handling two moments in code instead of the model:

    - the first time a person (not a menu) speaks: say the scripted opening (greeting, AI
      disclosure, the one concrete request) instead of letting the model improvise it;
    - "un secondo, controllo": say "Certo, aspetto." once and don't run the LLM, so it can't keep
      repeating its question while they check.
    """

    def __init__(self, lang: str, opening: str = "", toolbox: ToolBox | None = None, **kwargs):
        super().__init__(**kwargs)
        self._lang = lang
        self._toolbox = toolbox
        self._acked = False
        self._held = 0
        self._opening = opening

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if isinstance(frame, LLMContextFrame) and direction == FrameDirection.DOWNSTREAM:
            text = _last_user_text(frame.context)
            if self._opening and not is_ivr(text, self._lang) and not is_hold_request(text, self._lang):
                if not getattr(frame, "speculation", False):
                    opening, self._opening = self._opening, ""
                    if self._toolbox:
                        self._toolbox.note_day(opening)
                    logger.info("person answered: scripted opening, LLM skipped")
                    await self.push_frame(TTSSpeakFrame(opening))
                return
            if is_hold_request(text, self._lang):
                if not getattr(frame, "speculation", False) and not self._acked:
                    self._acked = True
                    logger.info("callee asked us to wait: acknowledging, LLM skipped")
                    await self.push_frame(TTSSpeakFrame(HOLD_ACK[self._lang]))
                return  # swallow: no LLM run while they're checking
            if self._acked and self._held < 2 and is_still_holding(text, self._lang):
                # "Check first on my calendar..." while they look: not an answer, so stay quiet
                # (at most twice in a row, so we never go mute on a real answer we misread).
                if not getattr(frame, "speculation", False):
                    self._held += 1
                logger.info("still on hold (no answer in that line): staying quiet")
                return
            if not getattr(frame, "speculation", False):
                self._held = 0
            if not getattr(frame, "speculation", False):
                self._acked = False
                self._add_calendar_check(frame.context, text)
        await self.push_frame(frame, direction)

    def _add_calendar_check(self, context: LLMContext, text: str) -> None:
        """Append the code's calendar check of any proposed time to the callee's last message."""
        if not self._toolbox or not text or "[automatic calendar check" in text:
            return
        note = self._toolbox.precheck(text)
        if not note:
            return
        for m in reversed(context.get_messages()):
            if isinstance(m, dict) and m.get("role") == "user":
                if isinstance(m.get("content"), str):
                    m["content"] = f"{m['content']}\n{note}"
                    logger.info(note)
                break


def build_tools(toolbox: ToolBox, line: "PhoneLine | None" = None) -> list[FunctionSchema]:
    def make_handler(name: str):
        async def handler(params: FunctionCallParams):
            args = dict(params.arguments or {})
            result = toolbox.call(name, args)
            logger.info(f"tool {name}({args}) -> {result}")
            if name == "send_dtmf" and result.get("ok") and line:
                try:
                    await line.dtmf(result["sent"])  # real keypresses on the call
                except Exception as e:
                    logger.warning(f"DTMF failed: {e}")
                    result = {"ok": False, "error": "The keypress couldn't be sent."}
            props = FunctionCallResultProperties(run_llm=False) if name in SILENT_AFTER else None
            await params.result_callback(result, properties=props)
            if name == "end_call":
                # Downstream EndWorkerFrame flushes queued audio (the goodbye) before closing.
                await params.llm.push_frame(EndWorkerFrame(reason="end_call"))

        return handler

    return [
        FunctionSchema(
            name=spec["name"],
            description=spec["description"],
            properties=spec["properties"],
            required=spec["required"],
            handler=make_handler(spec["name"]),
        )
        for spec in TOOL_SPECS
    ]


async def run(
    scenario_path: str,
    voice_override: str | None = None,
    reset: bool = False,
    provider: str | None = None,
    model: str | None = None,
    tts_provider: str | None = None,
    calendar: str | None = None,
    phone: bool = False,
    iphone: str | None = None,
) -> None:
    cfg = Config.load().with_llm(provider, model)
    try:
        scenario, cal = calendars.prepare(cfg, scenario_path, calendar, reset=reset)
    except GoogleNotConnected as e:
        raise SystemExit(str(e))
    session = CallSession(cfg, scenario, cal)
    toolbox = ToolBox(session)
    lang = languages.get(scenario.language)
    voice, pocket_model = languages.resolve_voice(lang, voice_override)
    if voice == lang.builtin_voice and not voice_override:
        logger.warning(f"No cloned {lang.code} voice found at {lang.voice_file}; using built-in voice '{voice}'.")
    session.log(
        "system", event="start", scenario=scenario.id, language=lang.code,
        model=f"{cfg.llm_provider}/{cfg.llm_model}", voice=voice, pocket_model=pocket_model,
        calendar=calendars.describe(cal),
    )
    logger.info(f"Calendar: {calendars.describe(cal)}")

    if iphone:
        from .telephony.iphone import IPhoneLine

        line = IPhoneLine(cfg, session, iphone)
    else:
        line = PhoneLine(cfg, session) if phone else None
    if line:
        await line.check()  # fail fast: Asterisk down / softphone not connected
        transport = line.transport
    else:
        from pipecat.transports.local.audio import LocalAudioTransport, LocalAudioTransportParams

        transport = LocalAudioTransport(
            LocalAudioTransportParams(
                audio_in_enabled=True,
                audio_out_enabled=True,
                input_device_index=cfg.input_device_index,
                output_device_index=cfg.output_device_index,
            )
        )

    stt = PromptedWhisperMLX(
        initial_prompt=whisper_prompt(scenario),
        settings=WhisperSTTServiceMLX.Settings(model=cfg.whisper_model, language=PIPECAT_LANG[lang.code]),
    )

    llm = build_llm(cfg)

    # voice engine: --tts > the scenario's own `tts` > TTS_PROVIDER in .env
    engine = tts_provider or scenario.tts or cfg.tts_provider
    tts = build_tts(cfg, lang, voice, pocket_model) if engine == "elevenlabs" else None
    session.log("system", event="voice", engine=engine,
                voice=cfg.elevenlabs_voices.get(lang.code, "")[:6] + "…" if engine == "elevenlabs" else voice)
    if tts is None:
        logger.info(f"Loading Pocket-TTS '{pocket_model}' with voice {voice}... first run downloads weights.")
    tts = tts or PocketTTS(
        pocket_model=pocket_model,
        tts_mode=cfg.tts_mode,
        settings=PocketTTSService.Settings(voice=voice, language=PIPECAT_LANG[lang.code]),
    )

    async def _no_narration(text: str, _type) -> str:
        return fix_weekdays(strip_narration(text, lang.code), lang.code, scenario.window_start)

    tts.add_text_transformer(_no_narration)

    system_prompt = build_system_prompt(cfg, scenario)
    try:
        secs = await asyncio.to_thread(prewarm_prompt, cfg, system_prompt)
        logger.info(f"Model + prompt warmed up in {secs:.1f}s")
    except Exception as e:  # never block the call on this
        logger.warning(f"Prompt warm-up failed ({e}); first turn will be slower")

    context = LLMContext(
        messages=[{"role": "system", "content": system_prompt}],
        tools=build_tools(toolbox, line),
    )
    user_agg, assistant_agg = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(
            # start_secs: speech must last this long to count (and to interrupt the agent), so a cough,
            # an "mm" or line noise doesn't cut the agent off mid-sentence.
            vad_analyzer=SileroVADAnalyzer(
                params=VADParams(stop_secs=cfg.vad_stop_secs, start_secs=cfg.vad_start_secs)
            ),
        ),
    )

    # --- filler while a calendar tool runs (once per callee turn) ---
    filler_state = {"said": False}

    @llm.event_handler("on_function_calls_started")
    async def _on_tools(_llm, function_calls):
        if filler_state["said"] or not any(fc.function_name in FILLER_AFTER for fc in function_calls):
            return
        filler_state["said"] = True
        await llm.push_frame(TTSSpeakFrame(FILLER[lang.code], append_to_context=False))

    @user_agg.event_handler("on_user_turn_started")
    async def _on_user_starts(_agg, *args):
        filler_state["said"] = False

    # --- transcript logging ---
    @user_agg.event_handler("on_user_turn_message_added")
    async def _on_callee(_agg, message):
        session.log_turn("callee", message.content)
        print(f"\n\033[36mCALLEE:\033[0m {message.content}")

    @assistant_agg.event_handler("on_assistant_turn_stopped")
    async def _on_agent(_agg, message):
        toolbox.note_agent(message.content or "")  # day in focus + times we offered
        session.log_turn("agent", message.content, interrupted=message.interrupted)
        tag = " (interrupted)" if message.interrupted else ""
        print(f"\033[33mAGENT{tag}:\033[0m {message.content}")
        # Booking fallback: the business confirmed the slot we checked, but no book_event was made.
        if session.callee_lines and toolbox.maybe_auto_book(session.callee_lines[-1]):
            print("  \033[90m[auto-booked the slot the business confirmed]\033[0m")
        # Hang-up fallback: after a booking/escalation and a goodbye, end even without end_call.
        if not toolbox.ended and toolbox.has_result() and is_farewell(message.content or "", lang.code):
            toolbox.auto_end()
            print("  \033[90m[auto hang-up in 4 s]\033[0m")

            async def _hang_up():
                await asyncio.sleep(4)  # let the goodbye play and the callee answer
                await task.queue_frame(EndFrame())

            asyncio.get_running_loop().create_task(_hang_up())

    latency = UserBotLatencyObserver()

    @latency.event_handler("on_latency_measured")
    async def _on_latency(_obs, seconds: float):
        session.record_latency(seconds)
        colour = "32" if seconds < 1.5 else "31"
        print(f"\033[{colour}m  ⏱  {seconds:.2f}s\033[0m")

    tap_in, tap_out = line.monitor_taps() if iphone else (None, None)
    pipeline = Pipeline(
        [p for p in [
            transport.input(),
            tap_in,
            stt,
            user_agg,
            HoldGate(lang.code, opening_line(cfg, replace(scenario, opening=toolbox.checked_opening(scenario.opening))), toolbox),
            llm,
            tts,
            tap_out,
            transport.output(),
            assistant_agg,
        ] if p is not None]
    )

    task = PipelineTask(
        pipeline,
        params=PipelineParams(
            enable_metrics=True, enable_usage_metrics=True,
            **({"audio_in_sample_rate": 16000, "audio_out_sample_rate": 16000} if phone and not iphone else {}),
        ),
        observers=[latency],
        idle_timeout_secs=600 if line else 180,  # on the phone, hold music can last a while
    )

    if line and iphone:
        line.attach(task, toolbox)
        print(f"\n=== Real call through your iPhone to {iphone} ({scenario.business_name}). Ctrl+C hangs up. ===\n")
    elif line:
        line.attach(task, toolbox)
        print(
            f"\n=== Phone call: ringing {cfg.phone_endpoint}. Answer it as '{scenario.business_name}' "
            f"(e.g. '{GREETING[lang.code]}, {scenario.business_name}'), in {lang.code}. Ctrl+C to stop. ===\n"
        )
    else:
        print(
            f"\n=== Role-play: you are '{scenario.business_name}'. Answer like a receptionist "
            f"(e.g. '{GREETING[lang.code]}, {scenario.business_name}'), in {lang.code}. Ctrl+C to stop. ===\n"
        )
    try:
        await PipelineRunner(handle_sigint=True).run(task)
    finally:
        if line:
            await line.close()
        path = session.finish()
        print(f"\nOutcome: {session.outcome or 'unfinished'}")
        if session.summary:
            print(f"Summary: {session.summary}")
        print(f"Logs:    {path.parent}")


def cli() -> None:
    ap = argparse.ArgumentParser(description="Voice call: mic/speakers, or a phone call with --phone")
    ap.add_argument("scenario", help="path to a scenario .toml (see scenarios/)")
    ap.add_argument("--voice", help="override the voice: a .wav, .safetensors or built-in name ('rafael', 'giovanni')")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--reset", action="store_true", help="reset the mock calendar to the seed first")
    ap.add_argument("--provider", help="ollama (default) | anthropic | openai | openrouter | custom")
    ap.add_argument("--model", help="model name for that provider")
    ap.add_argument("--tts", choices=["pocket", "elevenlabs"], help="voice engine (default: TTS_PROVIDER in .env)")
    ap.add_argument("--calendar", choices=calendars.BACKENDS, help="mock (practice) | google (your real calendar)")
    ap.add_argument("--phone", action="store_true",
                    help="call through the phone system (Asterisk + your softphone) instead of mic/speakers")
    ap.add_argument("--iphone", metavar="NUMBER",
                    help="REAL call to NUMBER through your iPhone (Mac Phone app + BlackHole audio)")
    args = ap.parse_args()
    logger.remove()
    logger.add(sys.stderr, level="DEBUG" if args.verbose else "INFO")
    asyncio.run(run(args.scenario, args.voice, args.reset, args.provider, args.model, args.tts, args.calendar,
                    args.phone, args.iphone))


if __name__ == "__main__":
    cli()
