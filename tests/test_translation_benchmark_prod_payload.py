"""Tests for benchmarks/translation_benchmark.py --prod-payload mode.

Pins the "cannot drift" contract: the benchmark's production-payload path
must build a byte-identical request to what VllmTranslateBackend.translate()
actually sends over the wire, for the same (source_language, target_language,
text). Both funnel through meeting_scribe.backends.translate_vllm.build_payload
so a future change to the live payload shape is impossible to make without
also changing (or breaking) the benchmark.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from meeting_scribe.backends.translate_vllm import VllmTranslateBackend, build_payload
from meeting_scribe.languages import get_translation_prompt

BENCH_DIR = Path(__file__).resolve().parents[1] / "benchmarks"
sys.path.insert(0, str(BENCH_DIR))

from translation_benchmark import _legacy_payload, _request_payload


def _fake_ok_response(text: str = "Hello!"):
    """Minimal OpenAI-compat chat-completion response (mirrors the other
    translate_vllm test files' fixture)."""
    resp = AsyncMock()
    resp.raise_for_status = lambda: None
    resp.status_code = 200
    resp.json = lambda: {
        "choices": [{"message": {"content": text}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13},
    }
    return resp


@pytest.mark.asyncio
async def test_prod_payload_matches_live_backend_wire_payload():
    """The benchmark's --prod-payload request must equal what the real
    backend sends for the same input - the whole point of sharing
    build_payload() instead of hand-rolling a second payload."""
    backend = VllmTranslateBackend(base_url="http://localhost:8010", model="qwen-test")
    backend._client = AsyncMock()

    seen_payloads = []

    async def fake_post(url, json):
        seen_payloads.append(json)
        return _fake_ok_response()

    backend._client.post = fake_post

    text = "今日の会議の議題について確認しましょう。"
    await backend.translate(text, source_language="ja", target_language="en")

    assert seen_payloads, "backend did not call post()"
    live_payload = seen_payloads[0]

    system_prompt = get_translation_prompt("ja", "en")
    bench_payload = _request_payload(
        "qwen-test",
        system_prompt,
        text,
        prod_payload=True,
    )

    assert bench_payload == live_payload


def test_prod_payload_delegates_to_shared_build_payload_helper():
    """_request_payload(prod_payload=True) must delegate to build_payload,
    not a hand-rolled dict - equality with a direct build_payload() call
    is the drift guard at the unit level."""
    system_prompt = get_translation_prompt("en", "ja")
    direct = build_payload("m", system_prompt, "hello")
    via_bench = _request_payload("m", system_prompt, "hello", prod_payload=True)
    assert direct == via_bench


def test_prod_payload_carries_the_production_constants():
    payload = _request_payload("m", "sys", "text", prod_payload=True)
    assert payload["temperature"] == 0.3
    assert payload["max_tokens"] == 256
    assert payload["stream"] is False
    assert payload["chat_template_kwargs"] == {"enable_thinking": False}


def test_legacy_payload_unchanged_by_default():
    """Without --prod-payload the benchmark keeps its historical lower-
    temperature payload so old result files stay comparable."""
    payload = _request_payload("m", "sys", "text", prod_payload=False)
    assert payload == _legacy_payload("m", "sys", "text")
    assert payload["temperature"] == 0.1
    assert payload["max_tokens"] == 200
    assert "priority" not in payload


def test_runs_seed_is_attached_per_pass():
    """--runs N attaches a fixed seed (1234 + pass index) to every
    request in that pass, for both payload shapes."""
    prod = _request_payload("m", "sys", "text", prod_payload=True, seed=1234)
    assert prod["seed"] == 1234
    legacy = _request_payload("m", "sys", "text", prod_payload=False, seed=1235)
    assert legacy["seed"] == 1235


def test_no_seed_key_when_seed_omitted():
    """Matches the live backend, which never sends seed - the key must be
    entirely absent, not null, when no seed is requested."""
    prod = _request_payload("m", "sys", "text", prod_payload=True)
    assert "seed" not in prod
