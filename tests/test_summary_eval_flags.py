"""Tests for the default-off summary eval flags (v4b/v5/v6). Synthetic data only."""

from __future__ import annotations

import json
from pathlib import Path

from meeting_scribe import summary as S


def _write_journal(meeting_dir: Path, events: list[dict]) -> None:
    (meeting_dir).mkdir(parents=True, exist_ok=True)
    (meeting_dir / "journal.jsonl").write_text("\n".join(json.dumps(e) for e in events))


def _ev(sid, start, end, text, cluster=1, lang="en"):
    return {
        "segment_id": sid,
        "revision": 1,
        "is_final": True,
        "start_ms": start,
        "end_ms": end,
        "language": lang,
        "text": text,
        "speakers": [{"cluster_id": cluster, "_raw_cluster_id": cluster}],
    }


def test_start_boundary_drops_pre_meeting(tmp_path):
    md = tmp_path / "m"
    _write_journal(
        md,
        [
            _ev("a", 0, 3000, "setup chatter before meeting"),
            _ev("b", 5000, 8000, "real meeting content here now"),
        ],
    )
    evs_all, _ = S.build_transcript_text(md)
    evs_cut, _ = S.build_transcript_text(md, start_ms=4000)
    assert len(evs_all) == 2
    assert [e["segment_id"] for e in evs_cut] == ["b"]


def test_drop_clusters_removes_interpreter(tmp_path):
    md = tmp_path / "m"
    _write_journal(
        md,
        [
            _ev("a", 0, 3000, "presenter original english content", cluster=13),
            _ev("b", 3000, 6000, "通訳による日本語の再述です", cluster=14, lang="ja"),
        ],
    )
    evs, _ = S.build_transcript_text(md, drop_clusters={14})
    assert [e["segment_id"] for e in evs] == ["a"]


def test_strip_generic_speakers():
    summary = {
        "named_entities": {
            "people": ["Speaker 1", "Otsu-san", "speaker 12", "Chairman"],
            "companies": ["Dell"],
        }
    }
    S._strip_generic_speakers(summary)
    assert summary["named_entities"]["people"] == ["Otsu-san", "Chairman"]


def test_eval_hints_default_off(tmp_path, monkeypatch):
    md = tmp_path / "m"
    md.mkdir()
    (md / "meta.json").write_text(
        json.dumps({"meeting_start_ms": 5000, "interpreter_cluster_id": 14})
    )
    monkeypatch.delenv("SCRIBE_SUMMARY_USE_START_BOUNDARY", raising=False)
    monkeypatch.delenv("SCRIBE_SUMMARY_INTERPRETER_MODE", raising=False)
    start_ms, drop = S._summary_eval_hints(md)
    assert start_ms is None and drop is None
    monkeypatch.setenv("SCRIBE_SUMMARY_USE_START_BOUNDARY", "1")
    monkeypatch.setenv("SCRIBE_SUMMARY_INTERPRETER_MODE", "1")
    start_ms, drop = S._summary_eval_hints(md)
    assert start_ms == 5000 and drop == {14}
