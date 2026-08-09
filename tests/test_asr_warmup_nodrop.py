"""Stage-1 no-dropped-text tests for the ASR submit + recovery path.

Locks down the fix for the silent fast-5xx drop: a submission that fails fast
(non-2xx or a transport fault) must not be advanced past silently. The
regressions covered here:

- A fast 5xx burst through ``_submit_combined_audio`` routes into RECOVERY_PENDING
  (so replay runs) AND does NOT advance ``_last_response_time`` (so the watchdog
  clock stays a live backstop instead of being reset on every failure).
- A single retry absorbs a transient 5xx-then-200 without any escalation.
- The slow/hang watchdog escalation path is unchanged (a stale response clock
  still drives escalation through ``process_audio``).
- A terminal failure that survives to meeting stop is reported as an explicit
  transcript-gap WARNING, never silently dropped.
- ``reset_for_new_meeting`` clears the live submission + recovery state so a
  failure cannot leak into the next meeting.

Uses ``httpx.MockTransport`` (the pattern in test_asr_request.py) so no live
vLLM is needed; the metrics/backend fixtures mirror test_asr_recovery_replay.py
and test_recovery_supervisor.py.
"""

from __future__ import annotations

import logging

import httpx
import numpy as np
import pytest

import meeting_scribe.routes.meeting_lifecycle  # noqa: F401  (load first: breaks the meeting_lifecycle<->meeting_stop import cycle)
from meeting_scribe.backends import asr_vllm as av
from meeting_scribe.backends.asr_vllm import SAMPLE_RATE, VllmASRBackend
from meeting_scribe.models import TranscriptEvent
from meeting_scribe.routes import meeting_stop, meeting_stop_asr_gap
from meeting_scribe.runtime import state as runtime_state
from meeting_scribe.runtime.metrics import Metrics


@pytest.fixture(autouse=True)
def _wire_state(monkeypatch) -> Metrics:
    """Fresh Metrics + no audio writer / meeting, so counter asserts are clean
    and the async-live-submit branch never fires (it needs audio_writer)."""
    m = Metrics()
    monkeypatch.setattr(runtime_state, "metrics", m, raising=False)
    monkeypatch.setattr(runtime_state, "audio_writer", None, raising=False)
    monkeypatch.setattr(runtime_state, "current_meeting", None, raising=False)
    return m


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://test:8003")


def _backend(handler) -> VllmASRBackend:
    b = VllmASRBackend(base_url="http://test:8003", buffer_seconds=3.5)
    b._client = _client(handler)
    b._model = "test-model"
    b.audio_wall_at_start = 0.0
    b._submit_retry_backoff_s = 0.0  # keep tests instant, no real sleeping
    return b


def _float_audio(seconds: float) -> np.ndarray:
    """Constant amplitude well above the trim/VAD floors, so nothing is trimmed
    away before the POST."""
    n = int(seconds * SAMPLE_RATE)
    return np.full(n, 0.1, dtype=np.float32)


def _pcm_audio(ms: int) -> bytes:
    n = int(ms * SAMPLE_RATE / 1000)
    return (np.ones(n, dtype=np.int16) * 3277).tobytes()


def _ok_handler(text: str = "hello", lang_name: str = "English"):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": f"language {lang_name}<asr_text>{text}"}}]},
        )

    return handler


def _always_500(request: httpx.Request) -> httpx.Response:
    return httpx.Response(500, json={"error": "engine overloaded"})


# ─────────────────────────────────────────────────────────────────────
# Fast 5xx: enter recovery, leave the watchdog clock stale
# ─────────────────────────────────────────────────────────────────────


async def test_fast_5xx_burst_enters_recovery_without_advancing_clock():
    b = _backend(_always_500)
    assert b._last_response_time is None

    for i in range(3):
        result = await b._submit_combined_audio(
            _float_audio(1.0), buffer_start_sample=i * 32000, segment_id=f"seg-{i}"
        )
        assert result is None  # text dropped, no event

    # A single terminal failure already entered recovery (no fire-count gate);
    # the burst is idempotent, so exactly one escalation is recorded.
    assert b._recovery_state == "RECOVERY_PENDING"
    assert runtime_state.metrics.watchdog_escalations_total == 1
    assert b._recovery_generation == 1
    # The three failed submissions are retained so replay knows the range.
    assert len(b._submissions) == 3
    assert all(s.status == "failed" for s in b._submissions)
    # The 5xx path must NOT have stamped the watchdog clock.
    assert b._last_response_time is None


async def test_connect_error_is_retried_then_enters_recovery():
    """A transport fault (not just a 5xx status) is retriable + routes into
    recovery once its budget is spent."""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise httpx.ConnectError("connection refused", request=request)

    b = _backend(handler)
    result = await b._submit_combined_audio(
        _float_audio(1.0), buffer_start_sample=0, segment_id="seg"
    )
    assert result is None
    assert calls["n"] == 2  # one retry before giving up
    assert b._recovery_state == "RECOVERY_PENDING"
    assert b._last_response_time is None


# ─────────────────────────────────────────────────────────────────────
# 5xx-then-200: the single retry absorbs it, no escalation
# ─────────────────────────────────────────────────────────────────────


async def test_5xx_then_200_retry_absorbs_no_escalation():
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(500, json={"error": "overloaded"})
        return _ok_handler()(request)

    b = _backend(handler)
    captured: list[TranscriptEvent] = []

    async def on_event(ev: TranscriptEvent) -> None:
        captured.append(ev)

    b.set_event_callback(on_event)

    result = await b._submit_combined_audio(
        _float_audio(1.0), buffer_start_sample=0, segment_id="seg"
    )

    assert calls["n"] == 2  # first POST failed, retry succeeded
    assert result is None  # emitted via callback
    assert b._recovery_state == "NORMAL"
    assert runtime_state.metrics.watchdog_escalations_total == 0
    assert b._last_response_time is not None  # genuine success stamped the clock
    assert captured and captured[0].text == "hello"


async def test_non_retriable_4xx_drops_without_recovery():
    """A 4xx is terminal but replay cannot fix it: it must NOT enter recovery,
    and must NOT stamp the watchdog clock."""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(400, json={"error": "bad request"})

    b = _backend(handler)
    result = await b._submit_combined_audio(
        _float_audio(1.0), buffer_start_sample=0, segment_id="seg"
    )
    assert result is None
    assert calls["n"] == 1  # not retried
    assert b._recovery_state == "NORMAL"  # replay would not help a 4xx
    assert b._last_response_time is None
    # Still tracked as unresolved, so stop-time honesty can report the gap.
    assert b.unresolved_failed_ranges()


# ─────────────────────────────────────────────────────────────────────
# Slow/hang: the watchdog escalation path is unchanged
# ─────────────────────────────────────────────────────────────────────


async def test_watchdog_still_escalates_on_stale_response_clock(monkeypatch):
    """A genuine hang (no response within the watchdog window) still escalates
    through ``process_audio`` exactly as before this fix."""
    from unittest.mock import patch

    b = _backend(_ok_handler())
    b._watchdog_escalation_threshold = 1
    # Simulate the hang: the last genuine response is well outside the 10s window.
    b._last_response_time = av.time.monotonic() - 20.0

    with patch.object(av.state, "current_recording_pcm_offset", return_value=0):
        # ~1s of audio: >= the 0.8s watchdog minimum, < the 3.5s flush threshold.
        await b.process_audio_bytes(_pcm_audio(1000), sample_offset=0)

    assert b._recovery_state == "RECOVERY_PENDING"
    assert runtime_state.metrics.watchdog_fires_total == 1
    assert runtime_state.metrics.watchdog_escalations_total == 1
    await b._drain_inflight_tasks()


# ─────────────────────────────────────────────────────────────────────
# Stop honesty: an unresolved failure is a logged gap, never a silent drop
# ─────────────────────────────────────────────────────────────────────


async def test_stop_logs_gap_for_unresolved_failure(monkeypatch, caplog):
    b = _backend(_always_500)
    monkeypatch.setattr(runtime_state, "asr_backend", b, raising=False)

    # One terminal failure, exactly as a live fast-5xx would leave the backend.
    await b._submit_combined_audio(_float_audio(1.0), buffer_start_sample=100, segment_id="seg")
    assert b.unresolved_failed_ranges()

    # Bypass the bounded catch-up wait: assert the honesty log directly.
    monkeypatch.setattr(meeting_stop_asr_gap, "_ASR_STOP_RECOVERY_BUDGET_S", 0.0)
    with caplog.at_level(logging.WARNING, logger="meeting_scribe.routes.meeting_lifecycle"):
        await meeting_stop._honor_unresolved_asr_gaps_on_stop("meeting-xyz")

    gap_logs = [r for r in caplog.records if "ASR transcript gap at stop" in r.getMessage()]
    assert gap_logs, [r.getMessage() for r in caplog.records]
    assert "meeting-xyz" in gap_logs[0].getMessage()

    # Live state cleared so it cannot leak into the next meeting.
    assert b.unresolved_failed_ranges() == []
    assert b._recovery_state == "NORMAL"


async def test_stop_no_warning_when_nothing_unresolved(monkeypatch, caplog):
    b = _backend(_ok_handler())
    monkeypatch.setattr(runtime_state, "asr_backend", b, raising=False)
    monkeypatch.setattr(meeting_stop_asr_gap, "_ASR_STOP_RECOVERY_BUDGET_S", 0.0)

    with caplog.at_level(logging.WARNING, logger="meeting_scribe.routes.meeting_lifecycle"):
        await meeting_stop._honor_unresolved_asr_gaps_on_stop("meeting-clean")

    assert not any("ASR transcript gap at stop" in r.getMessage() for r in caplog.records)


# ─────────────────────────────────────────────────────────────────────
# Per-meeting reset: no leak into a second meeting
# ─────────────────────────────────────────────────────────────────────


def test_reset_for_new_meeting_clears_live_state():
    b = VllmASRBackend()
    b._track_submission_start(0, 100)
    failed = b._track_submission_start(200, 300)
    b._track_submission_failed(failed, RuntimeError("boom"))
    b._begin_recovery_pending()

    assert b._recovery_state == "RECOVERY_PENDING"
    assert b._submissions
    gen_before = b._recovery_generation

    b.reset_for_new_meeting()

    assert b._submissions == []
    assert b._recovery_state == "NORMAL"
    assert b._recovery_start_offset is None
    assert b._watchdog_consecutive_fires == 0
    assert b._recovery_generation == gen_before + 1
    assert not b._recovery_requested.is_set()


def test_reset_prevents_stale_offset_leak_into_next_meeting():
    """After a reset the next recovery must not capture the previous meeting's
    stale byte-range."""
    from unittest.mock import patch

    b = VllmASRBackend()
    stale = b._track_submission_start(200, 300)
    b._track_submission_failed(stale, RuntimeError("boom"))
    b._begin_recovery_pending()
    assert b._recovery_start_offset == 200

    b.reset_for_new_meeting()

    with patch.object(av.state, "current_recording_pcm_offset", return_value=777):
        b._begin_recovery_pending()
    assert b._recovery_start_offset == 777  # not the stale 200 from meeting 1
