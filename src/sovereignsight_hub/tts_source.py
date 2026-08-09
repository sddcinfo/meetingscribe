"""TTS sources: meeting-scribe's synthesis service and an offline fake.

Both yield 16 kHz s16le mono PCM given text, which is exactly what
:class:`opus_encode.OpusTtsEncoder` consumes. meeting-scribe's TTS service is an
OpenAI-compatible endpoint at the ClusterIP ``http://10.96.0.22:8002``:

    POST /v1/audio/speech
    {"model": "qwen3-tts", "input": <text>, "language": <lang>,
     "stream": true, "response_format": "pcm", "voice": <studio voice>, ...}

The response body is raw int16 LE PCM at 24 kHz mono (HTTP chunk boundaries are
arbitrary, so an odd trailing byte is carried across reads). The GO3 header
declares 16 kHz, so we resample 24 kHz -> 16 kHz here before handing PCM to the
encoder. The resampler is a dependency-light linear one (no numpy/scipy); it is
adequate for speech and keeps this package installable without a scientific
stack. ``httpx`` is imported lazily so the module (and the fake source) load with
no network dependency.
"""

from __future__ import annotations

import array
import logging
from collections.abc import Iterator
from typing import Protocol

logger = logging.getLogger(__name__)

_INT16_MIN = -32768
_INT16_MAX = 32767


def _clamp16(value: float) -> int:
    return _INT16_MIN if value < _INT16_MIN else _INT16_MAX if value > _INT16_MAX else round(value)


class LinearResampler:
    """Stateful linear-interpolation resampler for s16le mono, chunk-safe.

    Keeps a small buffer of pending input samples plus a fractional read
    position, so feeding audio in arbitrary chunks yields the same result as one
    shot (within rounding). Assumes a little-endian host (true for the GB10);
    s16le is read/written via ``array('h')``.
    """

    def __init__(self, src_rate: int, dst_rate: int) -> None:
        if src_rate <= 0 or dst_rate <= 0:
            raise ValueError("sample rates must be positive")
        self.src_rate = src_rate
        self.dst_rate = dst_rate
        self.step = src_rate / dst_rate  # input samples consumed per output sample
        self._buf: array.array = array.array("h")
        self._pos = 0.0

    def process(self, pcm: bytes) -> bytes:
        if self.src_rate == self.dst_rate:
            return pcm
        if len(pcm) % 2:
            raise ValueError("s16le PCM must have an even byte length")
        self._buf.frombytes(pcm)
        out: array.array = array.array("h")
        # Interpolation needs buf[i0] and buf[i0 + 1]; stop before the last
        # sample and carry it (and any fractional phase) into the next chunk.
        while self._pos + 1 < len(self._buf):
            i0 = int(self._pos)
            frac = self._pos - i0
            out.append(_clamp16(self._buf[i0] * (1.0 - frac) + self._buf[i0 + 1] * frac))
            self._pos += self.step
        drop = int(self._pos)
        if drop:
            del self._buf[:drop]
            self._pos -= drop
        return out.tobytes()

    def flush(self) -> bytes:
        """Emit the trailing sample(s) once the input stream has ended."""
        if self.src_rate == self.dst_rate or len(self._buf) == 0:
            self._buf = array.array("h")
            self._pos = 0.0
            return b""
        out: array.array = array.array("h")
        while self._pos < len(self._buf):
            i0 = int(self._pos)
            if i0 + 1 < len(self._buf):
                frac = self._pos - i0
                out.append(_clamp16(self._buf[i0] * (1.0 - frac) + self._buf[i0 + 1] * frac))
            else:
                out.append(self._buf[i0])
            self._pos += self.step
        self._buf = array.array("h")
        self._pos = 0.0
        return out.tobytes()


class TtsSource(Protocol):
    """A source that synthesizes text into 16 kHz s16le mono PCM chunks."""

    def synthesize(self, text: str) -> Iterator[bytes]: ...


class MeetingScribeTtsSource:
    """Real source: stream PCM from meeting-scribe's /v1/audio/speech service.

    SERVICE PATH, never exercised offline or in tests: it needs meeting-scribe's
    TTS backend up at ``tts_url``. ``httpx`` is imported lazily so this module
    imports with no dependency. Output is resampled to ``out_sample_rate`` mono.
    """

    def __init__(
        self,
        *,
        tts_url: str,
        voice: str,
        language: str,
        out_sample_rate: int = 16000,
        tts_sample_rate: int = 24000,
        channels: int = 1,
        model: str = "qwen3-tts",
        request_timeout_s: float = 30.0,
    ) -> None:
        self.tts_url = tts_url.rstrip("/")
        self.voice = voice
        self.language = language
        self.out_sample_rate = out_sample_rate
        self.tts_sample_rate = tts_sample_rate
        self.channels = channels
        self.model = model
        self.request_timeout_s = request_timeout_s

    def _body(self, text: str) -> dict:
        return {
            "model": self.model,
            "input": text,
            "language": self.language,
            "stream": True,
            "response_format": "pcm",
            "voice": self.voice,
            # Match meeting-scribe's own request: a fixed seed + zero temperature
            # keep the studio voice constant across utterances.
            "seed": 42,
            "temperature": 0.0,
        }

    def synthesize(self, text: str) -> Iterator[bytes]:
        import httpx

        resampler = LinearResampler(self.tts_sample_rate, self.out_sample_rate)
        residual = bytearray()
        with (
            httpx.Client(timeout=self.request_timeout_s) as client,
            client.stream("POST", f"{self.tts_url}/v1/audio/speech", json=self._body(text)) as resp,
        ):
            resp.raise_for_status()
            for part in resp.iter_bytes():
                if not part:
                    continue
                residual.extend(part)
                take = len(residual) - (len(residual) % 2)
                if take == 0:
                    continue
                chunk = bytes(residual[:take])
                del residual[:take]
                out = resampler.process(chunk)
                if out:
                    yield out
        tail = resampler.flush()
        if tail:
            yield tail
        logger.info("meeting-scribe TTS synthesized %d chars via %s", len(text), self.tts_url)


class FakeTtsSource:
    """Offline source: deterministic 16 kHz s16le PCM sized to the text.

    Used by ``--dry-run`` and by tests. Emits a quiet sawtooth (not silence) so
    the encode/frame path sees non-trivial samples, chunked to mimic streaming.
    No TTS service / numpy / network.
    """

    def __init__(
        self,
        *,
        sample_rate: int = 16000,
        channels: int = 1,
        ms_per_char: int = 60,
        min_ms: int = 200,
        chunk_ms: int = 20,
        amplitude: int = 800,
    ) -> None:
        self.sample_rate = sample_rate
        self.channels = channels
        self.ms_per_char = ms_per_char
        self.min_ms = min_ms
        self.chunk_ms = chunk_ms
        self.amplitude = amplitude

    def synthesize(self, text: str) -> Iterator[bytes]:
        total_ms = max(self.min_ms, len(text) * self.ms_per_char)
        total_samples = int(self.sample_rate * total_ms / 1000)
        chunk_samples = max(1, int(self.sample_rate * self.chunk_ms / 1000))
        emitted = 0
        while emitted < total_samples:
            n = min(chunk_samples, total_samples - emitted)
            buf: array.array = array.array("h")
            for i in range(n):
                phase = (emitted + i) % 160
                buf.append(_clamp16((phase - 80) / 80.0 * self.amplitude))
            emitted += n
            yield buf.tobytes()
