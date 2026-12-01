"""Runtime configuration, read from environment / .env."""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent


def _env(name: str, default: str = "") -> str:
    """os.getenv, but an empty value (KEY= in .env) means "not set" and gives the default."""
    v = (os.getenv(name) or "").strip()
    return v if v else default


def _path(p: str) -> Path:
    path = Path(p).expanduser()
    return path if path.is_absolute() else ROOT / path


def _opt_int(name: str) -> int | None:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw else None


# provider -> (base URL, env var holding the API key, default model or None = must set LLM_MODEL)
PROVIDERS = {
    "anthropic": ("https://api.anthropic.com/v1/", "ANTHROPIC_API_KEY", "claude-haiku-4-5-20251001"),
    "openai": ("https://api.openai.com/v1", "OPENAI_API_KEY", None),
    "openrouter": ("https://openrouter.ai/api/v1", "OPENROUTER_API_KEY", None),
    "custom": (None, "LLM_API_KEY", None),  # any OpenAI-compatible server: set LLM_BASE_URL
}


def _provider_settings(provider: str, ollama_url: str, ollama_model: str) -> tuple[str, str, str]:
    if provider == "ollama":
        return ollama_url, "ollama", ollama_model
    if provider not in PROVIDERS:
        raise ValueError(f"LLM_PROVIDER must be ollama or one of {sorted(PROVIDERS)}, got '{provider}'")
    base, key_env, model = PROVIDERS[provider]
    return base or _env("LLM_BASE_URL", ""), _env(key_env), model or ""


@dataclass(frozen=True)
class Config:
    owner_name: str
    owner_phone: str
    timezone: str
    ollama_base_url: str
    ollama_model: str
    llm_provider: str  # "ollama" (local, default) | "anthropic" | "openai" | "openrouter" | "custom"
    llm_model: str
    llm_base_url: str
    llm_api_key: str
    llm_temperature: float
    disable_thinking: bool
    whisper_model: str
    vad_stop_secs: float
    vad_start_secs: float
    tts_mode: str
    tts_provider: str  # "pocket" (local clone, default) | "elevenlabs" (cloud)
    elevenlabs_api_key: str
    elevenlabs_model: str
    elevenlabs_voices: dict
    input_device_index: int | None
    output_device_index: int | None
    logs_dir: Path
    calendar_file: Path
    # --- calendar: "mock" (practice file, default) | "google" (your real Google Calendar) ---
    calendar_backend: str = "mock"
    google_calendar_ids: tuple = ("primary",)  # calendars whose events make you busy
    google_book_calendar: str = "primary"  # where bookings go
    google_write: bool = False  # False = read your real availability but don't save bookings (dry run)
    google_client_file: Path = ROOT / "secrets" / "google_client.json"
    google_token_file: Path = ROOT / "secrets" / "google_token.json"
    # --- phone (phase 3): Asterisk in Docker, see telephony/ and `python -m agent.phone` ---
    phone_endpoint: str = "PJSIP/business"  # who we call: the softphone you answer as "the business"
    ami_host: str = "127.0.0.1"
    ami_port: int = 5038
    ami_user: str = "callagent"
    ami_secret: str = ""
    sip_password: str = ""
    audiosocket_port: int = 9092  # Asterisk streams the call audio to this port on your Mac
    audiosocket_target: str = "host.docker.internal:9092"  # how Asterisk (in Docker) reaches that port

    def llm_extra_body(self) -> dict:
        """Ollama's /v1 endpoint turns a model's thinking off only via reasoning_effort="none".
        Thinking adds seconds of silence before the first word, which kills a phone call."""
        return {"reasoning_effort": "none"} if self.disable_thinking and self.llm_provider == "ollama" else {}

    @property
    def is_local(self) -> bool:
        return self.llm_provider == "ollama"

    def llm_temperature_or_none(self) -> float | None:
        # Recent Claude models reject any temperature below 1 on the OpenAI-compatible endpoint.
        return None if self.llm_provider == "anthropic" else self.llm_temperature

    def chat_kwargs(self) -> dict:
        """Common kwargs for client.chat.completions.create() on any OpenAI-compatible provider."""
        kw: dict = {"model": self.llm_model}
        if self.llm_temperature_or_none() is not None:
            kw["temperature"] = self.llm_temperature
        if self.llm_extra_body():
            kw["extra_body"] = self.llm_extra_body()
        return kw

    def client(self):
        from openai import OpenAI

        return OpenAI(base_url=self.llm_base_url, api_key=self.llm_api_key or "none")

    def with_llm(self, provider: str | None = None, model: str | None = None) -> "Config":
        """Same config, different brain (e.g. --provider anthropic --model claude-haiku-4-5-20251001)."""
        provider = provider or self.llm_provider
        base, key, default_model = _provider_settings(provider, self.ollama_base_url, self.ollama_model)
        if provider == self.llm_provider:
            base, key = self.llm_base_url, self.llm_api_key
            default_model = self.llm_model
        return replace(self, llm_provider=provider, llm_model=model or default_model, llm_base_url=base, llm_api_key=key)

    @classmethod
    def load(cls) -> "Config":
        load_dotenv(ROOT / ".env")
        ollama_url = _env("OLLAMA_BASE_URL", "http://localhost:11434/v1")
        ollama_model = _env("OLLAMA_MODEL", "qwen3:30b-a3b-instruct-2507-q4_K_M")
        provider = _env("LLM_PROVIDER", "ollama").lower()
        base, key, default_model = _provider_settings(provider, ollama_url, ollama_model)
        return cls(
            owner_name=_env("OWNER_NAME", "Alex Rossi"),
            owner_phone=_env("OWNER_PHONE", ""),
            timezone=_env("TIMEZONE", "Europe/Lisbon"),
            ollama_base_url=ollama_url,
            ollama_model=ollama_model,
            llm_provider=provider,
            llm_model=_env("LLM_MODEL") or default_model,
            llm_base_url=_env("LLM_BASE_URL") or base,
            llm_api_key=_env("LLM_API_KEY") or key,
            llm_temperature=float(_env("LLM_TEMPERATURE", "0.3")),
            disable_thinking=_env("DISABLE_THINKING", "true").strip().lower() not in ("0", "false", "no"),
            whisper_model=_env("WHISPER_MODEL", "mlx-community/whisper-large-v3-turbo"),
            # 0.2 is pipecat's recommended value: the smart-turn model decides when a turn really ends.
            vad_stop_secs=float(_env("VAD_STOP_SECS", "0.2")),
            vad_start_secs=float(_env("VAD_START_SECS", "0.3")),
            tts_mode=_env("TTS_MODE", "sentence").strip().lower(),
            tts_provider=_env("TTS_PROVIDER", "pocket").strip().lower(),
            elevenlabs_api_key=_env("ELEVENLABS_API_KEY", ""),
            elevenlabs_model=_env("ELEVENLABS_MODEL", "eleven_flash_v2_5"),
            elevenlabs_voices={
                "it": _env("ELEVENLABS_VOICE_IT", ""),
                "pt": _env("ELEVENLABS_VOICE_PT", ""),
                "en": _env("ELEVENLABS_VOICE_EN", ""),
            },
            input_device_index=_opt_int("INPUT_DEVICE_INDEX"),
            output_device_index=_opt_int("OUTPUT_DEVICE_INDEX"),
            logs_dir=ROOT / "logs",
            calendar_file=ROOT / "data" / "mock_calendar.json",
            calendar_backend=_env("CALENDAR", "mock").lower(),
            google_calendar_ids=tuple(x.strip() for x in _env("GOOGLE_CALENDAR_IDS", "primary").split(",") if x.strip()),
            google_book_calendar=_env("GOOGLE_BOOK_CALENDAR", "primary"),
            google_write=_env("GOOGLE_CALENDAR_WRITE", "false").lower() in ("1", "true", "yes", "on"),
            google_client_file=_path(_env("GOOGLE_CLIENT_FILE", "secrets/google_client.json")),
            google_token_file=ROOT / "secrets" / "google_token.json",
            phone_endpoint=_env("PHONE_ENDPOINT", "PJSIP/business"),
            ami_host=_env("PHONE_AMI_HOST", "127.0.0.1"),
            ami_port=int(_env("PHONE_AMI_PORT", "5038")),
            ami_user=_env("PHONE_AMI_USER", "callagent"),
            ami_secret=_env("PHONE_AMI_SECRET", ""),
            sip_password=_env("PHONE_SIP_PASSWORD", ""),
            audiosocket_port=int(_env("PHONE_AUDIO_PORT", "9092")),
            audiosocket_target=_env("PHONE_AUDIO_TARGET", "host.docker.internal:" + _env("PHONE_AUDIO_PORT", "9092")),
        )
