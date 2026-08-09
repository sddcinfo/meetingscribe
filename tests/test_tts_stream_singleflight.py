"""Single-flight contract between the TTS container's framed and
streaming endpoints.

The faster-backend streaming path never takes the asyncio synth lock
(its generator runs on the threadpool), so mutual exclusion rests
entirely on the _synth_started_at busy marker: the endpoint claims it
synchronously BEFORE the StreamingResponse hand-off and the generator's
finally is the single release point. These tests pin the three ways
that contract historically broke: stream-vs-stream, framed-vs-stream
(the framed guard only checked lock.locked()), and marker release.
"""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

import numpy as np
import pytest


def _load_tts_server_module():
    path = Path(__file__).resolve().parents[1] / "containers" / "tts" / "server.py"
    spec = importlib.util.spec_from_file_location("tts_singleflight_server", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def mod(monkeypatch):
    m = _load_tts_server_module()
    monkeypatch.setattr(m, "_model", object())
    monkeypatch.setattr(m, "_backend", "faster")
    monkeypatch.setattr(
        m,
        "_synthesize_faster_streaming",
        lambda *a, **k: iter([(np.zeros(160, dtype=np.float32), 16000)]),
    )
    return m


def _req(m):
    return m.SpeechRequest(input="hello", language="en", voice="default")


def _drain(resp) -> list[bytes]:
    """Exhaust a StreamingResponse's iterator so the generator's finally
    (the single busy-marker release point) runs. Starlette wraps the sync
    generator into an async iterator."""

    async def _pull():
        return [chunk async for chunk in resp.body_iterator]

    return asyncio.run(_pull())


def test_second_stream_refused_while_first_holds_marker(mod):
    resp = asyncio.run(mod.speech_stream(_req(mod)))
    assert mod._synth_started_at is not None, "endpoint must claim before hand-off"
    with pytest.raises(mod.HTTPException) as exc:
        asyncio.run(mod.speech_stream(_req(mod)))
    assert exc.value.status_code == 429
    # Drain so the module-global marker doesn't leak into other tests.
    _drain(resp)
    assert mod._synth_started_at is None


def test_framed_request_refused_while_stream_in_flight(mod):
    """Old bug: speech() only checked lock.locked(), which a stream never
    holds, so a framed request ran concurrently with the stream and its
    finally cleared the stream's busy markers."""
    resp = asyncio.run(mod.speech_stream(_req(mod)))
    with pytest.raises(mod.HTTPException) as exc:
        asyncio.run(mod.speech(_req(mod)))
    assert exc.value.status_code == 429
    _drain(resp)


def test_stream_releases_marker_only_in_generator_finally(mod):
    resp = asyncio.run(mod.speech_stream(_req(mod)))
    assert mod._synth_started_at is not None
    chunks = _drain(resp)
    assert chunks, "stream yielded nothing"
    assert mod._synth_started_at is None
    assert mod._synth_request == ""
    # A follow-up stream is admitted again after release.
    resp2 = asyncio.run(mod.speech_stream(_req(mod)))
    _drain(resp2)
    assert mod._synth_started_at is None
