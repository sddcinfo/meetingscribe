"""flush() must restore the CONFIGURED buffer threshold, not a hardcoded 4.0s.

The ASR backend is a long-lived singleton reused across meetings. flush() zeros
the buffer threshold to force a final segment, then restores it in a finally.
The old code restored a hardcoded int(4.0 * SAMPLE_RATE), so after the first
meeting's stop every later meeting silently buffered 4.0s per segment instead of
the configured buffer_seconds, changing latency and segmentation.
"""

from __future__ import annotations

from meeting_scribe.backends.asr_vllm import SAMPLE_RATE, VllmASRBackend


def test_ctor_records_configured_buffer_seconds():
    backend = VllmASRBackend(buffer_seconds=3.5)
    assert backend._buffer_seconds == 3.5
    assert backend._buffer_threshold == int(3.5 * SAMPLE_RATE)


async def test_flush_restores_configured_threshold_not_four_seconds(monkeypatch):
    backend = VllmASRBackend(buffer_seconds=3.5)
    configured = int(3.5 * SAMPLE_RATE)

    # Enter flush's real finally: it needs a buffer and a client.
    backend._buffer_samples = SAMPLE_RATE
    backend._client = object()

    async def _empty_process_audio(*_a, **_k):
        # `return` then `yield` makes this an empty async generator.
        return
        yield

    async def _noop_drain(*_a, **_k):
        return None

    monkeypatch.setattr(backend, "process_audio", _empty_process_audio)
    monkeypatch.setattr(backend, "_drain_inflight_tasks", _noop_drain)

    async for _ in backend.flush():
        pass

    # Restored to the configured 3.5s, NOT the old hardcoded 4.0s.
    assert backend._buffer_threshold == configured
    assert backend._buffer_threshold != int(4.0 * SAMPLE_RATE)
