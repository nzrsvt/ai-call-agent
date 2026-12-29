"""Text to 8 kHz PCM. A voice yields audio in chunks as soon as it has any."""

import asyncio
import io
import shutil
import wave
from collections.abc import AsyncIterator
from typing import Protocol

import httpx
import numpy as np

from ..audio import Resampler
from ..audiosocket import SAMPLE_RATE
from ..config import Settings


class TTS(Protocol):
    def stream(self, text: str) -> AsyncIterator[bytes]: ...

    async def close(self) -> None: ...


class ToneTTS:
    """One short beep per word. Deterministic and dependency-free, made for tests."""

    async def stream(self, text: str) -> AsyncIterator[bytes]:
        for word in text.split():
            time = np.arange(int(SAMPLE_RATE * (0.08 + 0.02 * len(word)))) / SAMPLE_RATE
            pitch = 180 + 12 * (sum(map(ord, word)) % 10)
            wave_ = np.sin(2 * np.pi * pitch * time) * np.hanning(len(time)) * 6000
            yield wave_.astype(np.int16).tobytes() + bytes(SAMPLE_RATE // 25 * 2)

    async def close(self) -> None:
        pass


class EspeakTTS:
    """Robotic but offline speech."""

    def __init__(self, voice: str = "en") -> None:
        if not shutil.which("espeak-ng"):
            raise SystemExit("TTS=espeak needs the espeak-ng program. Install it or use TTS=tone.")
        self._voice = voice

    async def stream(self, text: str) -> AsyncIterator[bytes]:
        process = await asyncio.create_subprocess_exec(
            "espeak-ng",
            "-v",
            self._voice,
            "-s",
            "165",
            "--stdin",
            "--stdout",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        try:
            output, _ = await process.communicate(text.encode())
        except asyncio.CancelledError:
            process.kill()
            raise
        with wave.open(io.BytesIO(output)) as wav:
            rate, pcm = wav.getframerate(), wav.readframes(wav.getnframes())
        yield Resampler(rate, SAMPLE_RATE).feed(pcm, last=True)

    async def close(self) -> None:
        pass


class OpenAITTS:
    def __init__(self, api_key: str, model: str, voice: str) -> None:
        self._client = httpx.AsyncClient(
            base_url="https://api.openai.com/v1",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=20,
        )
        self._options = {"model": model, "voice": voice, "response_format": "pcm"}
        if model.startswith("gpt-"):  # older models take no instructions
            self._options["instructions"] = (
                "A friendly phone call. Say clock times as in everyday speech, "
                "for example 17:00 as five p.m., never as seventeen hundred."
            )

    async def stream(self, text: str) -> AsyncIterator[bytes]:
        down = Resampler(24000, SAMPLE_RATE)
        body = {**self._options, "input": text}
        async with self._client.stream("POST", "/audio/speech", json=body) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes():
                if pcm := down.feed(chunk):
                    yield pcm
        yield down.feed(b"", last=True)

    async def close(self) -> None:
        await self._client.aclose()


def create_tts(settings: Settings) -> TTS:
    if settings.tts == "openai":
        return OpenAITTS(settings.openai_api_key, settings.tts_model, settings.tts_voice)
    return EspeakTTS() if settings.tts == "espeak" else ToneTTS()
