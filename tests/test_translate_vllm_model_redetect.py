"""Regression tests for the vLLM served-model self-heal in ``translate()``.

An ops swap of the served checkpoint at a stable URL (e.g. the
nvidia/Qwen3.6-35B-A3B-NVFP4 -> Qwen/Qwen3.6-35B-A3B-FP8 cutover) leaves
``VllmTranslateBackend._model`` pointing at an id vLLM no longer serves.
Before this fix every subsequent ``translate()`` call 404'd until the
whole server was restarted - a live outage rather than a one-request
blip. ``_post_chat_completion`` now clears the cached id, re-detects from
``GET /v1/models``, and retries the chat completion exactly once.

These tests are hermetic: ``backend._client`` is a bare stand-in with
``get``/``post`` coroutines under test control, no real network or vLLM
server involved.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest

from meeting_scribe.backends.translate_vllm import VllmTranslateBackend


def _ok_response(text: str = "Hello!"):
    """A successful chat-completion response (mirrors the other
    translate_vllm test files' fixture)."""
    resp = AsyncMock()
    resp.raise_for_status = lambda: None
    resp.status_code = 200
    resp.json = lambda: {
        "choices": [{"message": {"content": text}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13},
    }
    return resp


def _models_response(model_id: str):
    """A ``GET /v1/models`` response listing one served model."""
    resp = AsyncMock()
    resp.raise_for_status = lambda: None
    resp.status_code = 200
    resp.json = lambda: {"data": [{"id": model_id}]}
    return resp


def _empty_models_response():
    resp = AsyncMock()
    resp.raise_for_status = lambda: None
    resp.status_code = 200
    resp.json = lambda: {"data": []}
    return resp


def _404_response():
    """A chat-completion response whose ``raise_for_status`` raises the
    404 HTTPStatusError the fix is keyed on."""
    resp = AsyncMock()
    resp.status_code = 404

    def _raise():
        raise httpx.HTTPStatusError("Not Found", request=None, response=resp)

    resp.raise_for_status = _raise
    return resp


@pytest.fixture
def backend():
    # Seeded with the STALE model id, exactly as a long-running process
    # would have it cached before an ops swap of the served checkpoint.
    be = VllmTranslateBackend(
        base_url="http://localhost:8010", model="nvidia/Qwen3.6-35B-A3B-NVFP4"
    )
    be._client = AsyncMock()
    return be


@pytest.mark.asyncio
async def test_translate_self_heals_on_404_and_retries_once(backend, caplog):
    """A single 404 mid-outage: re-detect the new id, retry once, and
    return the translation - no exception, no manual restart needed."""
    post_calls: list[dict] = []
    get_calls: list[str] = []

    async def fake_post(url, json):
        # ``json`` is the caller's live payload dict, mutated in place on
        # retry (the ``model`` key is rewritten before the second POST) -
        # snapshot a copy so this list reflects the payload at call time,
        # not its final state.
        post_calls.append(dict(json))
        if len(post_calls) == 1:
            return _404_response()
        return _ok_response("Hello!")

    async def fake_get(url):
        get_calls.append(url)
        return _models_response("Qwen/Qwen3.6-35B-A3B-FP8")

    backend._client.post = fake_post
    backend._client.get = fake_get

    with caplog.at_level("INFO"):
        result = await backend.translate("こんにちは", source_language="ja", target_language="en")

    assert result == "Hello!"
    # Exactly one re-detect and one retry - not a loop.
    assert len(get_calls) == 1
    assert len(post_calls) == 2
    # The cached id is updated and the retried request carries it.
    assert backend._model == "Qwen/Qwen3.6-35B-A3B-FP8"
    assert post_calls[1]["model"] == "Qwen/Qwen3.6-35B-A3B-FP8"
    # The stale id was used on the first (failing) attempt.
    assert post_calls[0]["model"] == "nvidia/Qwen3.6-35B-A3B-NVFP4"
    assert any("translate 404" in r.message and "re-detected" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_translate_persistent_404_raises_after_exactly_one_retry(backend):
    """A 404 that persists even against the freshly re-detected id (the
    server itself is down, not just serving a different checkpoint) must
    raise - and must NOT keep retrying forever."""
    post_calls: list[dict] = []
    get_calls: list[str] = []

    async def fake_post(url, json):
        post_calls.append(dict(json))
        return _404_response()

    async def fake_get(url):
        get_calls.append(url)
        return _models_response("Qwen/Qwen3.6-35B-A3B-FP8")

    backend._client.post = fake_post
    backend._client.get = fake_get

    with pytest.raises(RuntimeError, match="404"):
        await backend.translate("こんにちは", source_language="ja", target_language="en")

    # Bounded: one initial attempt, one retry, then give up - never a
    # third POST or a second re-detect.
    assert len(post_calls) == 2
    assert len(get_calls) == 1


@pytest.mark.asyncio
async def test_translate_404_with_failed_redetect_raises_without_retrying(backend):
    """If re-detect itself comes back empty (server up, no models
    reported - a genuinely broken backend, not a checkpoint swap), give
    up on the original 404 instead of posting again with a stale/absent
    model id."""
    post_calls: list[dict] = []
    get_calls: list[str] = []

    async def fake_post(url, json):
        post_calls.append(dict(json))
        return _404_response()

    async def fake_get(url):
        get_calls.append(url)
        return _empty_models_response()

    backend._client.post = fake_post
    backend._client.get = fake_get

    with pytest.raises(RuntimeError, match="404"):
        await backend.translate("こんにちは", source_language="ja", target_language="en")

    assert len(post_calls) == 1, "must not retry the POST when re-detect found no models"
    assert len(get_calls) == 1


@pytest.mark.asyncio
async def test_translate_non_404_error_does_not_trigger_redetect(backend):
    """A 500 (or any non-404 status) must keep the current behavior:
    raise immediately, no model re-detect, no retry. Only a 404 implies
    a stale model id."""
    post_calls: list[dict] = []
    get_calls: list[str] = []

    async def fake_post(url, json):
        post_calls.append(dict(json))
        resp = AsyncMock()
        resp.status_code = 500

        def _raise():
            raise httpx.HTTPStatusError("Internal Server Error", request=None, response=resp)

        resp.raise_for_status = _raise
        return resp

    async def fake_get(url):
        get_calls.append(url)
        return _models_response("Qwen/Qwen3.6-35B-A3B-FP8")

    backend._client.post = fake_post
    backend._client.get = fake_get

    with pytest.raises(RuntimeError, match="500"):
        await backend.translate("こんにちは", source_language="ja", target_language="en")

    assert len(post_calls) == 1
    assert len(get_calls) == 0
    # The stale model id is untouched - a 500 says nothing about which
    # checkpoint is loaded.
    assert backend._model == "nvidia/Qwen3.6-35B-A3B-NVFP4"
