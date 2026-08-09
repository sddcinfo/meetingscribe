"""Tests for the reprocess-version snapshot + diff tooling in
``meeting_scribe.versions``.

The module is mostly pure functions over a meetings/{id}/versions/
on-disk layout, so most of these tests construct a tmp meeting dir,
seed it with the artifacts the production code writes, and verify
the outputs.
"""

from __future__ import annotations

import json
from pathlib import Path

from meeting_scribe import versions

# ──────────────────────────────────────────────────────────────────
# Pure helpers
# ──────────────────────────────────────────────────────────────────


class TestSlugify:
    def test_simple_label(self):
        assert versions._slugify("post-dutch-fix") == "post-dutch-fix"

    def test_strips_unsafe_chars(self):
        assert versions._slugify("hello world / 123!") == "hello-world-123"

    def test_collapses_runs_of_dashes(self):
        # Underscores are kept; only runs of dashes collapse.
        assert versions._slugify("a---b___c") == "a-b___c"

    def test_strips_leading_trailing_dashes(self):
        assert versions._slugify("---trim me---") == "trim-me"

    def test_truncates_at_48_chars(self):
        long = "x" * 80
        assert len(versions._slugify(long)) == 48

    def test_empty_falls_back_to_v(self):
        assert versions._slugify("") == "v"
        assert versions._slugify("---") == "v"


class TestVerdict:
    def test_within_threshold_is_same(self):
        assert versions._verdict(0.04, higher_better=True) == "same"
        assert versions._verdict(-0.04, higher_better=True) == "same"

    def test_higher_better_positive_delta_is_better(self):
        assert versions._verdict(0.10, higher_better=True) == "better"

    def test_higher_better_negative_delta_is_worse(self):
        assert versions._verdict(-0.10, higher_better=True) == "worse"

    def test_lower_better_negative_delta_is_better(self):
        # speakers.count uses higher_better=False - fewer is better
        assert versions._verdict(-0.20, higher_better=False) == "better"

    def test_lower_better_positive_delta_is_worse(self):
        assert versions._verdict(0.20, higher_better=False) == "worse"

    def test_custom_threshold(self):
        assert versions._verdict(0.06, higher_better=True, threshold=0.10) == "same"


class TestRel:
    def test_both_zero(self):
        assert versions._rel(0, 0) == 0.0

    def test_zero_baseline_positive_compare(self):
        assert versions._rel(0, 5) == 1.0

    def test_zero_baseline_negative_compare(self):
        assert versions._rel(0, -5) == -1.0

    def test_increase(self):
        assert versions._rel(10.0, 12.0) == 0.2

    def test_decrease(self):
        assert versions._rel(10.0, 8.0) == -0.2


# ──────────────────────────────────────────────────────────────────
# Snapshot + list
# ──────────────────────────────────────────────────────────────────


def _seed_meeting(tmp: Path) -> Path:
    """Build a minimal meeting dir with the files snapshot_meeting copies."""
    m = tmp / "meeting-001"
    m.mkdir()
    (m / "journal.jsonl").write_text(
        '{"type":"transcript","is_final":true,"segment_id":"s1","revision":1,'
        '"text":"hello","language":"en","start_ms":0,"end_ms":1000,'
        '"speakers":[{"cluster_id":1}],'
        '"translation":{"text":"こんにちは"}}\n'
    )
    (m / "summary.json").write_text(
        json.dumps(
            {
                "executive_summary": "short",
                "key_insights": ["a", "b"],
                "action_items": ["x"],
                "topics": [],
                "decisions": [],
                "key_quotes": [],
                "schema_version": 3,
            }
        )
    )
    (m / "timeline.json").write_text(
        json.dumps(
            {
                "duration_ms": 1000,
                "segments": [
                    {"speaker_id": "a", "start_ms": 0, "end_ms": 1000},
                    {"speaker_id": "b", "start_ms": 1000, "end_ms": 2000},
                ],
            }
        )
    )
    (m / "detected_speakers.json").write_text(
        json.dumps([{"display_name": "Alice", "segment_count": 5}])
    )
    return m


class TestSnapshotMeeting:
    def test_returns_none_without_journal(self, tmp_path):
        m = tmp_path / "empty"
        m.mkdir()
        assert versions.snapshot_meeting(m, "label") is None

    def test_copies_only_existing_snapshot_files(self, tmp_path):
        m = _seed_meeting(tmp_path)
        snap = versions.snapshot_meeting(m, "post-fix")
        assert snap is not None
        assert snap.parent == m / "versions"
        assert snap.name.endswith("__post-fix")
        # All seeded files copied
        for name in ("journal.jsonl", "summary.json", "timeline.json", "detected_speakers.json"):
            assert (snap / name).exists()
        # Non-seeded snapshot files don't error
        assert not (snap / "speaker_lanes.json").exists()

    def test_writes_manifest(self, tmp_path):
        m = _seed_meeting(tmp_path)
        snap = versions.snapshot_meeting(m, "post-fix", inputs={"asr_url": "http://x"})
        assert snap is not None
        manifest = json.loads((snap / "manifest.json").read_text())
        assert manifest["label"] == "post-fix"
        assert manifest["source"] == "auto:reprocess"
        assert manifest["inputs"] == {"asr_url": "http://x"}
        assert "journal.jsonl" in manifest["files"]

    def test_no_label_no_suffix(self, tmp_path):
        m = _seed_meeting(tmp_path)
        snap = versions.snapshot_meeting(m, None)
        assert snap is not None
        assert "__" not in snap.name

    def test_source_override_lands_in_manifest(self, tmp_path):
        m = _seed_meeting(tmp_path)
        snap = versions.snapshot_meeting(m, "baseline", source="manual:cli")
        assert snap is not None
        manifest = json.loads((snap / "manifest.json").read_text())
        assert manifest["source"] == "manual:cli"

    def test_source_defaults_to_auto_reprocess(self, tmp_path):
        m = _seed_meeting(tmp_path)
        snap = versions.snapshot_meeting(m, "x")
        assert snap is not None
        manifest = json.loads((snap / "manifest.json").read_text())
        assert manifest["source"] == "auto:reprocess"

    def test_copies_meta_json_sidecar_and_hashes_it(self, tmp_path):
        """Phase 0.4: meta.json is copied verbatim into the snapshot dir
        and its sha256 lands in manifest.input_hashes so a future
        operator can verify the experiment inputs."""
        m = _seed_meeting(tmp_path)
        (m / "meta.json").write_text(
            json.dumps({"meeting_id": "abc", "language_pair": ["en", "ja"]})
        )
        snap = versions.snapshot_meeting(m, "with-meta")
        assert snap is not None
        assert (snap / "meta.json").exists()
        manifest = json.loads((snap / "manifest.json").read_text())
        assert "meta.json" in manifest["sidecars"]
        assert "meta.json" in manifest["input_hashes"]
        import hashlib

        expected = hashlib.sha256((m / "meta.json").read_bytes()).hexdigest()
        assert manifest["input_hashes"]["meta.json"] == expected

    def test_copies_glossary_and_attendees_sidecars_when_present(self, tmp_path):
        """Phase 1's per-meeting glossary + attendee roster must travel
        into the snapshot. Absent files are silently skipped."""
        m = _seed_meeting(tmp_path)
        (m / "glossary.json").write_text(json.dumps({"terms": {"RFI": "RFI", "Dell": "Dell"}}))
        (m / "attendees.json").write_text(json.dumps({"attendees": ["Tanaka", "Nakajima"]}))
        snap = versions.snapshot_meeting(m, "with-sidecars")
        assert snap is not None
        manifest = json.loads((snap / "manifest.json").read_text())
        assert set(manifest["sidecars"]) >= {"glossary.json", "attendees.json"}
        assert (snap / "glossary.json").exists()
        assert (snap / "attendees.json").exists()
        assert "glossary.json" in manifest["input_hashes"]
        assert "attendees.json" in manifest["input_hashes"]

    def test_missing_sidecars_are_silently_skipped(self, tmp_path):
        """Old meetings recorded before Phase 1 don't have glossary.json
        / attendees.json - input_hashes must omit them rather than
        recording placeholder zeros."""
        m = _seed_meeting(tmp_path)
        snap = versions.snapshot_meeting(m, "no-sidecars")
        assert snap is not None
        manifest = json.loads((snap / "manifest.json").read_text())
        # _seed_meeting doesn't write meta.json either - so sidecars +
        # input_hashes are fully empty for this case.
        assert manifest["sidecars"] == []
        assert manifest["input_hashes"] == {}

    def test_experiment_dict_lands_in_manifest(self, tmp_path):
        """Phase 0.4: typed determinism knobs (replay_mode, seed,
        temperatures) ride alongside the existing free-form `inputs`
        dict - operators read the manifest later to learn what knob
        produced a given journal."""
        m = _seed_meeting(tmp_path)
        snap = versions.snapshot_meeting(
            m,
            "exp",
            experiment={
                "replay_mode": "R",
                "asr_temperature": 0.01,
                "translate_temperature": 0.0,
                "seed": 42,
            },
        )
        assert snap is not None
        manifest = json.loads((snap / "manifest.json").read_text())
        assert manifest["experiment"]["replay_mode"] == "R"
        assert manifest["experiment"]["seed"] == 42
        assert manifest["experiment"]["asr_temperature"] == 0.01
        assert manifest["experiment"]["translate_temperature"] == 0.0

    def test_no_experiment_field_when_not_provided(self, tmp_path):
        """Manual snapshots without an experiment dict keep the manifest
        small - readers can rely on `experiment in manifest` to mean
        'this was a typed run'."""
        m = _seed_meeting(tmp_path)
        snap = versions.snapshot_meeting(m, "plain")
        assert snap is not None
        manifest = json.loads((snap / "manifest.json").read_text())
        assert "experiment" not in manifest


class TestListVersions:
    def test_empty_when_no_versions_dir(self, tmp_path):
        m = tmp_path / "m"
        m.mkdir()
        assert versions.list_versions(m) == []

    def test_returns_newest_first(self, tmp_path):
        m = _seed_meeting(tmp_path)
        # Two snapshots - names are timestamped, second sorts after
        snap1 = versions.snapshot_meeting(m, "first")
        # bump the snap1 name so we can guarantee sort order independent of clock
        renamed = snap1.parent / ("0001-01-01T00-00-00__first")
        snap1.rename(renamed)
        snap2 = versions.snapshot_meeting(m, "second")
        listing = versions.list_versions(m)
        assert len(listing) == 2
        assert listing[0]["name"] == snap2.name  # newest first
        assert listing[1]["name"] == "0001-01-01T00-00-00__first"

    def test_corrupt_manifest_does_not_crash(self, tmp_path):
        m = _seed_meeting(tmp_path)
        snap = versions.snapshot_meeting(m, "x")
        (snap / "manifest.json").write_text("{not json")
        listing = versions.list_versions(m)
        assert listing[0]["manifest"]["_parse_error"] is True


# ──────────────────────────────────────────────────────────────────
# Per-artifact summarizers
# ──────────────────────────────────────────────────────────────────


class TestSummarizeJournal:
    def test_missing_returns_present_false(self, tmp_path):
        out = versions._summarize_journal(tmp_path / "missing.jsonl")
        assert out == {"present": False}

    def test_basic_counts(self, tmp_path):
        p = tmp_path / "j.jsonl"
        p.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "transcript",
                            "is_final": True,
                            "segment_id": "s1",
                            "revision": 1,
                            "text": "hi",
                            "language": "en",
                            "start_ms": 0,
                            "end_ms": 500,
                            "speakers": [{"cluster_id": 1}],
                            "translation": {"text": "hola"},
                        }
                    ),
                    json.dumps(
                        {
                            "type": "transcript",
                            "is_final": True,
                            "segment_id": "s2",
                            "revision": 1,
                            "text": "yo",
                            "language": "en",
                            "start_ms": 500,
                            "end_ms": 800,
                            "speakers": [{"cluster_id": 2}],
                            "translation": {"text": "hola"},
                        }
                    ),
                    "",  # blank line
                    "{not json",  # malformed line - skipped
                    json.dumps(
                        {  # speaker_correction is filtered
                            "type": "speaker_correction",
                            "segment_id": "s3",
                            "is_final": True,
                        }
                    ),
                ]
            )
        )
        out = versions._summarize_journal(p)
        assert out["present"] is True
        assert out["segment_count"] == 2
        assert out["language_counts"] == {"en": 2}
        assert out["translated_segments"] == 2
        assert out["translation_coverage"] == 1.0
        assert out["total_text_chars"] == 4  # "hi" + "yo"
        assert out["unique_clusters_in_journal"] == 2
        assert out["total_speech_ms"] == 800  # 500 + 300

    def test_higher_revision_overrides_same_segment(self, tmp_path):
        p = tmp_path / "j.jsonl"
        p.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "transcript",
                            "is_final": True,
                            "segment_id": "s1",
                            "revision": 1,
                            "text": "draft",
                            "language": "en",
                            "start_ms": 0,
                            "end_ms": 1000,
                        }
                    ),
                    json.dumps(
                        {
                            "type": "transcript",
                            "is_final": True,
                            "segment_id": "s1",
                            "revision": 5,
                            "text": "final-text",
                            "language": "en",
                            "start_ms": 0,
                            "end_ms": 1000,
                        }
                    ),
                ]
            )
        )
        out = versions._summarize_journal(p)
        assert out["segment_count"] == 1
        assert out["total_text_chars"] == len("final-text")


class TestSummarizeSpeakers:
    def test_missing(self, tmp_path):
        assert versions._summarize_speakers(tmp_path / "x.json") == {"present": False}

    def test_basic_list(self, tmp_path):
        p = tmp_path / "s.json"
        p.write_text(
            json.dumps(
                [
                    {"display_name": "A", "segment_count": 3},
                    {"display_name": "B", "segment_count": 7},
                ]
            )
        )
        out = versions._summarize_speakers(p)
        assert out["count"] == 2
        assert out["labels"] == ["A", "B"]
        assert out["segment_counts_per_speaker"] == [3, 7]

    def test_invalid_shape(self, tmp_path):
        p = tmp_path / "s.json"
        p.write_text(json.dumps({"not": "a list"}))
        out = versions._summarize_speakers(p)
        assert out == {"present": True, "count": 0}

    def test_parse_error(self, tmp_path):
        p = tmp_path / "s.json"
        p.write_text("garbage")
        assert versions._summarize_speakers(p)["_parse_error"] is True


class TestSummarizeSummaryDoc:
    def test_missing(self, tmp_path):
        assert versions._summarize_summary_doc(tmp_path / "x") == {"present": False}

    def test_full_doc(self, tmp_path):
        p = tmp_path / "summary.json"
        p.write_text(
            json.dumps(
                {
                    "executive_summary": "abc",
                    "key_insights": [1, 2, 3],
                    "action_items": [{"text": "x"}],
                    "topics": [],
                    "decisions": [{}, {}],
                    "key_quotes": [],
                    "schema_version": 3,
                }
            )
        )
        out = versions._summarize_summary_doc(p)
        assert out["executive_summary_chars"] == 3
        assert out["key_insights_count"] == 3
        assert out["action_items_count"] == 1
        assert out["decisions_count"] == 2
        assert out["schema_version"] == 3

    def test_invalid_shape(self, tmp_path):
        p = tmp_path / "s.json"
        p.write_text(json.dumps([1, 2, 3]))
        out = versions._summarize_summary_doc(p)
        assert out == {"present": True, "_invalid_shape": True}


class TestSummarizeTimeline:
    def test_missing(self, tmp_path):
        assert versions._summarize_timeline(tmp_path / "x") == {"present": False}

    def test_unique_speakers_and_count(self, tmp_path):
        p = tmp_path / "t.json"
        p.write_text(
            json.dumps(
                {
                    "duration_ms": 5000,
                    "segments": [
                        {"speaker_id": "alice"},
                        {"speaker_id": "bob"},
                        {"speaker_id": "alice"},
                        {},  # missing speaker_id - filtered
                    ],
                }
            )
        )
        out = versions._summarize_timeline(p)
        assert out["duration_ms"] == 5000
        assert out["segment_count"] == 4
        assert out["unique_speaker_ids"] == ["alice", "bob"]


# ──────────────────────────────────────────────────────────────────
# Composite metrics + diff
# ──────────────────────────────────────────────────────────────────


class TestMetricsFor:
    def test_metrics_for_current_pulls_top_level_files(self, tmp_path):
        m = _seed_meeting(tmp_path)
        out = versions.metrics_for_current(m)
        assert out["journal"]["segment_count"] == 1
        assert out["speakers"]["count"] == 1
        assert out["summary"]["key_insights_count"] == 2
        assert out["timeline"]["duration_ms"] == 1000

    def test_metrics_for_version_reads_snapshot(self, tmp_path):
        m = _seed_meeting(tmp_path)
        snap = versions.snapshot_meeting(m, "x")
        out = versions.metrics_for_version(m, snap.name)
        assert out["journal"]["segment_count"] == 1


class TestDiffVersions:
    def _metrics(self, segments=10, chars=100, speakers=2):
        return {
            "journal": {
                "segment_count": segments,
                "total_text_chars": chars,
                "translation_coverage": 1.0,
                "total_speech_ms": 1000,
                "language_counts": {"en": segments},
            },
            "speakers": {"count": speakers},
            "summary": {
                "key_insights_count": 5,
                "action_items_count": 2,
                "executive_summary_chars": 200,
            },
        }

    def test_no_change_marks_all_same(self):
        out = versions.diff_versions(self._metrics(), self._metrics())
        assert out["totals"]["same"] >= 6  # most dimensions
        assert out["totals"]["better"] == 0
        assert out["totals"]["worse"] == 0

    def test_more_text_chars_is_better(self):
        out = versions.diff_versions(self._metrics(chars=100), self._metrics(chars=200))
        assert out["dimensions"]["transcript.total_text_chars"]["verdict"] == "better"

    def test_more_speakers_is_worse(self):
        # speakers.count has higher_better=False
        out = versions.diff_versions(self._metrics(speakers=2), self._metrics(speakers=10))
        assert out["dimensions"]["speakers.count"]["verdict"] == "worse"

    def test_emits_language_distribution_info(self):
        a = self._metrics(segments=10)
        b = self._metrics(segments=20)
        out = versions.diff_versions(a, b)
        assert out["language_distribution"]["baseline"] == {"en": 10}
        assert out["language_distribution"]["compare"] == {"en": 20}


# ──────────────────────────────────────────────────────────────────
# CLI: versions snapshot
# ──────────────────────────────────────────────────────────────────


class TestVersionsSnapshotCLI:
    def test_snapshot_writes_labeled_dir_with_manual_source(self, tmp_path, monkeypatch):
        from click.testing import CliRunner

        from meeting_scribe.cli import cli

        meetings = tmp_path / "meetings"
        meetings.mkdir()
        meeting_id = "abc-123"
        m = meetings / meeting_id
        _seed_meeting(meetings)
        # _seed_meeting names the dir "meeting-001"; rename to our id.
        (meetings / "meeting-001").rename(m)
        # Add a meta.json so the CLI can pull language_pair into inputs.
        (m / "meta.json").write_text(
            json.dumps(
                {
                    "meeting_id": meeting_id,
                    "state": "complete",
                    "language_pair": ["en", "ja"],
                    "audio_sample_rate": 16000,
                }
            )
        )

        monkeypatch.setenv("SCRIBE_MEETINGS_DIR", str(tmp_path / "meetings"))

        result = CliRunner().invoke(
            cli,
            [
                "versions",
                "snapshot",
                "-m",
                meeting_id,
                "--label",
                "baseline-production",
                "--note",
                "phase-0.1 frozen reference",
            ],
        )
        assert result.exit_code == 0, result.output

        snaps = list((m / "versions").iterdir())
        assert len(snaps) == 1
        snap = snaps[0]
        assert snap.name.endswith("__baseline-production")
        manifest = json.loads((snap / "manifest.json").read_text())
        assert manifest["source"] == "manual:cli"
        assert manifest["label"] == "baseline-production"
        assert manifest["inputs"]["trigger"] == "manual:cli"
        assert manifest["inputs"]["language_pair"] == ["en", "ja"]
        assert manifest["inputs"]["note"] == "phase-0.1 frozen reference"

    def test_snapshot_unknown_meeting_errors(self, tmp_path, monkeypatch):
        from click.testing import CliRunner

        from meeting_scribe.cli import cli

        (tmp_path / "meetings").mkdir()
        monkeypatch.setenv("SCRIBE_MEETINGS_DIR", str(tmp_path / "meetings"))

        result = CliRunner().invoke(
            cli,
            ["versions", "snapshot", "-m", "does-not-exist", "--label", "x"],
        )
        assert result.exit_code != 0
        assert "Meeting not found" in result.output

    def test_snapshot_empty_meeting_errors(self, tmp_path, monkeypatch):
        from click.testing import CliRunner

        from meeting_scribe.cli import cli

        m = tmp_path / "meetings" / "empty-meeting"
        m.mkdir(parents=True)
        monkeypatch.setenv("SCRIBE_MEETINGS_DIR", str(tmp_path / "meetings"))

        result = CliRunner().invoke(
            cli,
            ["versions", "snapshot", "-m", "empty-meeting", "--label", "x"],
        )
        assert result.exit_code != 0
        assert "nothing to snapshot" in result.output
