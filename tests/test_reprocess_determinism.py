"""R-mode determinism plumbing for reprocess.py (Phase 0.2a of the JA↔EN
translation-quality plan).

The plan's Gate T requires A/B reruns to be byte-comparable modulo
vLLM-side jitter, so ``_transcribe_chunk`` and ``_translate_event`` must
honour caller-supplied ``temperature`` / ``seed`` rather than the
prior hard-coded values. These tests pin the wire-level behaviour with
``httpx.MockTransport`` (no live ASR / vLLM dependency).
"""

from __future__ import annotations

import json

import httpx
import pytest

from meeting_scribe.reprocess import _translate_event


@pytest.mark.asyncio
async def test_translate_event_forwards_temperature_override() -> None:
    """Temperature defaults to 0.1 (prior hard-coded value) and is
    overridable by the caller. Wire-level body must reflect the
    override exactly so the dev-tree default never silently sneaks
    into an experimental rerun."""
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "hola"}}]},
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        event: dict = {
            "segment_id": "s1",
            "text": "hello",
            "language": "en",
            "translation": None,
        }
        await _translate_event(
            client,
            "http://test:8010",
            "qwen-test",
            event,
            ("en", "ja"),
            temperature=0.0,
        )

    assert captured["body"]["temperature"] == 0.0
    assert event["translation"]["text"] == "hola"


@pytest.mark.asyncio
async def test_translate_event_default_temperature_is_unchanged() -> None:
    """Default behaviour must remain temperature=0.1 - the value used
    by prior production reprocesses; changing it silently would
    invalidate every prior benchmark."""
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "hola"}}]},
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        event: dict = {
            "segment_id": "s1",
            "text": "hello",
            "language": "en",
            "translation": None,
        }
        await _translate_event(
            client,
            "http://test:8010",
            "qwen-test",
            event,
            ("en", "ja"),
        )

    assert captured["body"]["temperature"] == 0.1


@pytest.mark.asyncio
async def test_translate_event_includes_seed_when_set() -> None:
    """seed must round-trip into the chat body so reruns are
    byte-comparable across translation calls."""
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "hola"}}]},
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        event: dict = {
            "segment_id": "s1",
            "text": "hello",
            "language": "en",
            "translation": None,
        }
        await _translate_event(
            client,
            "http://test:8010",
            "qwen-test",
            event,
            ("en", "ja"),
            seed=42,
        )

    assert captured["body"]["seed"] == 42


@pytest.mark.asyncio
async def test_translate_event_omits_seed_when_none() -> None:
    """Default behaviour (seed=None) keeps the field off the request so
    vLLM falls back to its own RNG - the live behaviour we've baselined
    against."""
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "hola"}}]},
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        event: dict = {
            "segment_id": "s1",
            "text": "hello",
            "language": "en",
            "translation": None,
        }
        await _translate_event(
            client,
            "http://test:8010",
            "qwen-test",
            event,
            ("en", "ja"),
        )

    assert "seed" not in captured["body"]


@pytest.mark.asyncio
async def test_translate_event_annotates_japanese_target_with_furigana() -> None:
    """en->ja reprocess must attach furigana to the translated text so
    reprocessed meetings match the live path. The mocked vLLM returns a
    kanji phrase; the real pykakasi backend annotates it."""
    from meeting_scribe.backends.furigana import FuriganaBackend

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "会議"}}]})

    backend = FuriganaBackend()
    await backend.start()
    try:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            event: dict = {
                "segment_id": "s1",
                "text": "meeting",
                "language": "en",
                "translation": None,
            }
            await _translate_event(
                client,
                "http://test:8010",
                "qwen-test",
                event,
                ("en", "ja"),
                furigana_backend=backend,
            )
    finally:
        await backend.stop()

    assert event["translation"]["text"] == "会議"
    assert event["translation"]["target_language"] == "ja"
    assert "<ruby>" in event["translation"]["furigana_html"]


@pytest.mark.asyncio
async def test_translate_event_no_furigana_for_non_japanese_target() -> None:
    """ja->en reprocess: the English translation target gets no furigana
    even with a backend present (annotate_for_target is target-gated)."""
    from meeting_scribe.backends.furigana import FuriganaBackend

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "meeting"}}]})

    backend = FuriganaBackend()
    await backend.start()
    try:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            event: dict = {
                "segment_id": "s1",
                "text": "会議",
                "language": "ja",
                "translation": None,
            }
            await _translate_event(
                client,
                "http://test:8010",
                "qwen-test",
                event,
                ("ja", "en"),
                furigana_backend=backend,
            )
    finally:
        await backend.stop()

    assert event["translation"]["target_language"] == "en"
    assert "furigana_html" not in event["translation"]
