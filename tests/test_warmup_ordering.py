"""Staged boot-warmup ordering: ASR first, translate next, TTS last (if desired).

Patches every init/ensure callable so the real ordering of
``runtime.warmup.warm_backends_staged`` is observable without booting the app.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from meeting_scribe.config import ServerConfig
from meeting_scribe.runtime import state as runtime_state
from meeting_scribe.runtime.metrics import Metrics
from meeting_scribe.runtime.synthetic_probe import ProbeResult
from meeting_scribe.runtime.warmup import warm_backends_staged

_PAIR = ["en", "ja"]


def _recorder(order, label, *, ret=None, raise_exc=None):
    """A sync side_effect that logs the call order and returns/raises."""

    def _se(*args, **kwargs):
        order.append(label)
        if raise_exc is not None:
            raise raise_exc
        return ret

    return _se


@pytest.fixture
def patched(monkeypatch):
    order: list[str] = []
    monkeypatch.setattr(runtime_state, "config", ServerConfig())
    monkeypatch.setattr(runtime_state, "metrics", Metrics())

    monkeypatch.setattr(
        "meeting_scribe.runtime.init.init_asr", AsyncMock(side_effect=_recorder(order, "asr"))
    )
    monkeypatch.setattr(
        "meeting_scribe.runtime.init.init_diarization",
        AsyncMock(side_effect=_recorder(order, "diar")),
    )
    monkeypatch.setattr(
        "meeting_scribe.runtime.translate_ready.ensure_translate_backend_ready",
        AsyncMock(side_effect=_recorder(order, "translate", ret=True)),
    )
    monkeypatch.setattr(
        "meeting_scribe.runtime.tts_ready.ensure_tts_backend_ready",
        AsyncMock(side_effect=_recorder(order, "tts")),
    )
    monkeypatch.setattr(
        "meeting_scribe.runtime.tts_ready.tts_desired", MagicMock(return_value=True)
    )
    # The TTS gate probe: report a usable translate path immediately.
    monkeypatch.setattr(
        "meeting_scribe.backends.model_detect.resolve_served_model", AsyncMock(return_value="m")
    )
    monkeypatch.setattr(
        "meeting_scribe.runtime.synthetic_probe.translate_synthetic_probe",
        AsyncMock(return_value=ProbeResult(status="ok", latency_ms=1.0)),
    )

    name_extractor = AsyncMock(side_effect=_recorder(order, "name"))
    furigana = AsyncMock(side_effect=_recorder(order, "furi"))
    return order, name_extractor, furigana


@pytest.mark.asyncio
async def test_stages_run_in_order(patched):
    order, name_extractor, furigana = patched
    await warm_backends_staged(_PAIR, name_extractor, furigana)

    # ASR completes (stage 1) strictly before translate bring-up (stage 2) starts.
    assert order.index("asr") < order.index("translate")
    # TTS (stage 3) starts last, after translate is usable.
    assert order.index("translate") < order.index("tts")
    assert order[-1] == "tts"


@pytest.mark.asyncio
async def test_tts_skipped_when_not_desired(patched, monkeypatch):
    order, name_extractor, furigana = patched
    monkeypatch.setattr(
        "meeting_scribe.runtime.tts_ready.tts_desired", MagicMock(return_value=False)
    )
    await warm_backends_staged(_PAIR, name_extractor, furigana)

    assert "asr" in order
    assert "translate" in order
    assert "tts" not in order  # stage 3 only warms TTS when it is wanted


@pytest.mark.asyncio
async def test_failing_asr_still_runs_later_stages(patched, monkeypatch):
    order, name_extractor, furigana = patched
    monkeypatch.setattr(
        "meeting_scribe.runtime.init.init_asr",
        AsyncMock(side_effect=_recorder(order, "asr", raise_exc=RuntimeError("asr down"))),
    )
    await warm_backends_staged(_PAIR, name_extractor, furigana)

    # Stage 1 failed but stages 2 and 3 still ran (the retry loop heals ASR).
    assert "asr" in order
    assert "translate" in order
    assert "tts" in order
