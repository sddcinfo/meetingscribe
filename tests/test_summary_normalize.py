"""Tests for the shared speaker-name normalizer.

Covers the field-coverage allowlist, the word-boundary regex, and the
load_normalized_summary integration entry point.
"""

from __future__ import annotations

import json

from meeting_scribe.server_support.summary_normalize import (
    apply_speaker_corrections,
    build_name_map,
    load_normalized_summary,
    recompute_speaker_stats_from_journal,
    refresh_summary_stats,
)


def _summary_with_speaker_3() -> dict:
    return {
        "executive_summary": "Speaker 3 opened the meeting.",
        "topics": [
            {"title": "Speaker 3's plan", "description": "Driven by Speaker 3."},
        ],
        "key_insights": [
            {
                "title": "Speaker 3 made a call",
                "description": "Speaker 3 advocated speed.",
                "speakers": ["Speaker 3", "Speaker 1"],
            }
        ],
        "action_items": [
            {
                "category": "Eng",
                "task": "Speaker 3 ships",
                "assignee": "Speaker 3",
            }
        ],
        "decisions": ["Adopt Speaker 3's approach"],
        "key_quotes": [
            {
                "text": "Speaker 3 said it.",
                "speaker": "Speaker 3",
                "context": "Talking about Speaker 3",
            }
        ],
        "speaker_stats": [{"name": "Speaker 3", "pct": 50}],
        "named_entities": {"people": ["Speaker 3-the-engineer"]},
    }


class TestBuildNameMap:
    def test_no_file_returns_empty(self, tmp_path):
        assert build_name_map(tmp_path) == {}

    def test_only_real_renames_in_map(self, tmp_path):
        (tmp_path / "detected_speakers.json").write_text(
            json.dumps(
                [
                    {"cluster_id": 1, "display_name": "Speaker 1"},  # placeholder - skip
                    {"cluster_id": 2, "display_name": "Bob"},  # real rename - keep
                    {"cluster_id": 3, "display_name": ""},  # empty - skip
                ]
            )
        )
        assert build_name_map(tmp_path) == {"Speaker 2": "Bob"}


class TestApplySpeakerCorrections:
    def test_noop_with_empty_map(self):
        s = _summary_with_speaker_3()
        out = apply_speaker_corrections(s, {})
        assert out == s

    def test_rewrites_every_allowlisted_field(self):
        out = apply_speaker_corrections(_summary_with_speaker_3(), {"Speaker 3": "Alice"})
        assert out["executive_summary"] == "Alice opened the meeting."
        assert out["topics"][0]["title"] == "Alice's plan"
        assert out["topics"][0]["description"] == "Driven by Alice."
        assert out["key_insights"][0]["title"] == "Alice made a call"
        assert out["key_insights"][0]["description"] == "Alice advocated speed."
        assert out["key_insights"][0]["speakers"] == ["Alice", "Speaker 1"]
        assert out["action_items"][0]["task"] == "Alice ships"
        assert out["action_items"][0]["assignee"] == "Alice"
        assert out["decisions"] == ["Adopt Alice's approach"]
        assert out["key_quotes"][0]["text"] == "Alice said it."
        assert out["key_quotes"][0]["speaker"] == "Alice"
        assert out["key_quotes"][0]["context"] == "Talking about Alice"
        assert out["speaker_stats"][0]["name"] == "Alice"

    def test_does_not_rewrite_named_entities(self):
        out = apply_speaker_corrections(_summary_with_speaker_3(), {"Speaker 3": "Alice"})
        # named_entities are extracted real names; they must pass through.
        assert out["named_entities"]["people"] == ["Speaker 3-the-engineer"]

    def test_word_boundary_regex(self):
        """Speaker 3 must not match inside Speaker 30."""
        s = {
            "executive_summary": "Cluster Speaker 3 and Speaker 30 spoke.",
        }
        out = apply_speaker_corrections(s, {"Speaker 3": "Alice"})
        assert out["executive_summary"] == "Cluster Alice and Speaker 30 spoke."

    def test_multiple_renames_in_one_pass(self):
        out = apply_speaker_corrections(
            _summary_with_speaker_3(),
            {"Speaker 3": "Alice", "Speaker 1": "Bob"},
        )
        assert out["key_insights"][0]["speakers"] == ["Alice", "Bob"]

    def test_source_summary_not_mutated(self):
        original = _summary_with_speaker_3()
        snapshot = json.loads(json.dumps(original))
        apply_speaker_corrections(original, {"Speaker 3": "Alice"})
        assert original == snapshot  # deep copy semantics


class TestLoadNormalizedSummary:
    def test_returns_none_when_missing(self, tmp_path):
        assert load_normalized_summary(tmp_path) is None

    def test_returns_normalized_when_rename_present(self, tmp_path):
        (tmp_path / "summary.json").write_text(json.dumps(_summary_with_speaker_3()))
        (tmp_path / "detected_speakers.json").write_text(
            json.dumps([{"cluster_id": 3, "display_name": "Alice"}])
        )
        out = load_normalized_summary(tmp_path)
        assert out is not None
        # Allowlisted fields are rewritten; named_entities is preserved
        # verbatim by design.
        assert "Alice" in out["executive_summary"]
        assert "Speaker 3" not in out["executive_summary"]
        assert out["named_entities"]["people"] == ["Speaker 3-the-engineer"]


class TestRecomputeSpeakerStats:
    """Regression: the 2026-05-26 test meeting had two clusters in
    ``detected_speakers.json`` but THREE rows in
    ``summary.speaker_stats`` (a frozen pre-consolidation snapshot).
    ``refresh_summary_stats`` must rebuild the array from the live
    journal so the UI's "N speakers" chip + the grid match reality.
    """

    def _write_meeting(self, dirpath, speakers, journal_events):
        """Lay down detected_speakers.json + journal.jsonl in ``dirpath``."""
        (dirpath / "detected_speakers.json").write_text(json.dumps(speakers))
        with (dirpath / "journal.jsonl").open("w") as f:
            for e in journal_events:
                f.write(json.dumps(e) + "\n")

    def test_returns_none_without_journal(self, tmp_path):
        assert recompute_speaker_stats_from_journal(tmp_path) is None

    def test_counts_unique_clusters_with_rename_applied(self, tmp_path):
        # Two clusters; speaker names taken from the LIVE speakers
        # file even when the journal carries the placeholder name.
        self._write_meeting(
            tmp_path,
            [
                {"cluster_id": 1, "display_name": "Angela", "identity": None},
                {"cluster_id": 2, "display_name": "Brad", "identity": None},
            ],
            [
                {
                    "start_ms": 0,
                    "end_ms": 5000,
                    "speakers": [{"cluster_id": 1, "display_name": "Speaker 1"}],
                },
                {
                    "start_ms": 5000,
                    "end_ms": 15000,
                    "speakers": [{"cluster_id": 2, "display_name": "Speaker 2"}],
                },
                {
                    "start_ms": 15000,
                    "end_ms": 20000,
                    "speakers": [{"cluster_id": 2, "display_name": "Speaker 2"}],
                },
            ],
        )
        out = recompute_speaker_stats_from_journal(tmp_path)
        assert out is not None
        assert [s["name"] for s in out] == ["Brad", "Angela"]
        assert [s["segments"] for s in out] == [2, 1]
        # Brad spoke 15s of 20s total = 75%.
        assert out[0]["pct"] == 75.0

    def test_orphan_cluster_falls_back_to_journal_name(self, tmp_path):
        # The journal references cluster_id=3 but the speakers file
        # only lists 1 and 2 (cluster 3 was merged away after a
        # re-diarize). The orphan event should still surface - falling
        # back to the journal's display_name - so we don't silently
        # vanish segments.
        self._write_meeting(
            tmp_path,
            [
                {"cluster_id": 1, "display_name": "Angela"},
                {"cluster_id": 2, "display_name": "Brad"},
            ],
            [
                {
                    "start_ms": 0,
                    "end_ms": 1000,
                    "speakers": [{"cluster_id": 3, "display_name": "Speaker 3"}],
                },
                {
                    "start_ms": 1000,
                    "end_ms": 5000,
                    "speakers": [{"cluster_id": 1, "display_name": "Speaker 1"}],
                },
            ],
        )
        out = recompute_speaker_stats_from_journal(tmp_path)
        names = [s["name"] for s in out]
        assert "Speaker 3" in names
        assert "Angela" in names


class TestRefreshSummaryStats:
    def test_overrides_frozen_speaker_stats(self, tmp_path):
        # Frozen summary claims 3 speakers; live data has 2.
        frozen = {
            "executive_summary": "old prose",
            "metadata": {"num_speakers": 3, "duration_min": 12},
            "speaker_stats": [
                {"name": "Speaker 3", "segments": 154, "speaking_seconds": 764},
                {"name": "Speaker 2", "segments": 15, "speaking_seconds": 75},
                {"name": "Speaker 1", "segments": 8, "speaking_seconds": 40},
            ],
        }
        (tmp_path / "detected_speakers.json").write_text(
            json.dumps(
                [
                    {"cluster_id": 1, "display_name": "Angela"},
                    {"cluster_id": 2, "display_name": "Brad"},
                ]
            )
        )
        with (tmp_path / "journal.jsonl").open("w") as f:
            for i in range(24):
                f.write(
                    json.dumps(
                        {
                            "start_ms": i * 1000,
                            "end_ms": i * 1000 + 500,
                            "speakers": [{"cluster_id": 1, "display_name": "Speaker 1"}],
                        }
                    )
                    + "\n"
                )
            for i in range(153):
                f.write(
                    json.dumps(
                        {
                            "start_ms": 30_000 + i * 1000,
                            "end_ms": 30_000 + i * 1000 + 800,
                            "speakers": [{"cluster_id": 2, "display_name": "Speaker 2"}],
                        }
                    )
                    + "\n"
                )

        out = refresh_summary_stats(frozen, tmp_path)

        # Counts now match diarization: 2 clusters, not 3.
        assert out["metadata"]["num_speakers"] == 2
        assert len(out["speaker_stats"]) == 2
        # Names follow the live speakers file (not the journal's
        # frozen "Speaker N" placeholders).
        names = {s["name"] for s in out["speaker_stats"]}
        assert names == {"Angela", "Brad"}
        # Unrelated metadata is preserved.
        assert out["metadata"]["duration_min"] == 12
        assert out["executive_summary"] == "old prose"
        # Source dict is not mutated.
        assert frozen["metadata"]["num_speakers"] == 3
        assert len(frozen["speaker_stats"]) == 3

    def test_noop_when_journal_missing(self, tmp_path):
        frozen = {"speaker_stats": [{"name": "Speaker 3"}], "metadata": {"num_speakers": 3}}
        out = refresh_summary_stats(frozen, tmp_path)
        # No journal → frozen values pass through unchanged.
        assert out == frozen
