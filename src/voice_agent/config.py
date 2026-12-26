from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    api_key: str = ""
    api_host: str = "127.0.0.1"
    api_port: int = 8000

    audiosocket_host: str = "127.0.0.1"
    audiosocket_port: int = 9092

    brain: Literal["scripted", "openai"] = "scripted"
    openai_api_key: str = ""
    realtime_model: str = "gpt-realtime-2.1"

    tts: Literal["tone", "espeak", "openai"] = "tone"
    tts_model: str = "gpt-4o-mini-tts"
    tts_voice: str = "alloy"

    ami_host: str = "127.0.0.1"
    ami_port: int = 5038
    ami_username: str = "voice-agent"
    ami_secret: str = ""
    dial_template: str = "Local/{number}@outbound"

    # Comma-separated number prefixes that may be dialled. Empty means none.
    allowed_prefixes: str = ""
    max_concurrent_calls: int = 5
    # A prepared call that nobody answered is dropped after this many seconds.
    prepared_ttl: float = 90.0

    catalog_path: Path = Path("data/catalog.json")
    database_path: Path = Path("calls.db")
    record_calls: bool = False
    recordings_dir: Path = Path("recordings")

    @property
    def prefixes(self) -> tuple[str, ...]:
        return tuple(p.strip().lstrip("+") for p in self.allowed_prefixes.split(",") if p.strip())

    def check(self) -> None:
        """Refuse to start in an unsafe or unusable configuration."""
        if not self.api_key:
            raise SystemExit("API_KEY is not set: the API can place calls, so it never runs open.")
        if "openai" in (self.brain, self.tts) and not self.openai_api_key:
            raise SystemExit("OPENAI_API_KEY is required when BRAIN or TTS is 'openai'.")
