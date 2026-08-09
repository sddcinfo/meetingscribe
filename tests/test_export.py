"""Tests for meeting export - markdown, text, ZIP."""

from __future__ import annotations

import json
import zipfile
from io import BytesIO

from meeting_scribe.export import (
    _format_timestamp,
    _load_events_with_corrections,
    meeting_to_email_html,
    meeting_to_markdown,
    meeting_to_zip,
    transcript_to_text,
)


class TestTimestampFormatting:
    def test_zero(self):
        assert _format_timestamp(0) == "00:00"

    def test_seconds(self):
        assert _format_timestamp(45000) == "00:45"

    def test_minutes(self):
        assert _format_timestamp(125000) == "02:05"

    def test_hours(self):
        assert _format_timestamp(3723000) == "1:02:03"


class TestEventLoading:
    def test_loads_final_events(self, tmp_path):
        journal = tmp_path / "journal.jsonl"
        events = [
            {
                "segment_id": "s1",
                "text": "Hello",
                "is_final": True,
                "language": "en",
                "start_ms": 0,
                "end_ms": 1000,
            },
            {
                "segment_id": "s2",
                "text": "World",
                "is_final": True,
                "language": "en",
                "start_ms": 1000,
                "end_ms": 2000,
            },
            {"segment_id": "s3", "text": "partial", "is_final": False},
        ]
        journal.write_text("\n".join(json.dumps(e) for e in events))
        loaded = _load_events_with_corrections(journal)
        assert len(loaded) == 2  # Only finals

    def test_applies_speaker_corrections(self, tmp_path):
        journal = tmp_path / "journal.jsonl"
        events = [
            {
                "segment_id": "s1",
                "text": "Hello",
                "is_final": True,
                "language": "en",
                "start_ms": 0,
                "end_ms": 1000,
                "speakers": [{"identity": "Speaker 0"}],
            },
            {"type": "speaker_correction", "segment_id": "s1", "speaker_name": "Brad"},
        ]
        journal.write_text("\n".join(json.dumps(e) for e in events))
        loaded = _load_events_with_corrections(journal)
        assert loaded[0]["speakers"][0]["identity"] == "Brad"

    def test_skips_malformed_lines(self, tmp_path):
        journal = tmp_path / "journal.jsonl"
        journal.write_text(
            '{"segment_id":"s1","text":"OK","is_final":true,"language":"en","start_ms":0,"end_ms":1000}\nNOT_JSON\n'
        )
        loaded = _load_events_with_corrections(journal)
        assert len(loaded) == 1

    def test_empty_journal(self, tmp_path):
        journal = tmp_path / "journal.jsonl"
        journal.write_text("")
        loaded = _load_events_with_corrections(journal)
        assert loaded == []


class TestMarkdownExport:
    def _make_meeting_dir(self, tmp_path):
        d = tmp_path / "meeting"
        d.mkdir()
        (d / "journal.jsonl").write_text(
            json.dumps(
                {
                    "segment_id": "s1",
                    "text": "Hello world",
                    "is_final": True,
                    "language": "en",
                    "start_ms": 0,
                    "end_ms": 2000,
                    "speakers": [{"identity": "Brad"}],
                }
            )
        )
        (d / "summary.json").write_text(
            json.dumps(
                {
                    "executive_summary": "Test meeting about testing.",
                    "topics": [{"title": "Testing", "description": "Discussed tests"}],
                    "decisions": ["Write more tests"],
                    "action_items": [{"task": "Add tests", "assignee": "Brad"}],
                }
            )
        )
        return d

    def test_markdown_contains_summary(self, tmp_path):
        d = self._make_meeting_dir(tmp_path)
        md = meeting_to_markdown(d)
        assert "Test meeting about testing" in md

    def test_markdown_contains_transcript(self, tmp_path):
        d = self._make_meeting_dir(tmp_path)
        md = meeting_to_markdown(d)
        assert "Hello world" in md

    def test_markdown_contains_speaker(self, tmp_path):
        d = self._make_meeting_dir(tmp_path)
        md = meeting_to_markdown(d)
        assert "Brad" in md


class TestTextExport:
    def test_text_export_all_languages(self, tmp_path):
        journal = tmp_path / "journal.jsonl"
        journal.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "segment_id": "s1",
                            "text": "Hello",
                            "is_final": True,
                            "language": "en",
                            "start_ms": 0,
                            "end_ms": 1000,
                        }
                    ),
                    json.dumps(
                        {
                            "segment_id": "s2",
                            "text": "こんにちは",
                            "is_final": True,
                            "language": "ja",
                            "start_ms": 1000,
                            "end_ms": 2000,
                        }
                    ),
                ]
            )
        )
        txt = transcript_to_text(journal)
        assert "Hello" in txt
        assert "こんにちは" in txt

    def test_text_export_filtered(self, tmp_path):
        journal = tmp_path / "journal.jsonl"
        journal.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "segment_id": "s1",
                            "text": "Hello",
                            "is_final": True,
                            "language": "en",
                            "start_ms": 0,
                            "end_ms": 1000,
                        }
                    ),
                    json.dumps(
                        {
                            "segment_id": "s2",
                            "text": "こんにちは",
                            "is_final": True,
                            "language": "ja",
                            "start_ms": 1000,
                            "end_ms": 2000,
                        }
                    ),
                ]
            )
        )
        txt = transcript_to_text(journal, lang="en")
        assert "Hello" in txt
        assert "こんにちは" not in txt


def _v2_summary_fixture() -> dict:
    """Minimal v2 summary covering every section the email export
    renders. Speaker references use the literal placeholder pattern
    so we can also drive normalization tests off the same fixture."""
    return {
        "schema_version": 2,
        "executive_summary": "Speaker 3 led the discussion on the roadmap.",
        "key_insights": [
            {
                "title": "Insight one - Speaker 3 pivoted",
                "description": "Speaker 3 argued for a tighter scope.",
                "speakers": ["Speaker 3"],
            }
        ],
        "named_entities": {
            "companies": ["Dell"],
            "people": ["Alice Cooper"],
            "products": ["GB10"],
            "accounts": [],
        },
        "action_items": [
            {
                "category": "Engineering",
                "task": "Speaker 3 ships the prototype",
                "assignee": "Speaker 3",
            }
        ],
        "decisions": ["Adopt approach proposed by Speaker 3"],
        "key_quotes": [
            {
                "text": "Speaker 3 said: ship it.",
                "speaker": "Speaker 3",
                "context": "Talking about Speaker 3's plan",
            }
        ],
        "topics": [
            {
                "title": "Topic A (Speaker 3)",
                "description": "Discussed by Speaker 3.",
            }
        ],
        "speaker_stats": [
            {"name": "Speaker 3", "segments": 10, "speaking_seconds": 60, "pct": 86.9}
        ],
        "metadata": {
            "meeting_id": "m1",
            "duration_min": 15.0,
            "num_segments": 177,
            "num_speakers": 3,
            "languages": ["en"],
        },
    }


class TestHtmlExport:
    def _setup(self, tmp_path, *, renamed: bool = False):
        d = tmp_path / "meeting"
        d.mkdir()
        (d / "summary.json").write_text(json.dumps(_v2_summary_fixture()))
        if renamed:
            (d / "detected_speakers.json").write_text(
                json.dumps([{"cluster_id": 3, "display_name": "Alice"}])
            )
        return d

    def test_doctype_and_no_classes(self, tmp_path):
        d = self._setup(tmp_path)
        html = meeting_to_email_html(d)
        assert html.startswith("<!doctype html>")
        # No external <style> blocks or class= attrs - every style inlined
        # so Gmail/Outlook sanitizers don't drop the formatting.
        assert "<style" not in html
        assert ' class="' not in html
        assert " class='" not in html

    def test_no_unsafe_css_features(self, tmp_path):
        d = self._setup(tmp_path)
        html = meeting_to_email_html(d)
        # Email clients ignore these, so a survivor would be a styling
        # regression that won't render in production.
        assert "var(--" not in html
        assert "@media" not in html
        assert "animation:" not in html
        assert "grid-template" not in html.lower()

    def test_all_v2_sections_present(self, tmp_path):
        d = self._setup(tmp_path)
        html = meeting_to_email_html(d)
        for heading in (
            "Executive Summary",
            "Mentioned",
            "Key Insights",
            "Action Items",
            "Decisions",
            "Key Quotes",
            "Topics",
        ):
            assert heading in html, f"missing heading: {heading}"
        # Speaker Participation is intentionally dropped from the
        # email export 2026-05-26 (matches the operator's request:
        # keep the breakdown in the modal, omit it from paste-ready
        # email output). The in-modal view still renders it.
        assert "Speaker Participation" not in html

    def test_no_meta_chip_header_strip(self, tmp_path):
        """Header chips (duration · N speakers · M segments · langs ·
        meeting id) are absent in the email export. They live in the
        modal only - pasted email starts with Executive Summary.
        """
        d = self._setup(tmp_path)
        html = meeting_to_email_html(d)
        # The chip block is uniquely identified by the " segments"
        # token + the "id: <uuid>" pattern; both must be gone.
        assert " segments" not in html, "meta-chip header still rendered (e.g. '177 segments')"
        assert "id: meeting" not in html
        # Generic <title> stays meeting-id-free so Apple Mail's draft
        # subject doesn't end up a uuid.
        assert "<title>Meeting Summary</title>" in html

    def test_outer_wrapper_is_widened(self, tmp_path):
        """Wrapper width was bumped 720 → 1440 on 2026-05-26 - pin it."""
        d = self._setup(tmp_path)
        html = meeting_to_email_html(d)
        assert 'width="1440"' in html
        assert "width:1440px" in html
        assert 'width="720"' not in html
        assert "width:720px" not in html

    def test_escapes_user_content(self, tmp_path):
        d = tmp_path / "meeting"
        d.mkdir()
        s = _v2_summary_fixture()
        s["executive_summary"] = "Hostile <script>alert(1)</script> content"
        (d / "summary.json").write_text(json.dumps(s))
        html = meeting_to_email_html(d)
        assert "<script>alert(1)</script>" not in html
        assert "&lt;script&gt;" in html

    def test_rename_normalization_applied(self, tmp_path):
        d = self._setup(tmp_path, renamed=True)
        html = meeting_to_email_html(d)
        # The rename should propagate everywhere the email surfaces it.
        assert "Speaker 3" not in html
        # And "Alice" should appear in every field that contained the
        # placeholder.
        assert html.count("Alice") >= 5

    # Speaker stat bars are no longer rendered in the email export -
    # see ``test_all_v2_sections_present`` for the negative assertion.
    # The ``_speaker_stat_row_html`` helper stays in export.py for any
    # future "detailed report" surface that wants the bars back.


class TestZipExport:
    def test_zip_contains_journal(self, tmp_path):
        d = tmp_path / "meeting"
        d.mkdir()
        (d / "journal.jsonl").write_text('{"segment_id":"s1","text":"test","is_final":true}\n')
        (d / "meta.json").write_text('{"meeting_id":"test-123"}')
        data = meeting_to_zip(d)
        assert isinstance(data, bytes)
        buf = BytesIO(data)
        with zipfile.ZipFile(buf, "r") as zf:
            names = zf.namelist()
            assert any("journal" in n for n in names)
