"""ASR health evaluator: drives `_asr_health_conditions` through the
healthy / degraded / stalled cases and confirms `to_dict()` carries the
committed state.

The badge is driven by the ASR RECOVERY STATE MACHINE, not mic energy. A
genuine failure enters RECOVERY_PENDING (terminal submit failure or watchdog
escalation); only a SUSTAINED pending past the grace turns the badge red, and a
self-healing recovery reads as amber "recovering". The old mic-RMS "no final
while speaking" heuristic was removed because room tone during silence kept
`recent_speech` true and false-alarmed a red "ASR down" (2026-07-17). The
condition helper is pure, so we test it directly instead of awaiting the loop.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from meeting_scribe.runtime import metrics as runtime_metrics

# Import state before metrics: state.py imports Metrics from metrics at
# module bottom, so importing metrics first hits a partial-init circular
# import. The TTS health test orders it the same way.
from meeting_scribe.runtime import state as runtime_state


@pytest.fixture(autouse=True)
def reset_asr_health(monkeypatch):
    runtime_state.metrics.reset()
    runtime_metrics._asr_health_candidate_severity = None
    runtime_metrics._asr_health_candidate_since = None
    runtime_metrics._asr_recovery_pending_since = 0.0
    monkeypatch.setattr(runtime_state, "asr_backend", None, raising=False)
    monkeypatch.setattr(runtime_state, "current_meeting", None, raising=False)
    monkeypatch.setattr(runtime_state, "last_speech_audio_ts", 0.0, raising=False)
    yield


def test_healthy_by_default():
    stall, degraded = runtime_metrics._asr_health_conditions(time.monotonic())
    assert not stall
    assert not degraded
    assert runtime_state.metrics.asr_health_state == "healthy"


def test_recovery_pending_within_grace_is_degraded_not_down(monkeypatch):
    """A fresh RECOVERY_PENDING (a recovery that will self-heal) is amber
    "recovering", NOT a red "ASR down"."""
    now = time.monotonic()
    monkeypatch.setattr(
        runtime_state,
        "asr_backend",
        SimpleNamespace(_recovery_state="RECOVERY_PENDING"),
        raising=False,
    )
    stall, degraded = runtime_metrics._asr_health_conditions(now, recovery_pending_since=now)
    assert not stall
    assert degraded


def test_stalled_only_when_recovery_pending_is_sustained(monkeypatch):
    """RECOVERY_PENDING that the supervisor cannot clear past the grace is a real
    outage -> red "ASR down"."""
    now = time.monotonic()
    monkeypatch.setattr(
        runtime_state,
        "asr_backend",
        SimpleNamespace(_recovery_state="RECOVERY_PENDING"),
        raising=False,
    )
    since = now - (runtime_metrics._ASR_RECOVERY_PENDING_GRACE_S + 1.0)
    stall, degraded = runtime_metrics._asr_health_conditions(now, recovery_pending_since=since)
    assert stall
    assert degraded


def test_degraded_when_replaying(monkeypatch):
    monkeypatch.setattr(
        runtime_state, "asr_backend", SimpleNamespace(_recovery_state="REPLAYING"), raising=False
    )
    stall, degraded = runtime_metrics._asr_health_conditions(time.monotonic())
    assert not stall
    assert degraded


def test_degraded_on_recent_watchdog_fire():
    now = time.monotonic()
    runtime_state.metrics._watchdog_fire_timestamps.append(now - 1.0)
    _, degraded = runtime_metrics._asr_health_conditions(now)
    assert degraded


def test_no_false_down_on_room_tone_during_silence(monkeypatch):
    """The 2026-07-17 false alarm: recording, mic energy recently above the RMS
    floor (room tone), and no ASR final for a while -> the OLD logic flashed a
    red "ASR down". With the FSM-driven badge (no backend failure here), it must
    NOT stall and must NOT be degraded."""
    now = time.monotonic()
    monkeypatch.setattr(
        runtime_state, "current_meeting", SimpleNamespace(meeting_id="m"), raising=False
    )
    monkeypatch.setattr(runtime_state, "last_speech_audio_ts", now - 1.0, raising=False)
    runtime_state.metrics.last_final_ts = now - 20.0
    stall, degraded = runtime_metrics._asr_health_conditions(now)
    assert not stall
    assert not degraded


def test_not_stalled_when_room_is_silent(monkeypatch):
    """A quiet room with no backend failure is healthy, not a dead backend."""
    now = time.monotonic()
    monkeypatch.setattr(
        runtime_state, "current_meeting", SimpleNamespace(meeting_id="m"), raising=False
    )
    monkeypatch.setattr(runtime_state, "last_speech_audio_ts", now - 30.0, raising=False)
    runtime_state.metrics.last_final_ts = now - 20.0
    stall, _ = runtime_metrics._asr_health_conditions(now)
    assert not stall


def test_commit_updates_state_and_to_dict():
    now = time.monotonic()
    runtime_metrics._commit_asr_health("stalled", now)
    assert runtime_state.metrics.asr_health_state == "stalled"
    snap = runtime_state.metrics.to_dict()
    assert snap["asr_health"] == "stalled"
    assert "asr_health_since" in snap
