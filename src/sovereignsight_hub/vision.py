"""Send a fetched image to a GB10 vision-language model (describe / identify).

The vision leg of workstream D: once an image is fetched off the glasses, hand
it to a local VL model for describe / identify / photo-translate, and return the
text to the hub (for display on the lens or TTS out the speaker).

No stable meeting-scribe VL endpoint exists today: meeting-scribe serves Qwen3
ASR + translation (``/v1/chat/completions``) and TTS (``/v1/audio/speech``), not
a vision model, and aidp's vision tower is an embedding model for retrieval, not
a describe/VQA chat endpoint. So this defines a pluggable :class:`VisionClient`
with a :class:`FakeVisionClient` for offline/tests and a :class:`Gb10VisionClient`
for the INTENDED wiring: an OpenAI-compatible ``/v1/chat/completions`` served by
a vLLM Qwen3-VL (or equivalent) brought up as its own k3s service, dialed by a
pinned ClusterIP the same way ASR/TTS are. The image rides as a base64 ``data:``
URI in the standard multimodal message shape, so any OpenAI-compatible VL server
works unchanged. ``httpx`` is imported lazily so this module (and the fake) load
with no network dependency.
"""

from __future__ import annotations

import base64
import logging
from dataclasses import dataclass
from typing import Protocol

logger = logging.getLogger(__name__)

DEFAULT_DESCRIBE_PROMPT = "Describe what is shown in this image in one or two sentences."
DEFAULT_IDENTIFY_PROMPT = "Identify the main object or text in this image. Be concise."


@dataclass
class VisionResult:
    """The VL model's answer plus which model produced it."""

    text: str
    model: str
    prompt: str = ""


def _guess_media_type(image_bytes: bytes) -> str:
    """Sniff a content type from the image's magic bytes (JPEG/PNG/WebP)."""
    if image_bytes[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if image_bytes[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP":
        return "image/webp"
    return "application/octet-stream"


def image_data_uri(image_bytes: bytes, media_type: str | None = None) -> str:
    """Encode image bytes as a base64 ``data:`` URI for the chat message."""
    mt = media_type or _guess_media_type(image_bytes)
    return f"data:{mt};base64,{base64.b64encode(image_bytes).decode('ascii')}"


class VisionClient(Protocol):
    """A client that turns an image + prompt into a text answer."""

    def describe(
        self, image_bytes: bytes, prompt: str = DEFAULT_DESCRIBE_PROMPT
    ) -> VisionResult: ...


class FakeVisionClient:
    """Offline client: a deterministic answer, no model, no network.

    Used by ``--dry-run`` and tests. Reports the byte size and sniffed media type
    so the wiring (fetch -> encode -> describe -> return) is visible end to end
    without a VL service.
    """

    def __init__(self, *, model: str = "fake-vl", answer: str | None = None) -> None:
        self.model = model
        self._answer = answer
        self.calls: list[tuple[int, str]] = []

    def describe(self, image_bytes: bytes, prompt: str = DEFAULT_DESCRIBE_PROMPT) -> VisionResult:
        self.calls.append((len(image_bytes), prompt))
        text = self._answer or (
            f"[fake-vl] {len(image_bytes)} bytes ({_guess_media_type(image_bytes)}) for prompt: {prompt}"
        )
        return VisionResult(text=text, model=self.model, prompt=prompt)


class Gb10VisionClient:
    """Real client: an OpenAI-compatible VL chat endpoint on the GB10.

    SERVICE PATH, never exercised offline or in tests; needs the VL model up at
    ``vl_url``. ``httpx`` is imported lazily. The request is the standard
    multimodal ``/v1/chat/completions`` with an image ``data:`` URI, so any
    vLLM-served Qwen3-VL / InternVL answers it unchanged.
    """

    def __init__(
        self,
        *,
        vl_url: str,
        model: str = "qwen3-vl",
        max_tokens: int = 512,
        temperature: float = 0.0,
        request_timeout_s: float = 60.0,
    ) -> None:
        self.vl_url = vl_url.rstrip("/")
        self.model = model
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.request_timeout_s = request_timeout_s

    def _body(self, image_bytes: bytes, prompt: str) -> dict:
        return {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": image_data_uri(image_bytes)}},
                    ],
                }
            ],
        }

    def describe(self, image_bytes: bytes, prompt: str = DEFAULT_DESCRIBE_PROMPT) -> VisionResult:
        import httpx

        with httpx.Client(timeout=self.request_timeout_s) as client:
            resp = client.post(
                f"{self.vl_url}/v1/chat/completions", json=self._body(image_bytes, prompt)
            )
            resp.raise_for_status()
            data = resp.json()
        text = data["choices"][0]["message"]["content"]
        logger.info(
            "GB10 VL described %d bytes via %s (%s)", len(image_bytes), self.vl_url, self.model
        )
        return VisionResult(text=text, model=self.model, prompt=prompt)
