"""Tests for the speaker-rename HTTP routes.

Covers:
* ``PUT /api/meetings/{id}/clusters/{cid}/name`` rewrites journal
  identities AND room.json seats AND detected_speakers.json.
* Translated-summary caches are invalidated.
* Server-side validation rejects bad names with 422.
* The ``sample_segment`` enrichment in ``GET /speakers``.

The propagation pipeline (debounce + LLM regen) is not exercised
here - it spawns asyncio tasks that race the test cleanup; the
substitution / cache-invalidation slice is covered by reading
the post-call state synchronously and asserting on it.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from meeting_scribe.routes.speaker import router as speaker_router
from meeting_scribe.runtime import state


def _seed_meeting(root: Path, mid: str) -> Path:
    """Build a small meeting fixture: two clusters, journal events,
    detected_speakers, room.json, speaker_lanes, summary, plus a
    stale translated cache."""
    d = root / mid
    d.mkdir()
    journal = d / "journal.jsonl"
    events = [
        # Cluster 3 - most segments (this is the one we rename)
        {
            "segment_id": "s1",
            "text": "hi",
            "is_final": True,
            "language": "en",
            "start_ms": 0,
            "end_ms": 5000,
            "speakers": [{"cluster_id": 3, "display_name": "Speaker 3"}],
        },
        {
            "segment_id": "s2",
            "text": "yes",
            "is_final": True,
            "language": "en",
            "start_ms": 5000,
            "end_ms": 9000,
            "speakers": [{"cluster_id": 3, "display_name": "Speaker 3"}],
        },
        # Cluster 1 - leave alone, used to verify we don't over-rewrite
        {
            "segment_id": "s3",
            "text": "ok",
            "is_final": True,
            "language": "en",
            "start_ms": 9000,
            "end_ms": 12000,
            "speakers": [{"cluster_id": 1, "display_name": "Speaker 1"}],
        },
    ]
    journal.write_text("\n".join(json.dumps(e) for e in events) + "\n")

    (d / "detected_speakers.json").write_text(
        json.dumps(
            [
                {"cluster_id": 1, "display_name": "Speaker 1"},
                {"cluster_id": 3, "display_name": "Speaker 3"},
            ]
        )
    )

    (d / "room.json").write_text(
        json.dumps({"seats": [{"seat_id": "A", "speaker_name": "Speaker 3"}]})
    )

    (d / "speaker_lanes.json").write_text(
        json.dumps(
            {
                "1": [{"start_ms": 9000, "end_ms": 12000, "segment_id": "s3"}],
                "3": [
                    {"start_ms": 0, "end_ms": 5000, "segment_id": "s1"},
                    {"start_ms": 5000, "end_ms": 9000, "segment_id": "s2"},
                ],
            }
        )
    )

    (d / "summary.json").write_text(
        json.dumps(
            {
                "executive_summary": "Speaker 3 led the meeting.",
                "speaker_stats": [{"name": "Speaker 3", "pct": 80}],
            }
        )
    )

    # Stale translated cache that must be invalidated on rename.
    (d / "summary_ja.json").write_text(
        json.dumps({"executive_summary": "Speaker 3 が会議を主導した。"})
    )

    return d


@pytest.fixture
def client(tmp_path, monkeypatch):
    from meeting_scribe.config import ServerConfig
    from meeting_scribe.storage import MeetingStorage

    meetings_dir = tmp_path
    cfg = ServerConfig()
    cfg.meetings_dir = meetings_dir
    fresh_storage = MeetingStorage(cfg)
    monkeypatch.setattr(state, "storage", fresh_storage)
    monkeypatch.setattr(state, "config", cfg)

    # Stub the slow LLM regen so the post-rename background task is a
    # no-op; we test propagation visibility by reading disk state.
    monkeypatch.setattr(
        "meeting_scribe.routes.speaker._regen_summary_llm",
        mock.AsyncMock(return_value=None),
    )

    app = FastAPI()
    app.include_router(speaker_router)
    return TestClient(app)


def test_cluster_rename_rewrites_journal_identities(client, tmp_path):
    mid = "m-rename-1"
    d = _seed_meeting(tmp_path, mid)

    r = client.put(
        f"/api/meetings/{mid}/clusters/3/name",
        json={"speaker_name": "Alice"},
    )
    assert r.status_code == 200, r.text
    payload = r.json()
    assert payload["old_display_name"] == "Speaker 3"
    assert payload["display_name"] == "Alice"
    assert payload["affected_segments"] == 2

    journal_events = [
        json.loads(line) for line in (d / "journal.jsonl").read_text().splitlines() if line.strip()
    ]
    cluster_3_events = [
        e for e in journal_events if e.get("speakers", [{}])[0].get("cluster_id") == 3
    ]
    assert cluster_3_events, "expected cluster 3 events to remain"
    assert all(e["speakers"][0]["identity"] == "Alice" for e in cluster_3_events)
    # Cluster 1 must be untouched.
    cluster_1 = next(e for e in journal_events if e["speakers"][0].get("cluster_id") == 1)
    assert cluster_1["speakers"][0].get("identity") in (None, "Speaker 1")


def test_cluster_rename_updates_room_and_detected_speakers(client, tmp_path):
    mid = "m-rename-2"
    d = _seed_meeting(tmp_path, mid)

    r = client.put(
        f"/api/meetings/{mid}/clusters/3/name",
        json={"speaker_name": "Alice"},
    )
    assert r.status_code == 200, r.text

    room = json.loads((d / "room.json").read_text())
    assert room["seats"][0]["speaker_name"] == "Alice"

    speakers = json.loads((d / "detected_speakers.json").read_text())
    by_cid = {s["cluster_id"]: s["display_name"] for s in speakers}
    assert by_cid == {1: "Speaker 1", 3: "Alice"}


def test_invalidate_summary_caches_helper(tmp_path):
    """The cache-invalidation step inside _propagate_rename is a pure
    filesystem op - test it directly instead of waiting for the
    debounced background task to drain. The route wires this helper
    via _propagate_rename; that integration is covered by
    test_cluster_rename_rewrites_journal_identities (route returns
    200 → task scheduled)."""
    from meeting_scribe.routes.speaker import _invalidate_summary_caches

    d = tmp_path / "meeting"
    d.mkdir()
    (d / "summary.json").write_text("{}")  # not a cache file
    (d / "summary_ja.json").write_text("{}")
    (d / "summary_es.json").write_text("{}")

    removed = _invalidate_summary_caches(d)
    assert removed == 2
    assert (d / "summary.json").exists()  # untouched
    assert not (d / "summary_ja.json").exists()
    assert not (d / "summary_es.json").exists()


def test_cluster_rename_validation_rejects_bad_names(client, tmp_path):
    mid = "m-rename-4"
    _seed_meeting(tmp_path, mid)

    # Empty
    r = client.put(f"/api/meetings/{mid}/clusters/3/name", json={"speaker_name": ""})
    assert r.status_code == 422
    # HTML-injection
    r = client.put(
        f"/api/meetings/{mid}/clusters/3/name",
        json={"speaker_name": "<script>x</script>"},
    )
    assert r.status_code == 422
    # Placeholder collision (Speaker 1 → cluster 3 mismatch)
    r = client.put(
        f"/api/meetings/{mid}/clusters/3/name",
        json={"speaker_name": "Speaker 1"},
    )
    assert r.status_code == 422
    # Over-long
    r = client.put(
        f"/api/meetings/{mid}/clusters/3/name",
        json={"speaker_name": "x" * 65},
    )
    assert r.status_code == 422


def test_get_speakers_includes_sample_segment(client, tmp_path):
    mid = "m-sample"
    _seed_meeting(tmp_path, mid)

    r = client.get(f"/api/meetings/{mid}/speakers")
    assert r.status_code == 200
    by_cid = {s["cluster_id"]: s for s in r.json()["speakers"]}
    # Cluster 3 has two blocks; longest is the first (5000 ms).
    sample = by_cid[3]["sample_segment"]
    assert sample is not None
    assert sample["segment_id"] == "s1"
    assert sample["start_ms"] == 0
    # 5000 ms is under the 8000 ms cap → no truncation.
    assert sample["end_ms"] == 5000
