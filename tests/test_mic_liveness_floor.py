"""Regression: capture-liveness floor calibration (2026-05-29).

The mic-liveness signal (``state.last_nonzero_audio_ts``, bumped in
``ws.audio_input._handle_audio``) must distinguish a *genuinely-alive*
mic from a *dead/muted* one - and nothing else. The bar is exact digital
zero, not loudness.

Why this exists: the Dell SL525 speakerphone's aggressive AI
noise-cancellation gates a quiet room down to a ~2 int16-LSB (6.1e-5)
idle peak. The old floor (1e-4 ≈ 3.3 LSB) classified that genuinely-live
mic as dead, so meeting-start sat for up to ``SCRIBE_PREFLIGHT_BUDGET_S``
waiting for the operator to *speak* - and the first words were lost. The
floor was lowered to ~1 LSB (3e-5): a working mic emits at least one full
LSB of noise; only digital silence (hardware mute / dead ADC /
BT-multipoint stealing the USB mic) emits none.
"""

from __future__ import annotations

import time
from unittest.mock import AsyncMock

import numpy as np
import pytest

from meeting_scribe.runtime import state
from meeting_scribe.ws import audio_input


class _IdentityResampler:
    def resample(self, source: np.ndarray, *, source_rate: int, target_rate: int) -> np.ndarray:
        return source


@pytest.fixture
def _quiet_pipeline(monkeypatch: pytest.MonkeyPatch):
    """Wire ``_handle_audio`` to run end-to-end without real backends.

    Recording/ASR/diarize are off (None) so the function exercises the
    liveness-bump path and returns cleanly; the bump happens before any
    of those downstream branches.
    """
    monkeypatch.setattr(state, "resampler", _IdentityResampler())
    monkeypatch.setattr(state, "asr_backend", None)
    monkeypatch.setattr(state, "diarize_backend", None)
    monkeypatch.setattr(state, "audio_writer", None)
    monkeypatch.setattr(state, "meeting_start_time", 0.0)
    monkeypatch.setattr(state, "current_meeting", None)
    monkeypatch.setattr(state, "mic_input_muted", False, raising=False)
    monkeypatch.setattr(audio_input, "_broadcast_json", AsyncMock())
    state.metrics.audio_chunks = 0
    state.metrics.audio_seconds = 0.0
    state.last_nonzero_audio_ts = 0.0


def _payload(samples: np.ndarray) -> bytes:
    return (16000).to_bytes(4, "little") + samples.astype(np.int16).tobytes()


@pytest.mark.asyncio
async def test_sl525_idle_noise_floor_counts_as_alive(_quiet_pipeline) -> None:
    """A frame at the SL525's measured idle peak (2 int16 LSB = 6.1e-5)
    bumps the liveness timestamp - it is a live mic, not a dead one."""
    epoch = time.monotonic()
    # 2-LSB idle floor: below the old 1e-4 floor, above the 3e-5 floor.
    await audio_input._handle_audio(_payload(np.array([0, 2, 0, -2] * 256)))
    assert state.last_nonzero_audio_ts > epoch


@pytest.mark.asyncio
async def test_exact_digital_zero_stays_dead(_quiet_pipeline) -> None:
    """An all-zero frame (hardware mute / dead ADC / multipoint-muted USB)
    must NOT bump the liveness timestamp - the dead-mic guard holds."""
    await audio_input._handle_audio(_payload(np.zeros(1024)))
    assert state.last_nonzero_audio_ts == 0.0
