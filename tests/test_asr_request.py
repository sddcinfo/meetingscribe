"""Tests for the unified ASR request dispatcher.

Pins the contract that:

1. ``transport="chat"`` posts to ``/v1/chat/completions`` with the
   chat-style multimodal payload (the long-standing production path).
2. ``transport="transcriptions"`` posts to ``/v1/audio/transcriptions``
   with the multipart form payload + the ``language`` parameter mapped
   to the full English name vLLM expects.
3. Both transports parse the response through ``_parse_qwen3_asr_response``,
   so the ``(text, language)`` tuple they return is shape-identical.
4. ISO-639-1 language codes are accepted and mapped to full names
   (``"ja"`` → ``"Japanese"``); already-full names pass through;
   unknown codes are dropped (no `language` field added).

These tests use httpx.MockTransport so they don't need a live vLLM.
"""

from __future__ import annotations

import json

import httpx
import pytest

from meeting_scribe.asr_request import (
    _language_to_endpoint_code,
    encode_pcm16_to_wav_b64,
    transcribe_audio_chunk,
)


def test_language_to_endpoint_code_accepts_iso() -> None:
    """ISO codes pass through (vLLM 0.20 transcriptions endpoint
    rejects full English names with HTTP 400; ISO is what's accepted)."""
    assert _language_to_endpoint_code("ja") == "ja"
    assert _language_to_endpoint_code("en") == "en"
    assert _language_to_endpoint_code("zh") == "zh"


def test_language_to_endpoint_code_reverse_maps_full_name() -> None:
    """Backward compat: if a caller passes a full English name, normalise
    it back to the ISO code so the endpoint still accepts the request."""
    assert _language_to_endpoint_code("Japanese") == "ja"
    assert _language_to_endpoint_code("japanese") == "ja"
    assert _language_to_endpoint_code("English") == "en"


def test_language_to_endpoint_code_drops_unknown() -> None:
    assert _language_to_endpoint_code(None) is None
    assert _language_to_endpoint_code("") is None
    assert _language_to_endpoint_code("xx") is None
    assert _language_to_endpoint_code("Klingon") is None


def test_encode_pcm16_to_wav_b64_round_trip() -> None:
    """WAV framing must produce a valid base64 string with the RIFF
    header so vLLM accepts it. Smoke-test by decoding + checking
    structure."""
    import base64

    pcm = b"\x00\x00" * 16000  # 1s of silence at 16kHz mono int16
    b64 = encode_pcm16_to_wav_b64(pcm, sample_rate=16000)
    wav = base64.b64decode(b64)
    assert wav[:4] == b"RIFF"
    assert wav[8:12] == b"WAVE"


@pytest.mark.asyncio
async def test_transcribe_chat_posts_to_chat_completions() -> None:
    """``transport="chat"`` must POST to /v1/chat/completions with
    the input_audio multimodal payload shape the live backend has
    always used."""
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "language Japanese<asr_text>こんにちは"}}],
            },
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        text, lang = await transcribe_audio_chunk(
            client=client,
            asr_url="http://test:8003",
            model="Qwen/Qwen3-ASR-1.7B",
            audio_b64="AAA=",
            system_prompt="Transcribe.",
            transport="chat",
            max_tokens=512,
        )

    assert captured["url"] == "http://test:8003/v1/chat/completions"
    assert captured["body"]["model"] == "Qwen/Qwen3-ASR-1.7B"
    assert captured["body"]["messages"][0]["role"] == "system"
    assert captured["body"]["messages"][1]["content"][0]["type"] == "input_audio"
    # NO language field on the chat path - only the transcriptions
    # endpoint accepts it; chat-completions silently ignores it. We
    # deliberately omit it so the request body stays minimal.
    assert "language" not in captured["body"]
    assert text == "こんにちは"
    assert lang == "ja"


@pytest.mark.asyncio
async def test_transcribe_transcriptions_posts_to_audio_transcriptions() -> None:
    """``transport="transcriptions"`` must POST to /v1/audio/transcriptions
    as multipart/form-data with model + temperature + language (when set)."""
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["content_type"] = request.headers.get("content-type", "")
        captured["body"] = request.content  # bytes
        return httpx.Response(
            200,
            json={"text": "language Japanese<asr_text>こんにちは"},
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        text, lang = await transcribe_audio_chunk(
            client=client,
            asr_url="http://test:8003",
            model="Qwen/Qwen3-ASR-1.7B",
            audio_b64="AAA=",
            transport="transcriptions",
            language="ja",
        )

    assert captured["url"] == "http://test:8003/v1/audio/transcriptions"
    assert captured["content_type"].startswith("multipart/form-data")
    body_text = captured["body"].decode("latin-1")  # multipart, mostly ascii
    # vLLM 0.20's transcriptions endpoint rejects full names with HTTP
    # 400 ("Unsupported language: 'Japanese'. Must be one of ['af',
    # 'ar', ..., 'ja', ...]"). Send the ISO-639-1 code - the model's
    # get_generation_prompt still bakes the right assistant prefix.
    assert 'name="language"' in body_text
    # The body should contain ``ja`` as the language code, surrounded
    # by the multipart boundary's CRLF - the broader 'Japanese' string
    # must NOT appear (would be the pre-2026-05-20-23:00 wire format).
    assert "\r\n\r\nja\r\n" in body_text
    assert "Japanese" not in body_text
    assert 'name="model"' in body_text
    assert "Qwen/Qwen3-ASR-1.7B" in body_text
    assert text == "こんにちは"
    assert lang == "ja"


@pytest.mark.asyncio
async def test_transcribe_transcriptions_omits_language_when_unknown() -> None:
    """No `language` form field when the language code isn't a known
    mapping - let the model auto-detect."""
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.content
        return httpx.Response(200, json={"text": "Hello"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        await transcribe_audio_chunk(
            client=client,
            asr_url="http://test:8003",
            model="Qwen/Qwen3-ASR-1.7B",
            audio_b64="AAA=",
            transport="transcriptions",
            language="xx",  # unknown
        )

    body_text = captured["body"].decode("latin-1")
    assert 'name="language"' not in body_text


@pytest.mark.asyncio
async def test_transcribe_unknown_transport_raises_value_error() -> None:
    """Any future caller passing a typo'd transport name fails loud."""
    async with httpx.AsyncClient() as client:
        with pytest.raises(ValueError, match="unknown asr transport"):
            await transcribe_audio_chunk(
                client=client,
                asr_url="http://test:8003",
                model="Qwen/Qwen3-ASR-1.7B",
                audio_b64="AAA=",
                transport="websocket",  # type: ignore[arg-type]
            )


@pytest.mark.asyncio
async def test_transcribe_chat_includes_priority_when_set() -> None:
    """Live ASR sets priority=-20 for SLA preemption - must round-trip."""
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        await transcribe_audio_chunk(
            client=client,
            asr_url="http://test:8003",
            model="x",
            audio_b64="AAA=",
            transport="chat",
            priority=-20,
        )

    assert captured["body"]["priority"] == -20


@pytest.mark.asyncio
async def test_transcribe_chat_omits_priority_when_none() -> None:
    """priority is optional; benchmarks don't set it."""
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        await transcribe_audio_chunk(
            client=client,
            asr_url="http://test:8003",
            model="x",
            audio_b64="AAA=",
            transport="chat",
        )

    assert "priority" not in captured["body"]


@pytest.mark.asyncio
async def test_transcribe_chat_includes_seed_when_set() -> None:
    """seed must round-trip into the chat body so reruns are
    byte-comparable. Required for the JA↔EN translation-quality plan's
    R-mode determinism (Phase 0.2a)."""
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        await transcribe_audio_chunk(
            client=client,
            asr_url="http://test:8003",
            model="x",
            audio_b64="AAA=",
            transport="chat",
            seed=42,
        )

    assert captured["body"]["seed"] == 42


@pytest.mark.asyncio
async def test_transcribe_chat_omits_seed_when_none() -> None:
    """seed is optional; default behaviour leaves the field off the
    request entirely (vLLM falls back to its own RNG)."""
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        await transcribe_audio_chunk(
            client=client,
            asr_url="http://test:8003",
            model="x",
            audio_b64="AAA=",
            transport="chat",
        )

    assert "seed" not in captured["body"]


@pytest.mark.asyncio
async def test_transcribe_chat_honours_temperature_override() -> None:
    """Temperature is plumbed through the chat-body verbatim so callers
    can A/B (default 0.01, plan overrides to 0.0 for max determinism)."""
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        await transcribe_audio_chunk(
            client=client,
            asr_url="http://test:8003",
            model="x",
            audio_b64="AAA=",
            transport="chat",
            temperature=0.0,
        )

    assert captured["body"]["temperature"] == 0.0
