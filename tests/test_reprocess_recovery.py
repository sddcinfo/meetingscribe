"""Recovery guard around ``reprocess_meeting``'s pipeline.

A reprocess flips the meeting COMPLETE -> REPROCESSING, writes a live-PID
``.reprocess.lock``, then runs a long pipeline. Before this guard, any
exception in that pipeline stranded the meeting in REPROCESSING with a
lock whose PID is the still-running server, so ``_is_reprocess_active``
refused to recover it until a full restart. These tests pin the three
outcomes the guard must produce:

(a) failure BEFORE any artifact is touched -> prior artifacts are pristine,
    walk the state back to COMPLETE, lock removed, original error re-raised.
(b) failure AFTER an artifact is rewritten -> restore journal.jsonl (and the
    snapshot files), walk back to COMPLETE, lock removed.
(c) failure AFTER a rewrite AND the restore itself fails -> never label the
    half-written artifacts COMPLETE: leave REPROCESSING, drop a
    reprocess_failed.json marker, lock removed.

The pipeline stages (diarize / ASR / speaker-data generation) are stubbed
so each test reaches its target failure point without a live backend.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import ClassVar

import pytest

from meeting_scribe.models import MeetingState
from meeting_scribe.reprocess import reprocess_meeting
from meeting_scribe.storage import MeetingStorage

ORIGINAL_JOURNAL = (
    json.dumps(
        {
            "segment_id": "OLD-1",
            "is_final": True,
            "text": "original transcript",
            "start_ms": 0,
            "end_ms": 1000,
            "language": "en",
            "speakers": [],
        }
    )
    + "\n"
)


def _make_meeting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    meeting_id: str,
    pcm: bytes | None = b"\x00\x00" * 16000 * 2,
) -> tuple[Path, MeetingStorage]:
    """Build a minimal COMPLETE meeting on disk and a storage rooted at it.

    ``pcm=None`` makes ``audio/recording.pcm`` a directory instead of a
    file, so the load-audio phase raises before mutating anything (case a).
    """
    meetings_dir = tmp_path / "meetings"
    mdir = meetings_dir / meeting_id
    (mdir / "audio").mkdir(parents=True)
    if pcm is None:
        (mdir / "audio" / "recording.pcm").mkdir()
    else:
        (mdir / "audio" / "recording.pcm").write_bytes(pcm)
    (mdir / "journal.jsonl").write_text(ORIGINAL_JOURNAL)
    (mdir / "meta.json").write_text(
        json.dumps(
            {
                "meeting_id": meeting_id,
                "state": "complete",
                "language_pair": ["en"],
            }
        )
    )
    monkeypatch.setenv("SCRIBE_MEETINGS_DIR", str(meetings_dir))
    return mdir, MeetingStorage()


class _FakeDiarResult:
    """Stand-in for the diarize result: no segments, so the pipeline falls
    back to fixed-window chunking and never calls a real pyannote pod."""

    segments: ClassVar[list] = []
    exclusive_segments: ClassVar[list] = []


async def _fake_diarize(*_args, **_kwargs) -> _FakeDiarResult:
    return _FakeDiarResult()


async def _fake_transcribe(*args, **_kwargs) -> dict:
    # Return one real transcript event so the pipeline proceeds through the
    # journal rewrite to the speaker-data step (the mutation the recovery cases
    # exercise). start_ms / end_ms are positional args 4 / 5 of _transcribe_chunk.
    start_ms = args[4] if len(args) > 4 else 0
    end_ms = args[5] if len(args) > 5 else 1000
    return {
        "segment_id": f"NEW-{start_ms}",
        "revision": 0,
        "is_final": True,
        "start_ms": start_ms,
        "end_ms": end_ms,
        "language": "en",
        "text": "reprocessed transcript",
        "speakers": [],
        "translation": None,
    }


async def _fake_transcribe_silent(*_args, **_kwargs) -> None:
    # Every chunk reads as silence / a failed ASR call, so the run produces zero
    # events (the ASR-outage shape the data-loss guard must catch).
    return None


def _stub_pipeline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("meeting_scribe.reprocess._diarize_full_audio", _fake_diarize)
    monkeypatch.setattr("meeting_scribe.reprocess._transcribe_chunk", _fake_transcribe)


async def test_pre_mutation_failure_rewinds_to_complete_untouched(tmp_path, monkeypatch) -> None:
    """Case (a): the load-audio phase raises before any artifact is written.
    The lock is dropped, the meeting is walked back to COMPLETE, and the
    journal is left exactly as it was."""
    mdir, storage = _make_meeting(tmp_path, monkeypatch, meeting_id="rec-a", pcm=None)

    with pytest.raises(IsADirectoryError):
        await reprocess_meeting(mdir, storage, language_pair=("en",))

    assert not (mdir / ".reprocess.lock").exists()
    assert storage.get_meta("rec-a").state == MeetingState.COMPLETE
    # Never touched: the original journal is byte-for-byte intact.
    assert (mdir / "journal.jsonl").read_text() == ORIGINAL_JOURNAL


async def test_post_mutation_failure_restores_journal_and_completes(tmp_path, monkeypatch) -> None:
    """Case (b): the journal is rewritten, then speaker-data generation
    (now fatal) raises. The guard restores journal.jsonl from its backup,
    walks back to COMPLETE, and drops the lock."""
    mdir, storage = _make_meeting(tmp_path, monkeypatch, meeting_id="rec-b")
    _stub_pipeline(monkeypatch)

    def _boom(*_args, **_kwargs):
        raise RuntimeError("speaker-data generation failed")

    monkeypatch.setattr(
        "meeting_scribe.server_support.meeting_artifacts._generate_speaker_data",
        _boom,
    )

    with pytest.raises(RuntimeError, match="speaker-data generation failed"):
        await reprocess_meeting(mdir, storage, language_pair=("en",))

    assert not (mdir / ".reprocess.lock").exists()
    assert storage.get_meta("rec-b").state == MeetingState.COMPLETE
    # The journal the failed run rewrote is rolled back to the original.
    assert (mdir / "journal.jsonl").read_text() == ORIGINAL_JOURNAL
    assert not (mdir / "reprocess_failed.json").exists()


async def test_restore_failure_leaves_reprocessing_with_marker(tmp_path, monkeypatch) -> None:
    """Case (c): same as (b) but the restore copy itself fails. The guard
    must NOT label the half-written artifacts COMPLETE: it leaves the
    meeting in REPROCESSING, writes reprocess_failed.json, and drops the
    lock so boot-time recovery can finish once the lock is gone."""
    mdir, storage = _make_meeting(tmp_path, monkeypatch, meeting_id="rec-c")
    _stub_pipeline(monkeypatch)

    def _boom(*_args, **_kwargs):
        raise RuntimeError("speaker-data generation failed")

    monkeypatch.setattr(
        "meeting_scribe.server_support.meeting_artifacts._generate_speaker_data",
        _boom,
    )

    # Fail ONLY the restore copy (source is journal.jsonl.bak). The
    # pre-reprocess backup (source journal.jsonl) and the snapshot copies
    # (other sources) still succeed, so the run reaches the mutated state
    # before the restore explodes.
    real_copy2 = shutil.copy2

    def _boom_copy2(src, dst, *args, **kwargs):
        if str(src).endswith("journal.jsonl.bak"):
            raise OSError("disk full during restore")
        return real_copy2(src, dst, *args, **kwargs)

    monkeypatch.setattr(shutil, "copy2", _boom_copy2)

    with pytest.raises(RuntimeError, match="speaker-data generation failed"):
        await reprocess_meeting(mdir, storage, language_pair=("en",))

    assert not (mdir / ".reprocess.lock").exists()
    # Corrupt artifacts must never read as COMPLETE.
    assert storage.get_meta("rec-c").state == MeetingState.REPROCESSING
    marker = mdir / "reprocess_failed.json"
    assert marker.exists()
    payload = json.loads(marker.read_text())
    assert payload["restored"] is False
    assert "disk full during restore" in payload["error"]


async def test_zero_asr_events_with_prior_transcript_aborts(tmp_path, monkeypatch) -> None:
    """Data-loss guard: a reprocess that yields zero ASR events while the prior
    journal HELD a transcript (ASR backend unreachable, not a silent recording)
    must abort BEFORE overwriting the journal, so the prior transcript survives
    and the meeting walks back to COMPLETE. Without the guard this rewrote the
    journal empty and silently flipped the meeting to COMPLETE."""
    mdir, storage = _make_meeting(tmp_path, monkeypatch, meeting_id="rec-d")
    monkeypatch.setattr("meeting_scribe.reprocess._diarize_full_audio", _fake_diarize)
    monkeypatch.setattr("meeting_scribe.reprocess._transcribe_chunk", _fake_transcribe_silent)

    with pytest.raises(RuntimeError, match="zero ASR events"):
        await reprocess_meeting(mdir, storage, language_pair=("en",))

    assert not (mdir / ".reprocess.lock").exists()
    assert storage.get_meta("rec-d").state == MeetingState.COMPLETE
    # The prior transcript is preserved byte-for-byte, never overwritten.
    assert (mdir / "journal.jsonl").read_text() == ORIGINAL_JOURNAL
    assert not (mdir / "reprocess_failed.json").exists()


async def test_derived_mutation_without_snapshot_refuses_complete(tmp_path, monkeypatch) -> None:
    """Finding-2 refuse-path: if the derived artifacts were overwritten and the
    pre-reprocess snapshot is missing (snap_dir is None, its only backup), the
    recovery guard must NOT flip COMPLETE (an old journal beside new/partial
    derived files is inconsistent). It leaves REPROCESSING + a marker so an
    operator (or boot recovery) heals it deliberately."""
    mdir, storage = _make_meeting(tmp_path, monkeypatch, meeting_id="rec-e")
    _stub_pipeline(monkeypatch)

    # No pre-reprocess snapshot: the derived artifacts have no backup to restore.
    monkeypatch.setattr("meeting_scribe.versions.snapshot_meeting", lambda *a, **k: None)

    def _boom(*_args, **_kwargs):
        raise RuntimeError("speaker-data generation failed")

    monkeypatch.setattr(
        "meeting_scribe.server_support.meeting_artifacts._generate_speaker_data",
        _boom,
    )

    with pytest.raises(RuntimeError, match="speaker-data generation failed"):
        await reprocess_meeting(mdir, storage, language_pair=("en",))

    assert not (mdir / ".reprocess.lock").exists()
    # Cannot guarantee derived consistency without a snapshot -> never COMPLETE.
    assert storage.get_meta("rec-e").state == MeetingState.REPROCESSING
    marker = mdir / "reprocess_failed.json"
    assert marker.exists()
    assert json.loads(marker.read_text())["restored"] is False


def test_journal_has_transcript_detects_transcript_vs_empty(tmp_path) -> None:
    """The guard's silent-recording discriminator: only a real transcript row
    (non-empty ``text``, not a ``speaker_correction``) counts, so a genuinely
    silent meeting (empty prior journal) is never mistaken for an ASR outage."""
    from meeting_scribe.reprocess import _journal_has_transcript

    journal = tmp_path / "journal.jsonl"
    assert _journal_has_transcript(journal) is False  # missing file
    journal.write_text("")
    assert _journal_has_transcript(journal) is False  # empty
    journal.write_text(json.dumps({"type": "speaker_correction", "segment_id": "x"}) + "\n")
    assert _journal_has_transcript(journal) is False  # corrections only
    journal.write_text(ORIGINAL_JOURNAL)
    assert _journal_has_transcript(journal) is True  # real transcript row
