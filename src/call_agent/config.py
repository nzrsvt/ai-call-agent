from datetime import timedelta
from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

from .campaigns import Retries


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
    ami_username: str = "call-agent"
    ami_secret: str = ""
    dial_template: str = "Local/{number}@outbound"

    # Comma-separated number prefixes that may be dialled. Empty means none.
    allowed_prefixes: str = ""
    max_concurrent_calls: int = 5
    # A prepared call that nobody answered is dropped after this many seconds.
    prepared_ttl: float = 90.0
    max_call_seconds: float = 600.0

    catalog_path: Path = Path("data/catalog.json")
    # postgresql+psycopg://user:password@host/name
    database_url: str = ""
    # Broker for the background workers.
    redis_url: str = "redis://127.0.0.1:6379/0"

    analysis_model: str = "gpt-5.4-mini"
    retry_busy_minutes: float = 10
    retry_no_answer_minutes: float = 60
    # Results of campaign calls are posted here as signed JSON.
    crm_url: str = ""
    crm_secret: str = ""

    record_calls: bool = False
    recordings_dir: Path = Path("recordings")

    @property
    def prefixes(self) -> tuple[str, ...]:
        return tuple(p.strip().lstrip("+") for p in self.allowed_prefixes.split(",") if p.strip())

    @property
    def retries(self) -> Retries:
        return Retries(
            busy=timedelta(minutes=self.retry_busy_minutes),
            no_answer=timedelta(minutes=self.retry_no_answer_minutes),
        )

    def allows(self, number: str) -> bool:
        return bool(self.prefixes) and number.startswith(self.prefixes)

    def check(self) -> None:
        """Refuse to start in an unsafe or unusable configuration."""
        if not self.api_key:
            raise SystemExit("API_KEY is not set: the API can place calls, so it never runs open.")
        if "openai" in (self.brain, self.tts) and not self.openai_api_key:
            raise SystemExit("OPENAI_API_KEY is required when BRAIN or TTS is 'openai'.")
        if not self.database_url.startswith("postgresql+psycopg://"):
            raise SystemExit("DATABASE_URL must be postgresql+psycopg://user:password@host/name")
        if self.crm_url and not self.crm_secret:
            raise SystemExit("CRM_SECRET is required with CRM_URL: messages are always signed.")
