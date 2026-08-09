"""Tests for meeting storage - journal replay, metadata persistence."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from meeting_scribe.models import MeetingMeta, MeetingState
from meeting_scribe.storage import MeetingStorage


@pytest.fixture
def storage(tmp_path):
    """Create a MeetingStorage with a temp directory."""
    from meeting_scribe.config import ServerConfig

    meetings_dir = tmp_path / "meetings"
    meetings_dir.mkdir()
    cfg = ServerConfig()
    # MeetingStorage expects meetings_dir as a Path-compatible value
    s = MeetingStorage(cfg)
    s._meetings_dir = meetings_dir
    return s


class TestJournalReplay:
    """read_journal_raw for multi-browser sync."""

    def test_read_empty_journal(self, storage):
        meta = storage.create_meeting(MeetingMeta())
        lines = storage.read_journal_raw(meta.meeting_id)
        assert lines == []

    def test_read_journal_with_events(self, storage):
        meta = storage.create_meeting(MeetingMeta())
        mid = meta.meeting_id
        journal_path = Path(storage._meetings_dir) / mid / "journal.jsonl"
        events = [
            json.dumps({"segment_id": f"s{i}", "text": f"Event {i}", "is_final": True})
            for i in range(5)
        ]
        journal_path.write_text("\n".join(events) + "\n")

        lines = storage.read_journal_raw(mid)
        assert len(lines) == 5
        assert json.loads(lines[0])["segment_id"] == "s0"

    def test_read_journal_max_lines(self, storage):
        meta = storage.create_meeting(MeetingMeta())
        mid = meta.meeting_id
        journal_path = Path(storage._meetings_dir) / mid / "journal.jsonl"
        events = [json.dumps({"segment_id": f"s{i}", "text": f"Event {i}"}) for i in range(100)]
        journal_path.write_text("\n".join(events) + "\n")

        lines = storage.read_journal_raw(mid, max_lines=10)
        assert len(lines) == 10
        # Should be the LAST 10 events
        assert json.loads(lines[0])["segment_id"] == "s90"

    def test_read_journal_nonexistent_meeting(self, storage):
        lines = storage.read_journal_raw("nonexistent-id")
        assert lines == []


def _bring_meeting_to_state(storage: MeetingStorage, target: MeetingState) -> str:
    """Drive a fresh meeting through the legal transition chain to ``target``.

    Keeps state-machine discipline in the fixture itself so tests
    never bypass transition_state().
    """
    meta = storage.create_meeting(MeetingMeta())
    mid = meta.meeting_id
    chain = {
        MeetingState.CREATED: [],
        MeetingState.RECORDING: [MeetingState.RECORDING],
        MeetingState.FINALIZING: [MeetingState.RECORDING, MeetingState.FINALIZING],
        MeetingState.COMPLETE: [
            MeetingState.RECORDING,
            MeetingState.FINALIZING,
            MeetingState.COMPLETE,
        ],
        # Reach INTERRUPTED via the most operationally common path -
        # a finalize that crashed mid-flight. The "Finalize was
        # interrupted - try Reprocess" recovery flow operates on this
        # exact state.
        MeetingState.INTERRUPTED: [
            MeetingState.RECORDING,
            MeetingState.FINALIZING,
            MeetingState.INTERRUPTED,
        ],
    }[target]
    for step in chain:
        storage.transition_state(mid, step)
    return mid


class TestReprocessStateTransitions:
    """Reprocess uses the same transition_state() discipline as the
    live recording path.

    The legal transitions are COMPLETE -> REPROCESSING (reprocess
    step 0) and REPROCESSING -> COMPLETE (reprocess step 7, or the
    recovery branch after a crash). Everything else must be rejected
    so a stray call on a recording meeting cannot corrupt meta.state.
    """

    def test_complete_can_enter_reprocessing(self, storage):
        mid = _bring_meeting_to_state(storage, MeetingState.COMPLETE)
        updated = storage.transition_state(mid, MeetingState.REPROCESSING)
        assert updated.state == MeetingState.REPROCESSING
        # Persisted to meta.json
        reread = storage._read_meta(mid)
        assert reread.state == MeetingState.REPROCESSING

    def test_interrupted_can_enter_reprocessing(self, storage):
        """The "Finalize was interrupted - try Reprocess" recovery flow.

        Pre-2026-05-15: storage._TRANSITIONS only allowed
        INTERRUPTED -> RECORDING (resume), so the SPA's Reprocess
        button on the "finalize interrupted" banner threw
        ``ValueError: Invalid state transition: interrupted ->
        reprocessing (allowed: ['recording'])`` and the meeting was
        unrecoverable through the UI. Operator had to hand-edit
        meta.json or run a CLI workaround. This test pins the fix in
        place.
        """
        mid = _bring_meeting_to_state(storage, MeetingState.INTERRUPTED)
        updated = storage.transition_state(mid, MeetingState.REPROCESSING)
        assert updated.state == MeetingState.REPROCESSING
        # Persisted; not just an in-memory dataclass tweak.
        reread = storage._read_meta(mid)
        assert reread.state == MeetingState.REPROCESSING

    def test_reprocessing_returns_to_complete(self, storage):
        mid = _bring_meeting_to_state(storage, MeetingState.COMPLETE)
        storage.transition_state(mid, MeetingState.REPROCESSING)
        updated = storage.transition_state(mid, MeetingState.COMPLETE)
        assert updated.state == MeetingState.COMPLETE

    def test_recording_cannot_enter_reprocessing(self, storage):
        """A still-recording meeting must never be hijacked into
        reprocessing - that would stomp the open journal and the
        transcript would be irretrievable. transition_state() is
        the only code path that flips state and it must refuse."""
        mid = _bring_meeting_to_state(storage, MeetingState.RECORDING)
        with pytest.raises(ValueError, match="Invalid state transition"):
            storage.transition_state(mid, MeetingState.REPROCESSING)

    def test_reprocessing_cannot_go_interrupted(self, storage):
        mid = _bring_meeting_to_state(storage, MeetingState.COMPLETE)
        storage.transition_state(mid, MeetingState.REPROCESSING)
        with pytest.raises(ValueError, match="Invalid state transition"):
            storage.transition_state(mid, MeetingState.INTERRUPTED)


class TestRecoverReprocessFailedMarker:
    """Boot recovery of a lockless REPROCESSING meeting carrying a
    reprocess_failed.json marker (a reprocess that failed after overwriting the
    derived artifacts with no snapshot to restore them). Recovery must
    regenerate the derived artifacts from the restored journal before calling it
    COMPLETE, and leave REPROCESSING if that regen fails, so a reboot never
    re-creates the inconsistent COMPLETE the reprocess-time guard refused."""

    @staticmethod
    def _seed_reprocessing_with_marker(storage: MeetingStorage, mid: str) -> Path:
        meeting_dir = Path(storage._meetings_dir) / mid
        (meeting_dir / "journal.jsonl").write_text(
            json.dumps({"segment_id": "s0", "text": "hi", "is_final": True}) + "\n"
        )
        storage.transition_state(mid, MeetingState.REPROCESSING)
        (meeting_dir / "reprocess_failed.json").write_text(json.dumps({"restored": False}))
        # No .reprocess.lock: lockless REPROCESSING is the recoverable (killed) case.
        return meeting_dir

    def test_marker_regenerates_derived_then_completes(self, storage, monkeypatch) -> None:
        mid = _bring_meeting_to_state(storage, MeetingState.COMPLETE)
        meeting_dir = self._seed_reprocessing_with_marker(storage, mid)

        called = {"speaker": 0, "timeline": 0}

        def _gen_speaker(_md, _jp, _json, **_k):
            called["speaker"] += 1

        def _gen_timeline(_mid, meeting_dir=None):
            called["timeline"] += 1

        monkeypatch.setattr(
            "meeting_scribe.server_support.meeting_artifacts._generate_speaker_data", _gen_speaker
        )
        monkeypatch.setattr(
            "meeting_scribe.server_support.meeting_artifacts._generate_timeline", _gen_timeline
        )

        storage.recover_interrupted()

        assert storage._read_meta(mid).state == MeetingState.COMPLETE
        assert not (meeting_dir / "reprocess_failed.json").exists()  # marker cleared
        assert called == {"speaker": 1, "timeline": 1}  # derived regenerated from journal

    def test_marker_regen_failure_leaves_reprocessing(self, storage, monkeypatch) -> None:
        mid = _bring_meeting_to_state(storage, MeetingState.COMPLETE)
        meeting_dir = self._seed_reprocessing_with_marker(storage, mid)

        def _boom(*_a, **_k):
            raise RuntimeError("regen failed at boot")

        monkeypatch.setattr(
            "meeting_scribe.server_support.meeting_artifacts._generate_speaker_data", _boom
        )

        storage.recover_interrupted()

        # Cannot heal -> never COMPLETE; the marker stays for an operator re-reprocess.
        assert storage._read_meta(mid).state == MeetingState.REPROCESSING
        assert (meeting_dir / "reprocess_failed.json").exists()


class TestRecoverInterruptedFinalize:
    """Recovery branches for the Phase A / Phase B finalize split.

    The authoritative marker is ``finalize_context.json`` with
    ``phase_a_done: true`` - NOT ``meta.state``. These tests pin the
    seven crash-window outcomes documented in
    ``MeetingStorage.recover_interrupted``'s docstring.
    """

    @staticmethod
    def _seed_journal(storage: MeetingStorage, mid: str) -> None:
        journal = Path(storage._meetings_dir) / mid / "journal.jsonl"
        journal.write_text(json.dumps({"segment_id": "s0", "text": "hi", "is_final": True}) + "\n")

    @staticmethod
    def _write_ctx(storage: MeetingStorage, mid: str, *, phase_a_done: bool) -> Path:
        ctx_path = Path(storage._meetings_dir) / mid / "finalize_context.json"
        ctx_path.write_text(
            json.dumps(
                {
                    "version": 2,
                    "phase_a_done": phase_a_done,
                    "mid": mid,
                    "journal_path": "journal.jsonl",
                    "pcm_path": "audio/recording.pcm",
                }
            )
        )
        return ctx_path

    def test_recording_with_phase_a_done_force_transitions_to_finalizing(self, storage):
        """Phase A crashed between its final marker rewrite and
        ``transition_state(FINALIZING)``. Recovery should force the
        transition AND list the meeting in ``finalizing_ids``."""
        mid = _bring_meeting_to_state(storage, MeetingState.RECORDING)
        self._seed_journal(storage, mid)
        self._write_ctx(storage, mid, phase_a_done=True)

        result = storage.recover_interrupted()

        assert mid in result.finalizing_ids
        assert mid not in result.cleanup_ids
        # State is now FINALIZING (not still RECORDING, not INTERRUPTED).
        reread = storage._read_meta(mid)
        assert reread.state == MeetingState.FINALIZING

    def test_recording_with_partial_phase_a_marks_interrupted_and_sweeps(self, storage):
        """Phase A crashed mid-write - `phase_a_done: false` on disk.
        Recovery should mark INTERRUPTED and sweep the partial sidecars."""
        mid = _bring_meeting_to_state(storage, MeetingState.RECORDING)
        self._seed_journal(storage, mid)
        ctx_path = self._write_ctx(storage, mid, phase_a_done=False)
        # Drop a fake stale sidecar that should be swept.
        meeting_dir = Path(storage._meetings_dir) / mid
        (meeting_dir / "asr_tail.bin").write_bytes(b"partial")

        result = storage.recover_interrupted()

        assert mid not in result.finalizing_ids
        assert result.interrupted_count >= 1
        reread = storage._read_meta(mid)
        assert reread.state == MeetingState.INTERRUPTED
        # Sidecars + ctx are gone.
        assert not ctx_path.exists()
        assert not (meeting_dir / "asr_tail.bin").exists()

    def test_finalizing_with_phase_a_done_resumes(self, storage):
        """Plain Phase B resume - meta is FINALIZING, ctx is durable
        with ``phase_a_done: true``."""
        mid = _bring_meeting_to_state(storage, MeetingState.RECORDING)
        self._seed_journal(storage, mid)
        storage.transition_state(mid, MeetingState.FINALIZING)
        self._write_ctx(storage, mid, phase_a_done=True)

        result = storage.recover_interrupted()

        assert mid in result.finalizing_ids
        reread = storage._read_meta(mid)
        assert reread.state == MeetingState.FINALIZING

    def test_finalizing_without_ctx_marks_interrupted(self, storage):
        mid = _bring_meeting_to_state(storage, MeetingState.RECORDING)
        self._seed_journal(storage, mid)
        storage.transition_state(mid, MeetingState.FINALIZING)
        # NO finalize_context.json - Phase A never durably persisted.

        result = storage.recover_interrupted()

        assert mid not in result.finalizing_ids
        assert result.interrupted_count >= 1
        reread = storage._read_meta(mid)
        assert reread.state == MeetingState.INTERRUPTED

    def test_complete_with_leftover_ctx_routed_to_cleanup(self, storage):
        """Phase B reached COMPLETE but crashed before its
        end-of-step-7 cleanup. Recovery routes to ``cleanup_ids``,
        does NOT spawn Phase B again, leaves meta at COMPLETE."""
        mid = _bring_meeting_to_state(storage, MeetingState.COMPLETE)
        self._seed_journal(storage, mid)
        # Mimic Phase B mid-cleanup crash: ctx + a few leftover artifacts.
        self._write_ctx(storage, mid, phase_a_done=True)
        meeting_dir = Path(storage._meetings_dir) / mid
        (meeting_dir / "tail_events.jsonl").write_text("{}\n")
        (meeting_dir / ".diarize_attached").touch()

        result = storage.recover_interrupted()

        assert mid in result.cleanup_ids
        assert mid not in result.finalizing_ids
        reread = storage._read_meta(mid)
        assert reread.state == MeetingState.COMPLETE

    def test_stale_finalizing_past_ttl_marks_interrupted(self, storage, monkeypatch):
        """Meta mtime older than SCRIBE_FINALIZE_MAX_AGE_S triggers the
        defensive INTERRUPTED path so a permanently-failing meeting
        can't loop on every restart."""
        mid = _bring_meeting_to_state(storage, MeetingState.RECORDING)
        self._seed_journal(storage, mid)
        storage.transition_state(mid, MeetingState.FINALIZING)
        self._write_ctx(storage, mid, phase_a_done=True)

        meta_path = Path(storage._meetings_dir) / mid / "meta.json"
        old = meta_path.stat().st_mtime - 7200
        import os as _os

        _os.utime(meta_path, (old, old))
        # Lower TTL to 1h to force the trip.
        monkeypatch.setenv("SCRIBE_FINALIZE_MAX_AGE_S", "3600")

        result = storage.recover_interrupted()

        assert mid not in result.finalizing_ids
        reread = storage._read_meta(mid)
        assert reread.state == MeetingState.INTERRUPTED


class TestRecoverInterruptedReprocessing:
    """recover_interrupted flips REPROCESSING -> COMPLETE on startup.

    This is the crash-recovery path: if scribe dies while reprocess
    is running (step 0 -> step 7), meta.state persists as
    REPROCESSING on disk forever unless recover_interrupted un-
    sticks it. The branch must route through transition_state() so
    the recovery uses the same state-machine discipline as every
    other transition in the system.
    """

    @staticmethod
    def _seed_journal(storage: MeetingStorage, mid: str) -> None:
        """recover_interrupted deletes zero-event meetings as a
        cleanup step, so seed a single journal event to keep the
        meeting around for the recovery assertion."""
        journal = Path(storage._meetings_dir) / mid / "journal.jsonl"
        journal.write_text(json.dumps({"segment_id": "s0", "text": "hi", "is_final": True}) + "\n")

    def test_stuck_reprocessing_recovers_to_complete(self, storage):
        mid = _bring_meeting_to_state(storage, MeetingState.COMPLETE)
        self._seed_journal(storage, mid)
        # Simulate the "killed mid-reprocess" snapshot.
        storage.transition_state(mid, MeetingState.REPROCESSING)
        result = storage.recover_interrupted()
        assert result.interrupted_count >= 1
        reread = storage._read_meta(mid)
        assert reread.state == MeetingState.COMPLETE

    def test_recover_is_idempotent(self, storage):
        mid = _bring_meeting_to_state(storage, MeetingState.COMPLETE)
        self._seed_journal(storage, mid)
        storage.transition_state(mid, MeetingState.REPROCESSING)
        storage.recover_interrupted()
        # Second call sees state=COMPLETE and does not re-trigger.
        second = storage.recover_interrupted()
        assert second.interrupted_count == 0
        assert second.finalizing_ids == []
        assert second.cleanup_ids == []
        reread = storage._read_meta(mid)
        assert reread.state == MeetingState.COMPLETE


class TestReprocessLock:
    """``recover_interrupted`` must not touch a REPROCESSING meeting
    whose ``.reprocess.lock`` names a live process.

    The lock is what tells the recovery branch "this REPROCESSING
    state is NOT a crash artefact - a live process is driving it
    right now." Without this check, a server restart mid-way through
    a CLI ``full-reprocess`` flips the state back to COMPLETE, and
    the CLI's step-7 COMPLETE -> COMPLETE transition then crashes
    the whole run. 2026-04-21 mass-reprocess incident.
    """

    @staticmethod
    def _seed(storage: MeetingStorage, mid: str) -> None:
        journal = Path(storage._meetings_dir) / mid / "journal.jsonl"
        journal.write_text(json.dumps({"segment_id": "s0", "text": "hi", "is_final": True}) + "\n")

    def test_recover_skips_live_lock(self, storage):
        import os as _os

        mid = _bring_meeting_to_state(storage, MeetingState.COMPLETE)
        self._seed(storage, mid)
        storage.transition_state(mid, MeetingState.REPROCESSING)
        # Simulate "reprocess actively running in this process".
        lock_path = Path(storage._meetings_dir) / mid / ".reprocess.lock"
        lock_path.write_text(json.dumps({"pid": _os.getpid(), "started_epoch": 1}))

        result = storage.recover_interrupted()
        assert result.interrupted_count == 0, (
            "recover must skip REPROCESSING meetings with a live-PID lock"
        )
        reread = storage._read_meta(mid)
        assert reread.state == MeetingState.REPROCESSING
        assert lock_path.exists(), "live lock must survive the recovery pass"

    def test_recover_unsticks_on_dead_pid(self, storage):
        mid = _bring_meeting_to_state(storage, MeetingState.COMPLETE)
        self._seed(storage, mid)
        storage.transition_state(mid, MeetingState.REPROCESSING)
        # Stale lock: PID that cannot exist on a POSIX system (1 is
        # init; use something guaranteed absent instead).
        lock_path = Path(storage._meetings_dir) / mid / ".reprocess.lock"
        lock_path.write_text(json.dumps({"pid": 2_000_000_000, "started_epoch": 1}))

        result = storage.recover_interrupted()
        assert result.interrupted_count >= 1
        reread = storage._read_meta(mid)
        assert reread.state == MeetingState.COMPLETE
        assert not lock_path.exists(), (
            "recovery must remove the stale lock so the next recovery "
            "pass doesn't re-probe the dead PID"
        )

    def test_recover_handles_corrupt_lock(self, storage):
        """A lock with unparseable JSON is treated as stale (not
        active) so a single bad write can't permanently strand a
        meeting."""
        mid = _bring_meeting_to_state(storage, MeetingState.COMPLETE)
        self._seed(storage, mid)
        storage.transition_state(mid, MeetingState.REPROCESSING)
        lock_path = Path(storage._meetings_dir) / mid / ".reprocess.lock"
        lock_path.write_text("not json")

        result = storage.recover_interrupted()
        assert result.interrupted_count >= 1
        reread = storage._read_meta(mid)
        assert reread.state == MeetingState.COMPLETE


# ─── Per-meeting glossary + attendees sidecars (Phase 1) ─────────────


class TestGlossarySidecar:
    """Phase 1 of the JA↔EN translation-quality plan: glossary lives
    in an independent sidecar so ordinary meta.json rewrites cannot
    strip it. These tests pin the storage round-trip + the canonical
    JSON shape."""

    def _ensure_meeting_dir(self, storage, meeting_id: str) -> None:
        (storage._meetings_dir / meeting_id).mkdir(parents=True, exist_ok=True)

    def test_read_empty_when_no_sidecar(self, storage):
        self._ensure_meeting_dir(storage, "m1")
        assert storage.read_meeting_glossary("m1") == {}

    def test_write_then_read_round_trips(self, storage):
        self._ensure_meeting_dir(storage, "m1")
        storage.write_meeting_glossary("m1", {"RFI": "RFI", "Dell": "Dell"})
        assert storage.read_meeting_glossary("m1") == {"RFI": "RFI", "Dell": "Dell"}
        on_disk = json.loads((storage._meetings_dir / "m1" / "glossary.json").read_text())
        assert on_disk == {"terms": {"RFI": "RFI", "Dell": "Dell"}}

    def test_write_is_atomic_via_temp_file(self, storage):
        """Atomic write-rename: no .tmp left after success."""
        self._ensure_meeting_dir(storage, "m1")
        storage.write_meeting_glossary("m1", {"x": "y"})
        assert not (storage._meetings_dir / "m1" / "glossary.json.tmp").exists()

    def test_overwrite_replaces_whole_sidecar(self, storage):
        self._ensure_meeting_dir(storage, "m1")
        storage.write_meeting_glossary("m1", {"old": "term"})
        storage.write_meeting_glossary("m1", {"new": "only"})
        assert storage.read_meeting_glossary("m1") == {"new": "only"}

    def test_clear_removes_the_file(self, storage):
        self._ensure_meeting_dir(storage, "m1")
        storage.write_meeting_glossary("m1", {"x": "y"})
        storage.clear_meeting_glossary("m1")
        assert not storage._glossary_path("m1").exists()
        assert storage.read_meeting_glossary("m1") == {}

    def test_invalid_json_returns_empty(self, storage):
        """A corrupt sidecar should NOT crash start-meeting - degrade
        cleanly to no-glossary."""
        self._ensure_meeting_dir(storage, "m1")
        storage._glossary_path("m1").write_text("not json")
        assert storage.read_meeting_glossary("m1") == {}

    def test_survives_meta_rewrite(self, storage):
        """The canonical correctness check: writing meta.json must NOT
        strip the glossary sidecar (the bug-class Phase 0.4 review
        flagged when glossary was being proposed on meta.json itself)."""
        self._ensure_meeting_dir(storage, "m1")
        storage.write_meeting_glossary("m1", {"RFI": "RFI"})
        meta = MeetingMeta(meeting_id="m1", language_pair=["en", "ja"])
        storage._write_meta(meta)
        assert storage.read_meeting_glossary("m1") == {"RFI": "RFI"}


class TestAttendeesSidecar:
    """Phase 1 attendee roster - same pattern as the glossary sidecar."""

    def _ensure_meeting_dir(self, storage, meeting_id: str) -> None:
        (storage._meetings_dir / meeting_id).mkdir(parents=True, exist_ok=True)

    def test_read_empty_when_no_sidecar(self, storage):
        self._ensure_meeting_dir(storage, "m1")
        assert storage.read_meeting_attendees("m1") == []

    def test_round_trip_preserves_order(self, storage):
        self._ensure_meeting_dir(storage, "m1")
        storage.write_meeting_attendees("m1", ["Tanaka", "Nakajima", "Kuchida"])
        assert storage.read_meeting_attendees("m1") == [
            "Tanaka",
            "Nakajima",
            "Kuchida",
        ]

    def test_canonical_shape_is_attendees_array(self, storage):
        self._ensure_meeting_dir(storage, "m1")
        storage.write_meeting_attendees("m1", ["Tanaka"])
        on_disk = json.loads((storage._meetings_dir / "m1" / "attendees.json").read_text())
        assert on_disk == {"attendees": ["Tanaka"]}

    def test_clear_removes_the_file(self, storage):
        self._ensure_meeting_dir(storage, "m1")
        storage.write_meeting_attendees("m1", ["Tanaka"])
        storage.clear_meeting_attendees("m1")
        assert not storage._attendees_path("m1").exists()
        assert storage.read_meeting_attendees("m1") == []

    def test_survives_meta_rewrite(self, storage):
        self._ensure_meeting_dir(storage, "m1")
        storage.write_meeting_attendees("m1", ["Tanaka"])
        meta = MeetingMeta(meeting_id="m1", language_pair=["en", "ja"])
        storage._write_meta(meta)
        assert storage.read_meeting_attendees("m1") == ["Tanaka"]


class TestSeqCounter:
    """next_seq: per-meeting monotonic sequence, restart-safe via journal
    rehydrate. Assigned at the journal + broadcast boundary so a consumer can
    detect a dropped line across a reconnect or a restart."""

    def _ensure_meeting_dir(self, storage, meeting_id: str) -> None:
        (storage._meetings_dir / meeting_id).mkdir(parents=True, exist_ok=True)

    def test_monotonic_within_meeting(self, storage):
        self._ensure_meeting_dir(storage, "m1")
        assert [storage.next_seq("m1") for _ in range(4)] == [1, 2, 3, 4]

    def test_no_journal_starts_at_one(self, storage):
        self._ensure_meeting_dir(storage, "m1")
        assert storage.next_seq("m1") == 1

    def test_independent_per_meeting(self, storage):
        self._ensure_meeting_dir(storage, "m1")
        self._ensure_meeting_dir(storage, "m2")
        assert storage.next_seq("m1") == 1
        assert storage.next_seq("m2") == 1
        assert storage.next_seq("m1") == 2

    def test_rehydrates_from_journal_after_restart(self, storage):
        from meeting_scribe.config import ServerConfig
        from meeting_scribe.models import (
            TranscriptEvent,
            TranslationState,
            TranslationStatus,
        )

        mid = "m1"
        self._ensure_meeting_dir(storage, mid)
        for i in range(1, 4):
            storage.append_event(
                mid,
                TranscriptEvent(
                    segment_id=f"s{i}",
                    is_final=True,
                    seq=i,
                    translation=TranslationState(
                        status=TranslationStatus.DONE, text="t", target_language="ja"
                    ),
                ),
            )
        storage.flush_journal(mid)

        # A fresh storage over the same dir models a restart: empty counter,
        # must resume past the journal's max seq and never reissue 1..3.
        restarted = MeetingStorage(ServerConfig())
        restarted._meetings_dir = storage._meetings_dir
        assert restarted.next_seq(mid) == 4
        assert restarted.next_seq(mid) == 5
