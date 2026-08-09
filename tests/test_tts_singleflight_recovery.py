"""Single-flight TTS recovery: never drop the sole pending segment into silence.

The per-segment deadline (``translation.completed_at + MAX_SPEECH_LAG_S``) is
consumed by queue wait, so the lag gates used to drop the whole backlog even
when nothing fresher was queued, and one synth timeout flushed the queue and
quarantined the sole replica. These tests lock the fixes:

  * a SOLE expired item synthesizes on the FULL size budget and reaches fan-out,
  * a timed-out sole item requeues ITSELF and plays late, but a genuinely newer
    queued item supersedes the stale requeue,
  * a stale arrival with an EMPTY queue (one item in-flight) is admitted,
  * a single synth timeout neither flushes the queue nor quarantines the replica
    (``tts_backend.available`` stays True), but a sustained streak does,
  * an HTTP 429 busy reject backs off and retries the SAME segment (no loss).
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import numpy as np
import pytest

from meeting_scribe.backends.tts_qwen3 import TtsBackendBusy
from meeting_scribe.models import TranscriptEvent, TranslationState, TranslationStatus
from meeting_scribe.runtime import state as runtime_state
from meeting_scribe.server_support.sessions import ClientSession
from meeting_scribe.tts import worker as tts_worker


class _FakeMeeting:
    meeting_id = "tts-recovery-test"


class _FakeStorage:
    def __init__(self, base: Path) -> None:
        self._base = base

    def _meeting_dir(self, meeting_id: str) -> Path:
        return self._base


class _FakeBackend:
    """Drives the exact failure shapes the worker must survive.

    ``busy_remaining`` leading calls raise ``TtsBackendBusy`` (HTTP 429).
    ``mode == "timeout"`` sleeps past the (tiny, monkeypatched) synth budget.
    ``mark_synthesis_timeout`` mirrors the sole-replica real backend: a
    quarantine degrades the size-1 pool and flips ``available`` False.
    """

    def __init__(self) -> None:
        self.mode = "ok"  # "ok" | "timeout"
        self.busy_remaining = 0
        self.synth_delay = 0.0
        self.synth_calls = 0
        self.seen_text: list[str] = []
        self.mark_timeout_calls = 0
        self._degraded = False

    @property
    def available(self) -> bool:
        return not self._degraded

    @property
    def degraded(self) -> bool:
        return self._degraded

    def choose_url_for_request(self):
        return "http://fake-tts:8002"

    def mark_synthesis_timeout(self, url, timeout_s):
        self.mark_timeout_calls += 1
        self._degraded = True

    async def synthesize_stream(self, **kwargs):
        self.synth_calls += 1
        self.seen_text.append(kwargs.get("text", ""))
        if self.busy_remaining > 0:
            self.busy_remaining -= 1
            raise TtsBackendBusy("TTS synthesis already in progress")
        if self.mode == "timeout":
            await asyncio.sleep(10)
        elif self.synth_delay:
            await asyncio.sleep(self.synth_delay)
        yield np.ones(240, dtype=np.float32)


def _make_event(
    text: str = "Hello world",
    *,
    segment_id: str = "recovery-seg",
    completed_at: float | None = None,
    utterance_end_at: float | None = None,
    target_language: str = "en",
) -> TranscriptEvent:
    now = time.monotonic()
    if utterance_end_at is None:
        utterance_end_at = now
    if completed_at is None:
        completed_at = utterance_end_at
    return TranscriptEvent(
        segment_id=segment_id,
        revision=1,
        is_final=True,
        start_ms=0,
        end_ms=1000,
        language="ja",
        text="source",
        translation=TranslationState(
            status=TranslationStatus.DONE,
            text=text,
            target_language=target_language,
            completed_at=completed_at,
        ),
        utterance_end_at=utterance_end_at,
    )


@pytest.fixture(autouse=True)
def _isolate_tts_state(tmp_path: Path):
    saved = {
        "clients": set(runtime_state._audio_out_clients),
        "prefs": dict(runtime_state._audio_out_prefs),
        "backend": runtime_state.tts_backend,
        "meeting": runtime_state.current_meeting,
        "storage": runtime_state.storage,
        "gate": runtime_state.tts_dispatch_gate,
        "queue": runtime_state.tts_queue,
        "in_flight": runtime_state.tts_in_flight,
        "streak": runtime_state.tts_consecutive_timeouts,
    }
    runtime_state._audio_out_clients.clear()
    runtime_state._audio_out_prefs.clear()
    runtime_state.current_meeting = _FakeMeeting()
    runtime_state.storage = _FakeStorage(tmp_path)
    runtime_state.tts_dispatch_gate = None
    runtime_state.tts_in_flight = 0
    runtime_state.tts_consecutive_timeouts = 0
    runtime_state.tts_queue = asyncio.Queue(maxsize=128)
    runtime_state.metrics.reset()

    yield

    runtime_state._audio_out_clients.clear()
    runtime_state._audio_out_clients.update(saved["clients"])
    runtime_state._audio_out_prefs.clear()
    runtime_state._audio_out_prefs.update(saved["prefs"])
    runtime_state.tts_backend = saved["backend"]
    runtime_state.current_meeting = saved["meeting"]
    runtime_state.storage = saved["storage"]
    runtime_state.tts_dispatch_gate = saved["gate"]
    runtime_state.tts_queue = saved["queue"]
    runtime_state.tts_in_flight = saved["in_flight"]
    runtime_state.tts_consecutive_timeouts = saved["streak"]


def _add_listener(lang: str = "en") -> object:
    ws = object()
    runtime_state._audio_out_clients.add(ws)
    runtime_state._audio_out_prefs[ws] = ClientSession(
        preferred_language=lang, voice_mode="studio", send_audio=True
    )
    return ws


@pytest.fixture
def sent(monkeypatch) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []

    async def _fake_send(audio, target_lang, voice_mode, event, speaker_id):
        out.append((target_lang, voice_mode))
        return 1

    monkeypatch.setattr(tts_worker, "_send_audio_to_listeners", _fake_send)
    return out


def _fast_timeout(monkeypatch) -> None:
    """Shrink the size-aware synth budget so a wedged backend times out fast."""
    monkeypatch.setattr(tts_worker, "_TTS_SYNTH_TIMEOUT_BASE_S", 0.05)
    monkeypatch.setattr(tts_worker, "_TTS_SYNTH_TIMEOUT_PER_CHAR_S", 0.0)


@pytest.mark.asyncio
async def test_expired_sole_item_uses_full_budget_and_fans_out(monkeypatch, sent) -> None:
    """An expired sole pending item (empty queue) must NOT be clamped to the
    queue-eaten ~0.2s and must reach fan-out.

    The backend needs 0.4s to produce a chunk. Under the old clamp
    (max(0.2, remaining) with a negative remaining) the wait_for would fire at
    0.2s and drop the audio; under the fix it gets the full size budget.
    """
    backend = _FakeBackend()
    backend.synth_delay = 0.4
    runtime_state.tts_backend = backend
    _add_listener("en")

    event = _make_event("Hello world")
    expired_deadline = time.monotonic() - 5.0  # budget already spent by queue wait

    await tts_worker._do_tts_synthesis(event, "speaker-1", expired_deadline)

    assert backend.synth_calls == 1
    assert sent == [("en", "studio")]
    assert runtime_state.metrics.tts_delivered == 1
    assert runtime_state.metrics.tts_dropped_pre_synth == 0
    assert runtime_state.metrics.tts_dropped_post_synth == 0


@pytest.mark.asyncio
async def test_timed_out_sole_item_requeues_itself_and_plays_late(monkeypatch, sent) -> None:
    """The TIMED-OUT segment itself is requeued (retry+1, fresh deadline) and,
    when re-driven, reaches fan-out. A single timeout does not quarantine."""
    _fast_timeout(monkeypatch)
    backend = _FakeBackend()
    backend.mode = "timeout"
    runtime_state.tts_backend = backend
    _add_listener("en")

    event = _make_event("Recover me", segment_id="sole-seg")
    deadline = time.monotonic() - 5.0  # expired, empty queue -> full budget still tried

    await tts_worker._do_tts_synthesis(event, "speaker-1", deadline, retry=0)

    # The sole item was requeued, not flushed.
    assert runtime_state.tts_queue.qsize() == 1
    assert runtime_state.metrics.tts_synth_timeouts == 1
    assert runtime_state.tts_consecutive_timeouts == 1
    assert backend.available is True
    assert backend.mark_timeout_calls == 0
    # A requeue is internal recovery, not a fresh producer admission.
    assert runtime_state.metrics.tts_dropped_recovery_flush == 0

    ev2, spk2, dl2, _queued_at, retry2 = runtime_state.tts_queue.get_nowait()
    runtime_state.tts_queue.task_done()
    assert ev2.segment_id == "sole-seg"
    assert retry2 == 1
    assert dl2 > deadline  # fresh deadline extension

    # Re-drive the recovered item against a now-healthy backend: it plays late.
    backend.mode = "ok"
    await tts_worker._do_tts_synthesis(ev2, spk2, dl2, retry=retry2)
    assert sent == [("en", "studio")]
    assert runtime_state.metrics.tts_delivered == 1
    assert runtime_state.tts_consecutive_timeouts == 0  # success clears the streak


@pytest.mark.asyncio
async def test_newer_queued_item_supersedes_stale_requeue(monkeypatch, sent) -> None:
    """A genuinely newer QUEUED item must supersede a stale timed-out item:
    the timeout branch does not requeue when qsize > 0."""
    _fast_timeout(monkeypatch)
    backend = _FakeBackend()
    backend.mode = "timeout"
    runtime_state.tts_backend = backend
    _add_listener("en")

    now = time.monotonic()
    newer = _make_event("Fresher content", segment_id="newer-seg")
    runtime_state.tts_queue.put_nowait((newer, "speaker-2", now + 30.0, now, 0))

    stale = _make_event("Stale content", segment_id="stale-seg")
    await tts_worker._do_tts_synthesis(stale, "speaker-1", now + 30.0, retry=0)

    # Only the newer item remains; the stale item was NOT requeued.
    assert runtime_state.tts_queue.qsize() == 1
    queued_event = runtime_state.tts_queue.get_nowait()[0]
    runtime_state.tts_queue.task_done()
    assert queued_event.segment_id == "newer-seg"
    assert runtime_state.metrics.tts_synth_timeouts == 1


def test_stale_arrival_with_empty_queue_is_admitted_while_in_flight() -> None:
    """The producer gate must key off QUEUED work, not the in-flight item: a
    stale arrival with an empty queue is the next thing to speak."""
    runtime_state.tts_in_flight = 1  # one item mid-synthesis, queue empty

    stale = _make_event(
        "Late but only pending",
        segment_id="admit-seg",
        completed_at=time.monotonic() - 30.0,
        utterance_end_at=time.monotonic() - 30.0,
    )
    tts_worker._enqueue_tts(stale, "speaker-1")

    assert runtime_state.metrics.tts_dropped_stale_producer == 0
    assert runtime_state.tts_queue.qsize() == 1


@pytest.mark.asyncio
async def test_single_timeout_neither_flushes_nor_quarantines(monkeypatch, sent) -> None:
    """One synth timeout must not empty the queue nor flip availability."""
    _fast_timeout(monkeypatch)
    backend = _FakeBackend()
    backend.mode = "timeout"
    runtime_state.tts_backend = backend
    _add_listener("en")

    now = time.monotonic()
    for i in range(3):
        dummy = _make_event(f"queued {i}", segment_id=f"dummy-{i}")
        runtime_state.tts_queue.put_nowait((dummy, "speaker-2", now + 30.0, now, 0))

    event = _make_event("Times out")
    await tts_worker._do_tts_synthesis(event, "speaker-1", now + 30.0, retry=0)

    assert runtime_state.tts_queue.qsize() == 3  # queue NOT flushed
    assert runtime_state.metrics.tts_dropped_recovery_flush == 0
    assert runtime_state.metrics.tts_synth_timeouts == 1
    assert backend.mark_timeout_calls == 0
    assert backend.available is True  # a single timeout does not degrade


@pytest.mark.asyncio
async def test_sustained_timeout_streak_quarantines_replica(monkeypatch, sent) -> None:
    """Only a sustained streak of hard timeouts quarantines the replica."""
    _fast_timeout(monkeypatch)
    backend = _FakeBackend()
    backend.mode = "timeout"
    runtime_state.tts_backend = backend
    _add_listener("en")

    now = time.monotonic()
    # Keep a newer item queued so the timeouts do not requeue (which would let
    # qsize drop to 0 and reset the setup); this isolates the streak logic.
    dummy = _make_event("queued", segment_id="dummy")
    runtime_state.tts_queue.put_nowait((dummy, "speaker-2", now + 30.0, now, 0))

    for _ in range(tts_worker._TTS_QUARANTINE_TIMEOUT_STREAK):
        event = _make_event("Times out")
        await tts_worker._do_tts_synthesis(event, "speaker-1", now + 30.0, retry=0)

    assert runtime_state.tts_consecutive_timeouts >= tts_worker._TTS_QUARANTINE_TIMEOUT_STREAK
    assert backend.mark_timeout_calls == 1  # quarantined once, at the threshold
    assert backend.available is False


@pytest.mark.asyncio
async def test_busy_429_backs_off_and_retries_same_segment(monkeypatch, sent) -> None:
    """An HTTP 429 busy reject retries the SAME segment after backoff, with no
    loss and no quarantine."""
    monkeypatch.setattr(tts_worker, "_TTS_BUSY_BACKOFF_BASE_S", 0.0)
    backend = _FakeBackend()
    backend.busy_remaining = 2  # first two attempts 429, third succeeds
    runtime_state.tts_backend = backend
    _add_listener("en")

    event = _make_event("Do not drop me", segment_id="busy-seg")
    deadline = time.monotonic() + 30.0

    await tts_worker._do_tts_synthesis(event, "speaker-1", deadline, retry=0)

    assert backend.synth_calls == 3  # same segment retried until it landed
    assert backend.seen_text == ["Do not drop me"] * 3
    assert sent == [("en", "studio")]
    assert runtime_state.metrics.tts_delivered == 1
    assert runtime_state.metrics.tts_synth_timeouts == 0
    assert backend.mark_timeout_calls == 0
    assert backend.available is True
