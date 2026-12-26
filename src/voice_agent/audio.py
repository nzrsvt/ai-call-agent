"""PCM helpers. Everything is 16-bit little-endian mono."""

import wave
from pathlib import Path

import numpy as np
import soxr


class Resampler:
    """Stateful resampler, so that chunk borders do not click."""

    def __init__(self, src: int, dst: int) -> None:
        self._stream = soxr.ResampleStream(src, dst, 1, dtype="int16") if src != dst else None
        self._odd = b""

    def feed(self, pcm: bytes, last: bool = False) -> bytes:
        # HTTP chunks can split a sample in half.
        pcm = self._odd + pcm
        cut = len(pcm) - len(pcm) % 2
        pcm, self._odd = pcm[:cut], pcm[cut:]
        if self._stream is None:
            return pcm
        return self._stream.resample_chunk(np.frombuffer(pcm, np.int16), last=last).tobytes()


def rms(pcm: bytes) -> float:
    if not pcm:
        return 0.0
    samples = np.frombuffer(pcm, np.int16).astype(np.float32)
    return float(np.sqrt(np.mean(samples**2)))


def write_stereo_wav(path: Path, left: bytes, right: bytes, rate: int) -> None:
    size = max(len(left), len(right)) // 2
    stereo = np.zeros((size, 2), np.int16)
    for channel, pcm in enumerate((left, right)):
        samples = np.frombuffer(pcm, np.int16)
        stereo[: len(samples), channel] = samples
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(2)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(stereo.tobytes())
