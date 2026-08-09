"""Part B: per-meeting monotonic seq at the journal + broadcast boundary.

The sequence is assigned in ``_broadcast_translation`` for a final translated
segment. It must land in BOTH the live broadcast event and the durable journal
line, be monotonic within a meeting, and resume without collision after a restart
(rehydrated from the journal's highest persisted seq).
"""

from __future__ import annotations

import json

import pytest

from meeting_scribe.config import ServerConfig
from meeting_scribe.models import (
    MeetingMeta,
    TranscriptEvent,
    TranslationState,
    TranslationStatus,
)
from meeting_scribe.pipeline import transcript_event
from meeting_scribe.runtime import state
from meeting_scribe.storage import MeetingStorage


def _done_event(segment_id: str) -> TranscriptEvent:
    return TranscriptEvent(
        segment_id=segment_id,
        is_final=True,
        language="en",
        text="source",
        translation=TranslationState(
            status=TranslationStatus.DONE, text="translated", target_language="ja"
        ),
    )


def _journal_seqs(storage: MeetingStorage, meeting_id: str) -> list:
    path = storage._meetings_dir / meeting_id / "journal.jsonl"
    return [json.loads(line).get("seq") for line in path.read_text().splitlines() if line.strip()]


@pytest.fixture
def wired(tmp_path, monkeypatch):
    """A real storage + a captured broadcast, with furigana/TTS fan-out off."""
    captured: list[TranscriptEvent] = []

    async def _capture(event):
        captured.append(event)

    storage = MeetingStorage(ServerConfig())
    storage._meetings_dir = tmp_path / "meetings"
    storage._meetings_dir.mkdir(parents=True)
    meta = storage.create_meeting(MeetingMeta(language_pair=["en", "ja"]))

    monkeypatch.setattr(transcript_event, "_broadcast", _capture)
    monkeypatch.setattr(state, "storage", storage, raising=False)
    monkeypatch.setattr(state, "current_meeting", meta, raising=False)
    monkeypatch.setattr(state, "furigana_backend", None, raising=False)
    monkeypatch.setattr(state, "tts_backend", None, raising=False)
    return storage, meta, captured


async def test_seq_in_both_broadcast_and_journal(wired):
    storage, meta, captured = wired
    await transcript_event._broadcast_translation(_done_event("s1"))
    await transcript_event._broadcast_translation(_done_event("s2"))

    assert [e.seq for e in captured] == [1, 2]  # live broadcast carries seq
    storage.flush_journal(meta.meeting_id)
    assert _journal_seqs(storage, meta.meeting_id) == [1, 2]  # journal carries seq


async def test_seq_survives_restart_without_collision(wired, monkeypatch):
    storage, meta, captured = wired
    await transcript_event._broadcast_translation(_done_event("s1"))
    await transcript_event._broadcast_translation(_done_event("s2"))
    storage.flush_journal(meta.meeting_id)

    # Restart: a fresh storage over the same dir has empty counters and must
    # resume past the journal's max seq, so the next broadcast is seq 3, not 1.
    restarted = MeetingStorage(ServerConfig())
    restarted._meetings_dir = storage._meetings_dir
    monkeypatch.setattr(state, "storage", restarted, raising=False)

    await transcript_event._broadcast_translation(_done_event("s3"))
    assert captured[-1].seq == 3
    restarted.flush_journal(meta.meeting_id)
    assert _journal_seqs(restarted, meta.meeting_id) == [1, 2, 3]


async def test_non_final_translation_gets_no_seq(wired):
    """Only final translated segments are numbered; an in_progress line is not."""
    _storage, _meta, captured = wired
    event = TranscriptEvent(
        segment_id="p1",
        is_final=True,
        text="source",
        translation=TranslationState(status=TranslationStatus.IN_PROGRESS, target_language="ja"),
    )
    await transcript_event._broadcast_translation(event)
    assert captured[-1].seq is None
