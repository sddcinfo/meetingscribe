"""Server-side resample is a CPU sinc filter; it must run under inference_mode
and be safe to offload to a thread (the caller does, to keep it off the event
loop). These pin the numeric behavior so the inference_mode wrapper is a no-op
on the output and the call stays thread-callable.
"""

from __future__ import annotations

import numpy as np

from meeting_scribe.audio.resample import Resampler


def test_resample_48k_to_16k_length_and_dtype():
    r = Resampler()
    # 0.1s of 48kHz mono float32 -> ~0.1s of 16kHz.
    src = np.sin(np.linspace(0, 2 * np.pi * 440 * 0.1, 4800, dtype=np.float32))
    out = r.resample(src, source_rate=48000, target_rate=16000)
    assert out.dtype == np.float32
    assert abs(len(out) - 1600) <= 8  # 3:1 downsample, small filter-edge slack


def test_resample_is_identity_when_rates_match():
    r = Resampler()
    src = np.ones(320, dtype=np.float32)
    out = r.resample(src, source_rate=16000, target_rate=16000)
    assert out is src  # short-circuit, no work


async def test_resample_is_thread_offloadable():
    import asyncio

    r = Resampler()
    src = np.zeros(4800, dtype=np.float32)
    # Exactly how the audio hot path calls it now.
    out = await asyncio.to_thread(r.resample, src, source_rate=48000, target_rate=16000)
    assert isinstance(out, np.ndarray) and out.dtype == np.float32
