"""Tests for translation queue handling of ``SourceLanguageMismatch``.

W3 behaviour:
  * The translator backend raises ``SourceLanguageMismatch`` when the
    submitted text does not match its declared source language in a way
    we can't recover from (romaji-as-en, hangul-as-en/ja, etc.).
  * The queue writes a single FAILED result with
    ``reason="source_language_mismatch:..."`` and does NOT retry -
    the wrong-script retry path in queue.py must be short-circuited.
"""

from __future__ import annotations

import asyncio

import pytest

from meeting_scribe.backends.translate_vllm import SourceLanguageMismatch
from meeting_scribe.models import SpeakerAttribution, TranscriptEvent, TranslationStatus
from meeting_scribe.translation.queue import TranslationQueue


def _make_event(
    seg_id: str = "s1",
    text: str = "Speedo, kai sen gata ni tsuite wa marukawa.",
    language: str = "en",
) -> TranscriptEvent:
    return TranscriptEvent(
        segment_id=seg_id,
        text=text,
        language=language,
        is_final=True,
        start_ms=0,
        end_ms=4000,
        speakers=[SpeakerAttribution(cluster_id=0, source="test")],
    )


class TestQueueSourceLanguageMismatch:
    """The queue treats SourceLanguageMismatch as terminal - write
    FAILED with structured reason, do not retry."""

    @pytest.mark.asyncio
    async def test_mismatch_emits_failed_with_reason(self):
        results: list[TranscriptEvent] = []

        async def on_result(event: TranscriptEvent) -> None:
            results.append(event)

        class MismatchBackend:
            def __init__(self) -> None:
                self.calls = 0

            async def translate(
                self,
                text: str,
                source_language: str,
                target_language: str,
                **_kwargs,
            ) -> str:
                self.calls += 1
                raise SourceLanguageMismatch(
                    "romaji_as_en:run=7",
                    declared=source_language,
                    text=text[:80],
                )

        backend = MismatchBackend()
        q = TranslationQueue(on_result=on_result, languages=("ja", "en"))
        await q.start(backend)
        await q.submit(_make_event())
        await q.flush_merge_gate()

        for _ in range(50):
            if any(
                r.translation
                and r.translation.status == TranslationStatus.FAILED
                and (r.translation.reason or "").startswith("source_language_mismatch")
                for r in results
            ):
                break
            await asyncio.sleep(0.05)

        await q.stop()

        failed = [
            r for r in results if r.translation and r.translation.status == TranslationStatus.FAILED
        ]
        assert len(failed) == 1
        assert failed[0].translation is not None
        assert failed[0].translation.reason == "source_language_mismatch:romaji_as_en:run=7"

        # The backend must have been called exactly once - no retry on
        # SourceLanguageMismatch, unlike the wrong-script retry path.
        assert backend.calls == 1
