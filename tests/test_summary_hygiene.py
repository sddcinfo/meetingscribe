"""Tests for the pre-summary transcript hygiene filter.

``build_transcript_text`` and ``compute_hygiene_stats`` share a private
dedup helper so the summary LLM input and the eager-summary promotion
hygiene ratio are computed from the same set of events.
"""

from __future__ import annotations

import json
from pathlib import Path

from meeting_scribe.summary import (
    _is_hygienic,
    build_transcript_text,
    compute_hygiene_stats,
)


def _seg(
    sid: str,
    text: str,
    language: str = "en",
    *,
    revision: int = 1,
    is_final: bool = True,
    start_ms: int = 0,
    end_ms: int = 4000,
    translation: dict | None = None,
) -> dict:
    return {
        "segment_id": sid,
        "revision": revision,
        "is_final": is_final,
        "start_ms": start_ms,
        "end_ms": end_ms,
        "language": language,
        "text": text,
        "speakers": [],
        "translation": translation,
    }


def _write_journal(meeting_dir: Path, events: list[dict]) -> None:
    meeting_dir.mkdir(parents=True, exist_ok=True)
    with (meeting_dir / "journal.jsonl").open("w") as f:
        for e in events:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")


class TestIsHygienic:
    """Unit-level checks on the row-level hygiene predicate."""

    def test_clean_english_kept(self):
        assert _is_hygienic(_seg("c1", "Hello, how are you?", "en"))

    def test_clean_japanese_kept(self):
        assert _is_hygienic(_seg("c2", "こんにちは、お元気ですか？", "ja"))

    def test_romaji_run_dropped(self):
        assert not _is_hygienic(_seg("d1", "Speedo, kai sen gata ni tsuite wa marukawa.", "en"))

    def test_honorific_dropped(self):
        assert not _is_hygienic(
            _seg("d2", "Oda-san, so I understand, so the agent will put.", "en")
        )

    def test_hangul_in_ja_dropped(self):
        assert not _is_hygienic(_seg("d3", "Ah, 운영 회사 니 쪽에 집어 넣まれ TIS.", "ja"))

    def test_rejected_translation_dropped(self):
        ev = _seg("d4", "Pure English content here", "en")
        ev["translation"] = {
            "status": "failed",
            "reason": "source_language_mismatch:romaji_as_en:run=5",
        }
        assert not _is_hygienic(ev)

    def test_retryable_failure_kept(self):
        """A FAILED status without a source_language_mismatch reason is
        a retryable backend hiccup - keep the row, since the source
        text itself is fine."""
        ev = _seg("c3", "This is real English content.", "en")
        ev["translation"] = {"status": "failed", "reason": None}
        assert _is_hygienic(ev)


class TestComputeHygieneStats:
    """Counts come from the same dedup + filter as build_transcript_text."""

    def test_empty_meeting(self, tmp_path):
        kept, dropped = compute_hygiene_stats(tmp_path)
        assert (kept, dropped) == (0, 0)

    def test_all_clean(self, tmp_path):
        _write_journal(
            tmp_path,
            [
                _seg("c1", "Hello.", "en", start_ms=0),
                _seg("c2", "こんにちは。", "ja", start_ms=1000),
            ],
        )
        kept, dropped = compute_hygiene_stats(tmp_path)
        assert kept == 2
        assert dropped == 0

    def test_mixed(self, tmp_path):
        _write_journal(
            tmp_path,
            [
                _seg("c1", "Hello.", "en", start_ms=0),
                _seg(
                    "d1",
                    "Speedo, kai sen gata ni tsuite wa marukawa.",
                    "en",
                    start_ms=1000,
                ),
                _seg(
                    "d2",
                    "Ah, 운영 회사 니 쪽에 집어 넣まれ TIS.",
                    "ja",
                    start_ms=2000,
                ),
                _seg("c2", "Thank you.", "en", start_ms=3000),
            ],
        )
        kept, dropped = compute_hygiene_stats(tmp_path)
        assert kept == 2
        assert dropped == 2


class TestBuildTranscriptText:
    """The summary input is the filtered set; dropped rows must not
    show up in the formatted transcript."""

    def test_filters_propagate_to_transcript(self, tmp_path):
        _write_journal(
            tmp_path,
            [
                _seg("c1", "Hello.", "en", start_ms=0),
                _seg(
                    "d1",
                    "Speedo, kai sen gata ni tsuite wa marukawa.",
                    "en",
                    start_ms=1000,
                ),
                _seg("c2", "Goodbye.", "en", start_ms=2000),
            ],
        )
        events, transcript = build_transcript_text(tmp_path)
        assert len(events) == 2
        assert "Speedo" not in transcript
        assert "Hello" in transcript
        assert "Goodbye" in transcript

    def test_returns_empty_on_no_clean_events(self, tmp_path):
        _write_journal(
            tmp_path,
            [
                _seg(
                    "d1",
                    "Speedo, kai sen gata ni tsuite wa marukawa.",
                    "en",
                    start_ms=0,
                ),
                _seg(
                    "d2",
                    "Yosasa, Nokosasa, Yamatsuka.",
                    "en",
                    start_ms=1000,
                ),
            ],
        )
        events, transcript = build_transcript_text(tmp_path)
        assert events == []
        assert transcript == ""
