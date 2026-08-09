"""Minimal async client for Google's Gemini generateContent REST API.

Used by the gemini-xref cross-validation harness to get an independent ASR /
translation read on the gold windows. We talk to the REST endpoint directly
with httpx (already a repo dependency) rather than pulling in the google-genai
SDK: it keeps the dependency surface flat and avoids a new lockfile entry the
security baseline would have to vet.

The key is read from ``GEMINI_API_KEY`` and sent as the ``x-goog-api-key``
header (never in the URL, so it does not land in any request log). Audio is sent
inline as base64 WAV, which is fine for the short reference clips (a few seconds
each, far under the 20 MB inline request cap).
"""

from __future__ import annotations

import asyncio
import os

import httpx

_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"

# Free-tier transient codes worth retrying: 429 rate-limit / quota, 500/503
# backend hiccups. Anything else is a hard failure.
_RETRY_STATUS = frozenset({429, 500, 503})


class GeminiError(RuntimeError):
    """A Gemini request failed (non-retryable status, or retries exhausted)."""


class GeminiClient:
    """Thin async wrapper over generateContent for transcribe / translate."""

    def __init__(
        self,
        model: str = "gemini-3.5-flash",
        api_key: str | None = None,
        *,
        timeout: float = 60.0,
        max_retries: int = 5,
    ) -> None:
        self._model = model
        self._api_key = (api_key or os.environ.get("GEMINI_API_KEY") or "").strip()
        if not self._api_key:
            raise GeminiError(
                "GEMINI_API_KEY not set. Export it (the monorepo .envrc loads it "
                "from the age store) or pass api_key=..."
            )
        self._timeout = timeout
        self._max_retries = max_retries
        self._client: httpx.AsyncClient | None = None

    async def start(self) -> None:
        self._client = httpx.AsyncClient(timeout=self._timeout)

    async def stop(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def __aenter__(self) -> GeminiClient:
        await self.start()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.stop()

    @property
    def model(self) -> str:
        return self._model

    async def _generate(self, parts: list[dict], *, temperature: float = 0.0) -> str:
        """POST one generateContent request, with bounded backoff on 429/5xx."""
        if self._client is None:
            raise GeminiError("GeminiClient used before start()")
        url = f"{_API_BASE}/{self._model}:generateContent"
        headers = {
            "x-goog-api-key": self._api_key,
            "Content-Type": "application/json",
        }
        body = {
            "contents": [{"parts": parts}],
            "generationConfig": {"temperature": temperature},
        }
        delay = 2.0
        last_detail = ""
        for attempt in range(self._max_retries):
            resp = await self._client.post(url, headers=headers, json=body)
            if resp.status_code == 200:
                return self._extract_text(resp.json())
            last_detail = f"{resp.status_code}: {resp.text[:600]}"
            if resp.status_code in _RETRY_STATUS and attempt < self._max_retries - 1:
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60.0)
                continue
            raise GeminiError(f"gemini request failed ({last_detail})")
        raise GeminiError(f"gemini retries exhausted ({last_detail})")

    @staticmethod
    def _extract_text(payload: dict) -> str:
        """Pull the concatenated text out of the first candidate."""
        candidates = payload.get("candidates") or []
        if not candidates:
            feedback = payload.get("promptFeedback")
            raise GeminiError(f"gemini returned no candidates (feedback={feedback})")
        content = candidates[0].get("content") or {}
        parts = content.get("parts") or []
        return "".join(p.get("text", "") for p in parts).strip()

    async def transcribe(self, wav_b64: str, *, lang_hint: str | None = None) -> str:
        """Verbatim transcript of the clip, in whatever language is spoken."""
        prompt = (
            "Transcribe this audio verbatim in the language actually spoken. "
            "Output only the transcript text, with no translation, speaker "
            "labels, timestamps, or commentary."
        )
        if lang_hint:
            prompt += f" The audio is expected to be mostly in {lang_hint}."
        parts = [
            {"text": prompt},
            {"inlineData": {"mimeType": "audio/wav", "data": wav_b64}},
        ]
        return await self._generate(parts)

    async def translate_text(self, text: str, *, source: str = "en", target: str = "ja") -> str:
        """Translate plain text from ``source`` to ``target``."""
        prompt = (
            f"Translate the following {source} text into natural {target}. "
            f"Output only the {target} translation, with no notes or the "
            f"original text.\n\n{text}"
        )
        return await self._generate([{"text": prompt}])

    async def speech_to_translation(
        self, wav_b64: str, *, source: str = "en", target: str = "ja"
    ) -> str:
        """One-shot speech translation: audio in ``source`` to ``target`` text."""
        prompt = (
            f"Listen to this audio and translate the spoken {source} into "
            f"natural {target}. Output only the {target} translation, with no "
            f"transcript or commentary."
        )
        parts = [
            {"text": prompt},
            {"inlineData": {"mimeType": "audio/wav", "data": wav_b64}},
        ]
        return await self._generate(parts)
