"""SortformerBackend rolling-buffer clock realignment (outage-skew guard).

Callers pass ``sample_offset`` = the chunk's absolute sample index in the
recording (16 kHz, the same timebase ASR events use). Audio skipped during a
pyannote outage never reaches ``process_audio``, so stamping windows by the
count of samples actually received would shift every later diarization result
earlier by the gap. That silently defeats the time-overlap speaker matching in
the catch-up loop (observed live: 120s skew, resolved_total=0).

These tests keep every chunk below the flush threshold so ``process_audio``
never issues an HTTP call, which makes them pure state assertions.
"""

from __future__ import annotations

import numpy as np
import pytest

from meeting_scribe.backends.diarize_sortformer import SortformerBackend


def _chunk(seconds: float = 1.0) -> np.ndarray:
    return np.zeros(int(seconds * 16000), dtype=np.float32)


def _fresh_backend() -> SortformerBackend:
    be = SortformerBackend()
    # A non-None sentinel so process_audio clears the ``client is None`` early
    # return; the sub-flush chunk sizes below guarantee it is never dialled.
    be._client = object()
    return be


@pytest.mark.asyncio
async def test_contiguous_chunks_track_first_offset() -> None:
    be = _fresh_backend()
    # First chunk on an empty buffer adopts its offset with no gap check.
    await be.process_audio(_chunk(), sample_offset=8000)
    assert be._rolling_start_sample == 8000
    assert be._rolling_samples == 16000

    # Contiguous follow-on: expected_next == offset, so no reset.
    await be.process_audio(_chunk(), sample_offset=24000)
    assert be._rolling_start_sample == 8000
    assert be._rolling_samples == 32000
    assert len(be._rolling_audio) == 2


@pytest.mark.asyncio
async def test_gap_over_tolerance_clears_and_realigns() -> None:
    be = _fresh_backend()
    await be.process_audio(_chunk(), sample_offset=0)
    assert be._rolling_start_sample == 0
    assert be._rolling_samples == 16000

    # A 10s hole (the outage) is far past the 1s tolerance: buffer clears and
    # the clock realigns to the post-outage offset instead of counting the
    # skipped samples.
    post_outage_offset = 16000 + 10 * 16000
    await be.process_audio(_chunk(), sample_offset=post_outage_offset)
    assert be._rolling_start_sample == post_outage_offset
    assert be._rolling_samples == 16000  # only the new chunk survives
    assert len(be._rolling_audio) == 1
    assert be._samples_since_flush == 16000  # zeroed by the reset, then re-added


@pytest.mark.asyncio
async def test_sub_tolerance_jitter_does_not_reset() -> None:
    be = _fresh_backend()
    await be.process_audio(_chunk(), sample_offset=0)

    # A few samples of resampler rounding jitter must not be mistaken for a hole.
    await be.process_audio(_chunk(), sample_offset=16000 + 5)
    assert be._rolling_start_sample == 0
    assert be._rolling_samples == 32000
    assert len(be._rolling_audio) == 2
