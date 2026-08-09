"""Audio pre-processing helpers for the vLLM ASR backend.

Split out of ``asr_vllm.py`` to keep that module under the size ceiling.
The quiet-edge trimmer is a pure NumPy helper with no backend state, so it
sits cleanly on its own here and is imported back by the backend.
"""

from __future__ import annotations

import numpy as np

SAMPLE_RATE = 16000
_TRIM_FRAME_SAMPLES = int(0.05 * SAMPLE_RATE)
_TRIM_PAD_SAMPLES = int(0.20 * SAMPLE_RATE)
_TRIM_ACTIVE_RMS_MIN = 0.0012
_TRIM_ACTIVE_RMS_MAX = 0.0025
_MIN_TRIMMED_SPEECH_SAMPLES = int(0.25 * SAMPLE_RATE)


def _trim_quiet_edges(audio: np.ndarray) -> tuple[np.ndarray, int]:
    """Trim leading/trailing quiet frames before ASR.

    Qwen3-ASR is prone to hallucinating short phrases when a 3.5s buffer is
    mostly silence with a small speech tail. Keep the middle intact; only trim
    quiet edges and return the start offset adjustment in samples.
    """
    if len(audio) < _TRIM_FRAME_SAMPLES:
        return audio, 0

    frame_rms: list[float] = []
    for start in range(0, len(audio), _TRIM_FRAME_SAMPLES):
        frame = audio[start : start + _TRIM_FRAME_SAMPLES]
        if len(frame) == 0:
            continue
        frame_rms.append(float(np.sqrt(np.mean(frame**2))))

    if not frame_rms:
        return audio, 0

    # Adaptive and deliberately low: this is only for quiet edge padding, not
    # VAD. It must not erase soft/distant speakers in a larger room.
    floor = float(np.percentile(frame_rms, 20))
    active_threshold = min(
        _TRIM_ACTIVE_RMS_MAX,
        max(_TRIM_ACTIVE_RMS_MIN, floor * 2.5),
    )
    raw_active = [rms >= active_threshold for rms in frame_rms]
    active = []
    for i, is_active in enumerate(raw_active):
        if not is_active:
            active.append(False)
            continue
        has_neighbor = (i > 0 and raw_active[i - 1]) or (
            i + 1 < len(raw_active) and raw_active[i + 1]
        )
        clearly_loud = frame_rms[i] >= max(active_threshold * 3.0, 0.006)
        active.append(has_neighbor or clearly_loud)
    if not any(active):
        return audio, 0

    first = active.index(True) * _TRIM_FRAME_SAMPLES
    last = (len(active) - 1 - active[::-1].index(True) + 1) * _TRIM_FRAME_SAMPLES
    start = max(0, first - _TRIM_PAD_SAMPLES)
    end = min(len(audio), last + _TRIM_PAD_SAMPLES)
    trimmed = audio[start:end]
    if len(trimmed) < _MIN_TRIMMED_SPEECH_SAMPLES:
        return audio, 0
    return trimmed.astype(np.float32, copy=False), start
