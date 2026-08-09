"""v1 segmenter: SCRIBE_ASR_SEGMENTER=vad finalizes on a trailing pause.

``fixed`` (default) must stay byte-for-byte the historic behavior: finalize only
when the buffer reaches the sample threshold. ``vad`` should finalize earlier,
on a trailing silence after a minimum of speech, and never below that minimum
(so a single hesitation does not shatter one sentence into fragments). Pure unit
tests: no network, no GPU - they exercise the boundary-decision predicate only.
"""

from __future__ import annotations

import numpy as np

from meeting_scribe.backends.asr_vllm import SAMPLE_RATE, VllmASRBackend


def _fill(backend: VllmASRBackend, seconds: float, rms: float) -> None:
    n = int(seconds * SAMPLE_RATE)
    chunk = np.full(n, rms, dtype=np.float32)
    backend._buffer = [chunk]
    backend._buffer_samples = n


def test_fixed_is_default_and_thresholds_only_on_sample_count():
    backend = VllmASRBackend(buffer_seconds=3.5)
    assert backend._segmenter == "fixed"
    _fill(backend, 2.0, 0.1)  # below 3.5s threshold
    assert backend._segment_boundary_reached(watchdog_triggered=False) is False
    _fill(backend, 3.5, 0.1)  # at threshold
    assert backend._segment_boundary_reached(watchdog_triggered=False) is True


def test_vad_env_selects_segmenter(monkeypatch):
    monkeypatch.setenv("SCRIBE_ASR_SEGMENTER", "vad")
    backend = VllmASRBackend(buffer_seconds=3.5)
    assert backend._segmenter == "vad"


def test_vad_waits_for_minimum_speech(monkeypatch):
    monkeypatch.setenv("SCRIBE_ASR_SEGMENTER", "vad")
    monkeypatch.setenv("SCRIBE_ASR_VAD_MIN_MS", "1200")
    backend = VllmASRBackend(buffer_seconds=3.5)
    # Quiet buffer but below the minimum: a pause here must NOT finalize.
    _fill(backend, 0.5, 0.0)
    assert backend._vad_boundary_reached() is False


def test_vad_finalizes_on_trailing_pause(monkeypatch):
    monkeypatch.setenv("SCRIBE_ASR_SEGMENTER", "vad")
    monkeypatch.setenv("SCRIBE_ASR_VAD_MIN_MS", "1000")
    monkeypatch.setenv("SCRIBE_ASR_VAD_PAUSE_MS", "300")
    monkeypatch.setenv("SCRIBE_ASR_VAD_SILENCE_RMS", "0.004")
    backend = VllmASRBackend(buffer_seconds=3.5)
    # 1.5s of speech then 0.4s of near-silence: past the minimum, trailing
    # window is quiet -> a natural boundary well before the 3.5s threshold.
    speech = np.full(int(1.5 * SAMPLE_RATE), 0.1, dtype=np.float32)
    pause = np.zeros(int(0.4 * SAMPLE_RATE), dtype=np.float32)
    backend._buffer = [speech, pause]
    backend._buffer_samples = len(speech) + len(pause)
    assert backend._vad_boundary_reached() is True
    # Still speaking (loud tail) at the same length -> no boundary yet.
    backend._buffer = [speech, np.full(int(0.4 * SAMPLE_RATE), 0.1, dtype=np.float32)]
    backend._buffer_samples = len(speech) + int(0.4 * SAMPLE_RATE)
    assert backend._vad_boundary_reached() is False


def test_vad_hard_cap_forces_flush(monkeypatch):
    monkeypatch.setenv("SCRIBE_ASR_SEGMENTER", "vad")
    monkeypatch.setenv("SCRIBE_ASR_VAD_MAX_MS", "6000")
    backend = VllmASRBackend(buffer_seconds=3.5)
    # Continuous loud speech past the hard cap must finalize even with no pause.
    _fill(backend, 6.5, 0.1)
    assert backend._vad_boundary_reached() is True


def test_flush_sentinel_finalizes_under_vad(monkeypatch):
    monkeypatch.setenv("SCRIBE_ASR_SEGMENTER", "vad")
    backend = VllmASRBackend(buffer_seconds=3.5)
    _fill(backend, 0.6, 0.1)  # short tail, no pause, below minimum
    assert backend._vad_boundary_reached() is False
    # flush() drops the threshold to 0 to force the final segment out.
    backend._buffer_threshold = 0
    assert backend._segment_boundary_reached(watchdog_triggered=False) is True
