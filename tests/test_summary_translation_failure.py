"""Regression tests for summary-translation failure handling and the
slide-pipeline runtime imports.

Two production breakages motivated these:

1. ``GET /summary?lang=ja`` silently fell back to the English source text
   when the vLLM backend was down, then CACHED that English under
   ``summary_ja.json``. The poisoned cache was served forever after, so a
   transient outage became a permanent "summary not translated" bug. The
   translation helper now raises instead of returning the original, so the
   endpoint can refuse to cache and surface a retryable error.

2. ``slides/job_pipeline.py`` imported ``TextRun`` from ``slides.convert``
   after the convert.py split moved it to ``slides.models``. Every deck
   upload crashed at the language-detection step, so nothing was ever
   translated. These imports are exercised lazily inside the pipeline, so a
   plain import-time check guards against the re-break.
"""

from __future__ import annotations

import pytest

from meeting_scribe.routes import meeting_crud
from meeting_scribe.runtime import state


def test_slide_pipeline_runtime_imports_resolve():
    # Mirrors the lazy import in SlideJobRunner._run_pipeline. A regression
    # (moving TextRun/SlideText again, or dropping the re-export) breaks the
    # whole slide-translation pipeline, so pin it here.
    from meeting_scribe.slides.convert import detect_slide_language
    from meeting_scribe.slides.models import SlideText, TextRun

    assert SlideText is not None
    assert TextRun is not None
    assert callable(detect_slide_language)


async def test_translate_text_empty_is_passthrough(monkeypatch):
    # Empty / whitespace input has nothing to translate. That is not a
    # failure and must not raise even with no backend.
    monkeypatch.setattr(state, "translate_backend", None, raising=False)
    assert await meeting_crud._translate_text_via_vllm("", "ja") == ""
    assert await meeting_crud._translate_text_via_vllm("   ", "ja") == "   "


async def test_translate_text_raises_when_backend_missing(monkeypatch):
    # The old behavior returned the original text here, which is what
    # poisoned the cache. It must now raise so the caller can refuse to
    # cache a non-translation.
    monkeypatch.setattr(state, "translate_backend", None, raising=False)
    with pytest.raises(meeting_crud.SummaryTranslationUnavailable):
        await meeting_crud._translate_text_via_vllm("hello world", "ja")


async def test_translate_text_raises_when_client_or_model_unset(monkeypatch):
    class _HalfReadyBackend:
        _client = None
        _model = None

    monkeypatch.setattr(state, "translate_backend", _HalfReadyBackend(), raising=False)
    with pytest.raises(meeting_crud.SummaryTranslationUnavailable):
        await meeting_crud._translate_text_via_vllm("hello world", "ja")


async def test_translate_summary_propagates_failure(monkeypatch):
    # The summary endpoint relies on _translate_summary propagating the
    # failure so it can return 503 and skip the cache write. Confirm a
    # single failing field aborts the whole translation.
    monkeypatch.setattr(state, "translate_backend", None, raising=False)
    summary = {"executive_summary": "A meeting happened.", "key_insights": []}
    with pytest.raises(meeting_crud.SummaryTranslationUnavailable):
        await meeting_crud._translate_summary(summary, "ja")
