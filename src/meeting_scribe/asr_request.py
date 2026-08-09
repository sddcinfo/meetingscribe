"""Unified Qwen3-ASR request helper - single dispatch point for every caller.

Also exports the **rolling-history language hint** policy used by
Phase 2 of the upgrade plan. When the transcriptions endpoint is in
play (``transport="transcriptions"``), the caller can pass the recent
N segment languages (deque-like) AND the meeting pair, and
:func:`pick_language_hint` returns the per-segment hint to pin via the
``language=`` parameter. The first few segments of a meeting return
``None`` (auto-detect), so the rolling history can populate before we
start pinning.

Pre-Phase-1.5 the live ASR backend, the reprocess pipeline, and the
two bench scripts each POST'd directly to ``/v1/chat/completions``
with their own hand-rolled payloads. That made it impossible to A/B
the `/v1/audio/transcriptions` endpoint (Phase 2 of the upgrade plan)
because the benchmark surfaces would silently keep measuring the old
chat-completions path. This module is the single dispatch point: live
backend, reprocess, and perf_baseline all call
:func:`transcribe_audio_chunk` and the ``transport`` parameter
selects between the two endpoints.

The two endpoints differ in how the language hint is communicated to
the model:

* **chat-completions** - language flows only through the system prompt.
  No per-request `language` field on the payload. This is the
  long-standing transport.
* **transcriptions** - the OpenAI-compatible `/v1/audio/transcriptions`
  endpoint accepts a top-level ``language`` parameter that vLLM's
  ``Qwen3ASR.get_generation_prompt`` bakes into the assistant prefix
  server-side (``language {full_name}<asr_text>``). This is the
  Qwen-team-acknowledged lever for pinning the output language -
  documented in QwenLM/Qwen3-ASR#71 and #93.

Both paths share the response parser (``_parse_qwen3_asr_response``),
so callers downstream of this helper don't need to care which
transport carried the bytes.
"""

from __future__ import annotations

import base64
import io
import logging
import wave
from typing import Literal

import httpx

from meeting_scribe.backends.asr_filters import _parse_qwen3_asr_response

logger = logging.getLogger(__name__)


Transport = Literal["chat", "transcriptions"]


# Mapping from ISO-639-1 to the language name Qwen3-ASR (via vLLM)
# accepts on /v1/audio/transcriptions. Keep in sync with the Qwen3-ASR
# `supported_languages` map upstream.
_ISO_TO_FULL_NAME: dict[str, str] = {
    "en": "English",
    "ja": "Japanese",
    "zh": "Chinese",
    "ko": "Korean",
    "nl": "Dutch",
    "de": "German",
    "fr": "French",
    "es": "Spanish",
    "it": "Italian",
    "pt": "Portuguese",
    "ru": "Russian",
    "sv": "Swedish",
    "da": "Danish",
    "fi": "Finnish",
    "pl": "Polish",
    "tr": "Turkish",
    "ar": "Arabic",
    "vi": "Vietnamese",
    "th": "Thai",
    "id": "Indonesian",
}


def _language_to_endpoint_code(language: str | None) -> str | None:
    """Normalise the caller's language hint to the ISO-639-1 code that
    vLLM's ``/v1/audio/transcriptions`` actually accepts.

    Empirical (2026-05-20 probe against the live vLLM 0.20 backend):
    the endpoint rejects full English names with ``400 Bad Request:
    "Unsupported language: 'Japanese'. Must be one of ['af', 'ar', ...,
    'ja', ...]"``. The README / docs (QwenLM#71 etc.) suggest passing
    the full name and rely on the model's
    ``get_generation_prompt`` to bake it into the assistant prefix,
    but vLLM rejects at the endpoint validator BEFORE it ever reaches
    the model. We send the ISO code; vLLM accepts it and the model
    still gets the language-conditioned prefix on the back-end.

    Accepts either the ISO code itself (``"ja"``) or a known full
    name (``"Japanese"``). Unknown values map to None so the request
    falls back to auto-detect rather than 400'ing.
    """
    if not language:
        return None
    lower = language.lower().strip()
    # Already an ISO code we know about.
    if lower in _ISO_TO_FULL_NAME:
        return lower
    # Full English name we recognise - reverse-map to the ISO code.
    for iso, full in _ISO_TO_FULL_NAME.items():
        if full.lower() == lower:
            return iso
    return None  # Unknown - let the endpoint auto-detect.


# Rolling-history-hint policy constants (Phase 2 of the upgrade plan).
# Sized to match the live backend's deque(maxlen=8) so the live + reprocess
# paths agree on the policy.

# Skip pinning for the first N segments of a meeting. With NO history, the
# only signal we have is the meeting pair - pinning a guess wrong is
# strictly worse than letting the model auto-detect. After N segments we
# have enough evidence to commit.
LANGUAGE_HINT_WARMUP_SEGMENTS = 5

# Required margin for the rolling-history mode to be considered "decided".
# Out of the last 8 segments: ≥ this many in language X → pin X.
LANGUAGE_HINT_MIN_MAJORITY = 3


# Languages where pinning via the transcriptions endpoint is known to be
# UNSAFE on vLLM 0.20. Empirically (Phase 2 A/B run, 2026-05-20):
# reprocessing a monolingual-EN meeting with ``language=English`` set on
# every chunk caused vLLM's ``/v1/audio/transcriptions`` to return empty
# text for EVERY chunk - the meeting's journal was wiped to 0 segments.
# Bilingual (en/ja) meetings WORK for the warmup window and for
# rolling-history modes that settle on ``ja`` (eaa94736 + add902a3
# verified). They would BREAK for the same reason as monolingual EN
# if the rolling history settled on ``en`` and we pinned ``language=English``
# every chunk - e.g. an EN-heavy en/ja meeting like 99388f1d. So
# the gate suppresses BOTH monolingual-EN pinning AND bilingual
# rolling-history-mode-EN; bilingual + mode-JA / mode-unknown / warmup
# still pin where pinning is known-good.
#
# Once the underlying bug is investigated (vLLM upstream vs Qwen3-ASR
# prefix-handling vs our request-format), drop this gate.
_HINT_UNSAFE_LANGUAGES: frozenset[str] = frozenset({"en"})


def pick_language_hint(
    recent_languages: list[str] | tuple[str, ...] | None,
    meeting_pair: list[str] | tuple[str, ...] | None,
) -> str | None:
    """Return the per-segment language hint to pin, or None.

    Policy (matches the Phase 2 spec in the upgrade plan, with the
    2026-05-20 monolingual-EN safety gate):

    1. Monolingual meeting → return that one language unconditionally
       UNLESS it's an `_HINT_UNSAFE_FOR_MONOLINGUAL` code (currently
       just ``en``). For unsafe codes, return None so the
       transcriptions endpoint auto-detects rather than crashing on
       the language hint.
    2. Bilingual meeting AND we have < LANGUAGE_HINT_WARMUP_SEGMENTS of
       history → return None. Let the model auto-detect; populate
       history.
    3. Bilingual meeting AND mode of the last 8 segments hits the
       LANGUAGE_HINT_MIN_MAJORITY threshold → return that language.
       Code-switched meetings will flip back and forth as the rolling
       window catches up; this is intentional - the lag is bounded.
    4. Otherwise → return None. The model decides; we keep watching.

    Inputs are deliberately plain types (list / tuple) so reprocess
    can build the history fresh from already-emitted segments without
    coupling to the live backend's ``deque``.
    """
    if not meeting_pair:
        return None
    pair = [c.lower() for c in meeting_pair if c]
    if not pair:
        return None
    if len(pair) == 1:
        only = pair[0]
        if only in _HINT_UNSAFE_LANGUAGES:
            return None
        return only

    history = [lang.lower() for lang in (recent_languages or []) if isinstance(lang, str) and lang]
    if len(history) < LANGUAGE_HINT_WARMUP_SEGMENTS:
        return None

    # Count only languages that are actually in the meeting pair -
    # garbage / "unknown" / out-of-pair tags don't drive the decision.
    counts: dict[str, int] = {}
    for lang in history:
        if lang in pair:
            counts[lang] = counts.get(lang, 0) + 1

    if not counts:
        return None

    top_lang, top_count = max(counts.items(), key=lambda kv: kv[1])
    if top_count >= LANGUAGE_HINT_MIN_MAJORITY:
        if top_lang in _HINT_UNSAFE_LANGUAGES:
            # Mode is an unsafe pin (currently just ``en``) - let the
            # endpoint auto-detect rather than wiping the meeting.
            return None
        return top_lang
    return None


def encode_pcm16_to_wav_b64(pcm: bytes, sample_rate: int = 16_000) -> str:
    """Wrap raw int16 mono PCM bytes in a WAV container and base64-encode.

    Centralised so reprocess + bench + live backend agree on the byte
    framing they send.
    """
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return base64.b64encode(buf.getvalue()).decode()


async def transcribe_audio_chunk(
    *,
    client: httpx.AsyncClient,
    asr_url: str,
    model: str,
    audio_b64: str,
    system_prompt: str | None = None,
    transport: Transport = "chat",
    language: str | None = None,
    max_tokens: int = 512,
    temperature: float = 0.01,
    seed: int | None = None,
    priority: int | None = None,
    timeout: float = 30.0,
) -> tuple[str, str | None]:
    """Send one audio chunk to Qwen3-ASR and return ``(text, language)``.

    ``transport``:
        * ``"chat"`` (default, current production): POST to
          ``{asr_url}/v1/chat/completions``. Language hints flow ONLY
          through ``system_prompt``. No ``language`` field on the body.
        * ``"transcriptions"``: POST to ``{asr_url}/v1/audio/transcriptions``.
          ``language`` (if provided) is mapped to a full English name
          via ``_language_to_endpoint_code`` and sent as the top-level
          ``language`` field (ISO-639-1 code), which vLLM bakes into
          the assistant prefix server-side.

    The two transports otherwise share: model id, audio payload
    (base64-encoded WAV from ``encode_pcm16_to_wav_b64``), the
    ``_parse_qwen3_asr_response`` parser, and the optional ``priority``
    (only honoured on chat-completions where vLLM supports it).

    Returns ``(text, language)`` where ``text`` is the parsed
    transcript and ``language`` is the language tag Qwen3-ASR returned
    (``"en"``, ``"ja"``, etc., or ``"unknown"`` if the response didn't
    carry the ``<asr_text>`` prefix). The caller is responsible for
    routing the result through ``language_correction`` or any other
    post-processing.

    Raises ``httpx.HTTPStatusError`` on non-2xx responses; the caller
    is responsible for the retry / drop policy.
    """
    if transport == "chat":
        body: dict = {
            "model": model,
            "messages": [
                *([{"role": "system", "content": system_prompt}] if system_prompt else []),
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_audio",
                            "input_audio": {"data": audio_b64, "format": "wav"},
                        },
                    ],
                },
            ],
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if seed is not None:
            body["seed"] = seed
        if priority is not None:
            body["priority"] = priority

        resp = await client.post(
            f"{asr_url}/v1/chat/completions",
            json=body,
            timeout=timeout,
        )
        resp.raise_for_status()
        raw = resp.json()["choices"][0]["message"]["content"].strip()
        return _parse_qwen3_asr_response(raw)

    if transport == "transcriptions":
        # vLLM's OpenAI-compatible /v1/audio/transcriptions expects a
        # multipart-form upload (`file=` + `model=` + optional
        # `language=`/`temperature=`/`prompt=`). vLLM accepts a base64
        # data: URI in `file=`; alternatively the raw bytes can be
        # uploaded as a multipart blob. We decode + re-upload as bytes
        # because that's the documented stable contract.
        wav_bytes = base64.b64decode(audio_b64)
        files: dict = {
            "file": ("audio.wav", wav_bytes, "audio/wav"),
        }
        data: dict[str, str] = {
            "model": model,
            "temperature": str(temperature),
        }
        endpoint_code = _language_to_endpoint_code(language)
        if endpoint_code:
            data["language"] = endpoint_code
        # NOTE: do NOT forward ``system_prompt`` via the ``prompt`` form
        # field. The earlier code did, on the theory that vLLM's
        # transcriptions endpoint accepted ``prompt`` as the system-prompt
        # equivalent - that's documented for OpenAI's endpoint but
        # empirically vLLM 0.20 returns 400 Bad Request when ``prompt``
        # is set to the multi-line transcription instruction that the
        # live backend builds via ``VllmASRBackend._build_system_prompt``.
        # The reprocess path NEVER passed ``system_prompt`` and stays
        # green; the live path 400'd until this gate landed (2026-05-20
        # live-activation rollback). The language hint already carries
        # the meaningful per-request information for transcriptions -
        # the model's get_generation_prompt bakes in the right assistant
        # prefix server-side. Drop this comment + revisit ``prompt``
        # forwarding when the upstream issue is resolved.

        resp = await client.post(
            f"{asr_url}/v1/audio/transcriptions",
            files=files,
            data=data,
            timeout=timeout,
        )
        resp.raise_for_status()
        body_json = resp.json()
        # OpenAI-compatible endpoint returns {"text": "..."} where the
        # text either includes the `language X<asr_text>...` prefix or
        # has already been stripped by vLLM's post_process_output. The
        # parser handles both cases.
        text = str(body_json.get("text", "")).strip()
        return _parse_qwen3_asr_response(text)

    raise ValueError(f"unknown asr transport: {transport!r}")
