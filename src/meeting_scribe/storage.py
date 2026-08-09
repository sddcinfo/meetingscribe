"""Meeting storage with crash durability.

Manages the on-disk layout for meetings including metadata, audio
chunks, and the append-only transcript journal. Uses atomic
write-rename for state transitions and fdatasync for journal
durability.

Directory structure per meeting::

    meetings/{id}/
        meta.json          # Atomic write-rename on each state transition
        audio/             # Float32 PCM chunks (AudioChunkWriter)
        journal.jsonl      # Append-only TranscriptEvents, fsync every 5s
        live.json          # Current live transcript state (for reconnects)

State machine:
    created -> recording -> finalizing -> complete | interrupted
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

from meeting_scribe.config import ServerConfig
from meeting_scribe.models import MeetingMeta, MeetingState, RoomLayout, TranscriptEvent

logger = logging.getLogger(__name__)

from meeting_scribe.storage_audio import (
    AudioWriter,
    AudioWriterProcess,
    NoOpAudioWriter,
)
from meeting_scribe.storage_recovery import (  # noqa: F401
    _PHASE_A_PARTIAL_ARTIFACTS,
    _PHASE_B_ARTIFACTS,
    RecoverInterruptedResult,
    _is_reprocess_active,
    _RecoveryMixin,
    _sweep_phase_a_artifacts,
    best_effort_cleanup_finalize_artifacts,
)

_TRANSITIONS: dict[MeetingState, set[MeetingState]] = {
    MeetingState.CREATED: {MeetingState.RECORDING, MeetingState.INTERRUPTED},
    MeetingState.RECORDING: {MeetingState.FINALIZING, MeetingState.INTERRUPTED},
    MeetingState.FINALIZING: {MeetingState.COMPLETE, MeetingState.INTERRUPTED},
    MeetingState.COMPLETE: {MeetingState.REPROCESSING},
    # INTERRUPTED has two operator-facing recovery paths:
    # * RECORDING - "resume" (only valid for a meeting interrupted
    # mid-record before any finalize artifacts existed).
    # * REPROCESSING - what the SPA's "Finalize was interrupted -
    # try Reprocess" banner triggers. The journal + raw audio are
    # present (the FINALIZING phase that crashed had already
    # captured them); reprocess re-runs ASR/translate/diarize
    # against the saved inputs. Reprocess transitions to COMPLETE
    # when it finishes (see REPROCESSING → COMPLETE below).
    MeetingState.INTERRUPTED: {MeetingState.RECORDING, MeetingState.REPROCESSING},
    MeetingState.REPROCESSING: {MeetingState.COMPLETE},  # reprocess done / crash recovery
}


class MeetingStorage(_RecoveryMixin):
    """Manages durable on-disk storage for meetings.

    Provides crash recovery on startup (recording -> interrupted),
    append-only journaling with periodic fsync, and automatic
    retention cleanup.

    Args:
        config: Server configuration (uses ``meetings_dir``,
            ``journal_fsync_seconds``, and ``retention_days``).
    """

    def __init__(self, config: ServerConfig | None = None) -> None:
        self._config = config or ServerConfig()
        self._meetings_dir = self._config.meetings_dir
        self._journal_fsync_seconds = self._config.journal_fsync_seconds
        self._retention_days = self._config.retention_days

        # Per-meeting journal state: meeting_id -> (fd, last_fsync_time)
        self._journals: dict[str, tuple[int, float]] = {}
        self._lock = threading.Lock()

        # Per-meeting monotonic sequence counters (meeting_id -> last issued
        # seq). Populated lazily by ``next_seq``; a restart drops them and the
        # first allocation rehydrates from the journal's highest persisted seq.
        self._seq_counters: dict[str, int] = {}

        # Retention cleanup timer
        self._cleanup_timer: threading.Timer | None = None
        self._cleanup_interval_hours = 6

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def startup(self) -> RecoverInterruptedResult:
        """Initialize storage: recover interrupted meetings and run cleanup.

        Call once at server start before accepting any connections. Returns
        the recovery triage so the lifespan-level driver can spawn Phase B
        for ``finalizing_ids`` and run cleanup-only sweeps for ``cleanup_ids``.
        """
        self._meetings_dir.mkdir(parents=True, exist_ok=True)
        result = self.recover_interrupted()
        if result.interrupted_count:
            logger.info("Recovered %d interrupted meeting(s)", result.interrupted_count)
        if result.finalizing_ids:
            logger.info(
                "%d meeting(s) require Phase B resume: %s",
                len(result.finalizing_ids),
                ", ".join(result.finalizing_ids),
            )
        if result.cleanup_ids:
            logger.info(
                "%d meeting(s) require finalize-leftover cleanup: %s",
                len(result.cleanup_ids),
                ", ".join(result.cleanup_ids),
            )

        self.cleanup_retention()
        self._schedule_cleanup()
        return result

    def shutdown(self) -> None:
        """Flush all open journals and cancel the cleanup timer."""
        if self._cleanup_timer is not None:
            self._cleanup_timer.cancel()
            self._cleanup_timer = None

        with self._lock:
            for meeting_id in list(self._journals):
                self._close_journal(meeting_id)

    # ------------------------------------------------------------------
    # Meeting operations
    # ------------------------------------------------------------------

    def create_meeting(self, meta: MeetingMeta | None = None) -> MeetingMeta:
        """Create a new meeting directory and write initial metadata.

        Args:
            meta: Optional pre-populated metadata. If None, a new
                MeetingMeta with a fresh UUID is created.

        Returns:
            The MeetingMeta for the new meeting.
        """
        if meta is None:
            meta = MeetingMeta()

        if not meta.created_at:
            meta.created_at = datetime.now(UTC).isoformat()

        meeting_dir = self._meeting_dir(meta.meeting_id)
        meeting_dir.mkdir(parents=True, exist_ok=True)
        (meeting_dir / "audio").mkdir(exist_ok=True)

        self._write_meta(meta)
        logger.info("Meeting created: %s", meta.meeting_id)
        return meta

    def transition_state(self, meeting_id: str, new_state: MeetingState) -> MeetingMeta:
        """Atomically transition a meeting to a new state.

        Args:
            meeting_id: The meeting to transition.
            new_state: Target state.

        Returns:
            Updated MeetingMeta.

        Raises:
            ValueError: If the transition is not valid.
            FileNotFoundError: If the meeting does not exist.
        """
        meta = self._read_meta(meeting_id)
        allowed = _TRANSITIONS.get(meta.state, set())

        if new_state not in allowed:
            raise ValueError(
                f"Invalid state transition: {meta.state.value} -> {new_state.value} "
                f"(allowed: {[s.value for s in allowed]})"
            )

        meta.state = new_state
        self._write_meta(meta)

        if new_state in (MeetingState.COMPLETE, MeetingState.INTERRUPTED):
            with self._lock:
                self._close_journal(meeting_id)

        logger.info("Meeting %s: state -> %s", meeting_id, new_state.value)
        return meta

    def append_event(self, meeting_id: str, event: TranscriptEvent) -> None:
        """Append a TranscriptEvent to the meeting's journal.

        The journal is an append-only JSONL file. Events are buffered in
        the OS write cache and fsynced every ``journal_fsync_seconds``.

        Args:
            meeting_id: Target meeting.
            event: The transcript event to persist.
        """
        from meeting_scribe.runtime.ephemeral import (
            is_ephemeral,
            record_ephemeral_event,
        )

        # Privacy Mode: the transcript journal is never written to disk
        # (not even to scratch). This is the single boundary every live
        # transcript writer funnels through (ASR finals, furigana /
        # translation revisions, speaker catch-up), so one guard covers
        # them all. We DO record the event into a process-local
        # in-memory ring buffer so the popout's /api/meetings/{id}
        # cold-open backfill (which would otherwise read journal.jsonl)
        # can still rehydrate a closed-and-reopened popout within the
        # same session. Buffer is wiped on stop / cancel / process
        # restart - same data-residency guarantee as the rest of
        # Privacy Mode.
        if is_ephemeral(meeting_id):
            try:
                import json as _json

                record_ephemeral_event(meeting_id, _json.loads(event.model_dump_json()))
            except Exception:
                pass
            return
        line = event.model_dump_json() + "\n"
        data = line.encode("utf-8")

        with self._lock:
            fd, last_sync = self._get_journal_fd(meeting_id)
            os.write(fd, data)

            now = time.monotonic()
            if now - last_sync >= self._journal_fsync_seconds:
                self._fsync_fd(fd)
                self._journals[meeting_id] = (fd, now)

    def flush_journal(self, meeting_id: str) -> None:
        """Force-fsync the journal for a meeting.

        Call this during state transitions or before shutdown to
        guarantee all events are durable.
        """
        with self._lock:
            if meeting_id in self._journals:
                fd, _ = self._journals[meeting_id]
                self._fsync_fd(fd)
                self._journals[meeting_id] = (fd, time.monotonic())
                logger.debug("Journal flushed: %s", meeting_id)

    def next_seq(self, meeting_id: str) -> int:
        """Allocate the next per-meeting monotonic sequence number.

        Called at the journal + broadcast boundary for a final translated
        segment so the same number rides both the durable journal line and the
        live wire; a consumer can then detect a dropped line across a reconnect
        or a restart. The counter lives in memory for the life of the process.
        On the first allocation after a restart it is rehydrated from the
        journal's highest persisted ``seq`` so a resumed meeting continues past
        its last number and never reissues or rewinds one. Ephemeral (Privacy
        Mode) and fresh meetings have no on-disk journal, so their counter
        starts from 0 and the first allocated seq is 1.
        """
        with self._lock:
            current = self._seq_counters.get(meeting_id)
            if current is None:
                current = self._max_journaled_seq(meeting_id)
            nxt = current + 1
            self._seq_counters[meeting_id] = nxt
            return nxt

    def _max_journaled_seq(self, meeting_id: str) -> int:
        """Highest ``seq`` already written to a meeting's journal, or 0.

        Read once per meeting per process to rehydrate the in-memory counter
        after a restart. Must be called with ``self._lock`` held (via
        ``next_seq``). Lines that pre-date the seq field, or that never carried
        one, contribute nothing.
        """
        import json as _json

        path = self._journal_path(meeting_id)
        if not path.exists():
            return 0
        highest = 0
        for line in path.read_text().splitlines():
            if not line.strip():
                continue
            try:
                obj = _json.loads(line)
            except ValueError:
                continue
            seq = obj.get("seq")
            if isinstance(seq, int) and seq > highest:
                highest = seq
        return highest

    # ------------------------------------------------------------------
    # Crash recovery
    # ------------------------------------------------------------------

    def get_meta(self, meeting_id: str) -> MeetingMeta:
        """Read and return meeting metadata.

        Raises:
            FileNotFoundError: If the meeting does not exist.
        """
        return self._read_meta(meeting_id)

    def get_meeting_dir(self, meeting_id: str) -> Path:
        """Return the directory path for a meeting."""
        return self._meeting_dir(meeting_id)

    def get_audio_dir(self, meeting_id: str) -> Path:
        """Return the audio subdirectory path for a meeting."""
        return self._meeting_dir(meeting_id) / "audio"

    # ------------------------------------------------------------------
    # Phase B progress sidecar
    # ------------------------------------------------------------------
    #
    # A meeting that has been Stopped but is still finalizing in the
    # background needs to be visible to the operator across page reloads
    # and detail-view navigation. The legacy sync finalize emitted a
    # ``finalize_progress`` WS event with per-step ETA; the async split
    # broadcast events without persisting them, so a reload showed
    # nothing while Phase B was still grinding.
    #
    # The sidecar lives at ``<meeting_dir>/phase_b_progress.json`` and
    # has three possible shapes, distinguished by ``terminal`` + ``error``:
    #
    # * in-flight (terminal=false): step / total / label / eta_seconds /
    # session_uuid / started_at. ``session_uuid`` stamps the writing
    # process so the boot sweep can tell live state from a crashed
    # prior process.
    # * success-terminal: never persisted (cleared instead).
    # * failure-terminal (terminal=true, error set): step / total /
    # label / error.{code, message, step}. Persists until reprocess
    # succeeds or operator dismisses.

    def _meeting_dir(self, meeting_id: str) -> Path:
        # Privacy Mode: ephemeral meetings resolve to a wiped scratch tree
        # instead of the durable meetings dir. This is THE chokepoint -
        # every meeting-tree artifact (journal, meta, audio, room, speakers,
        # sidecars, tts, slides, artifacts, summary) lands wherever this
        # returns, so a single redirect keeps Privacy Mode categorical.
        from meeting_scribe.runtime.ephemeral import meeting_root

        return meeting_root(meeting_id, self._meetings_dir)

    def _meta_path(self, meeting_id: str) -> Path:
        return self._meeting_dir(meeting_id) / "meta.json"

    def _journal_path(self, meeting_id: str) -> Path:
        return self._meeting_dir(meeting_id) / "journal.jsonl"

    def read_journal_raw(self, meeting_id: str, max_lines: int = 500) -> list[str]:
        """Read raw JSON lines from a meeting's journal, deduped for replay.

        Under multi-target fan-out a single segment_id can have multiple
        translation entries (one per target language) plus the original
        ASR entry. We keep ONE surviving entry per bucket, where the
        bucket key is:

          - ``segment_id`` alone for ASR/non-translated entries
          - ``(segment_id, translation.target_language)`` for any entry
            that carries a translation

        Within a bucket the later-written entry wins - successive ASR
        revisions, ``in_progress`` → ``done`` upgrades, and furigana
        annotations all end up as the last line for their bucket. For
        legacy journals with exactly one translation per segment this
        produces the same output as the pre-fan-out dedup.

        Returns the last *max_lines* DEDUPED entries (most recent).
        """
        import json as _json

        path = self._journal_path(meeting_id)
        if not path.exists():
            return []
        lines = path.read_text().splitlines()

        # Chronology is ordered by segment_id first-seen, then by bucket
        # first-seen within each segment. That keeps
        # (seg1, en), (seg2, en), (seg3, "") in seg1/seg2/seg3 order
        # even when seg2's translation entry shows up after seg3.
        seen: dict[tuple[str, str], str] = {}
        bucket_order: dict[tuple[str, str], int] = {}
        segment_order: dict[str, int] = {}
        bucket_pos = 0
        segment_pos = 0

        for line in lines:
            if not line.strip():
                continue
            try:
                e = _json.loads(line)
            except ValueError, _json.JSONDecodeError:
                continue
            sid = e.get("segment_id")
            if not sid:
                continue
            if sid not in segment_order:
                segment_order[sid] = segment_pos
                segment_pos += 1
            translation = e.get("translation") or {}
            target = translation.get("target_language") or ""
            bucket = (sid, target)
            if bucket not in seen:
                bucket_order[bucket] = bucket_pos
                bucket_pos += 1
            seen[bucket] = line  # later line wins within a bucket

        # Drop the ASR-only ("") bucket for any segment that also has at
        # least one translation bucket - the translation entries carry
        # the source text and are strictly more informative. Segments
        # without any translation keep their ASR-only entry.
        segments_with_translation = {sid for (sid, target) in seen if target}
        surviving = [b for b in seen if not (b[1] == "" and b[0] in segments_with_translation)]
        surviving.sort(key=lambda b: (segment_order[b[0]], bucket_order[b]))
        deduped = [seen[b] for b in surviving]
        if len(deduped) > max_lines:
            return deduped[-max_lines:]
        return deduped

    def audit_meetings(self) -> list[dict]:
        """Scan meetings dir and return audit info for each meeting.

        Returns a list of dicts with keys:
            meeting_id, state, audio_duration_s, journal_lines,
            has_summary, has_timeline, has_audio, age_hours, meeting_dir
        """
        import json as _json
        from datetime import UTC, datetime

        meetings_dir = self._meetings_dir
        results: list[dict] = []
        if not meetings_dir.exists():
            return results

        now = datetime.now(UTC)
        for d in sorted(meetings_dir.iterdir()):
            if not d.is_dir():
                continue
            meta_path = d / "meta.json"
            if not meta_path.exists():
                continue
            try:
                meta = _json.loads(meta_path.read_text())
            except _json.JSONDecodeError, OSError:
                continue

            audio_path = d / "audio" / "recording.pcm"
            audio_bytes = audio_path.stat().st_size if audio_path.exists() else 0
            # s16le 16kHz mono = 32000 bytes/sec
            audio_duration_s = audio_bytes / 32000 if audio_bytes else 0

            journal_path = d / "journal.jsonl"
            journal_lines = 0
            if journal_path.exists():
                with journal_path.open() as f:
                    journal_lines = sum(1 for _ in f)

            created_at = meta.get("created_at", "")
            age_hours = 999999.0
            if created_at:
                try:
                    ts = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
                    age_hours = (now - ts).total_seconds() / 3600
                except ValueError, TypeError:
                    pass

            results.append(
                {
                    "meeting_id": meta.get("meeting_id", d.name),
                    "state": meta.get("state", "unknown"),
                    "audio_duration_s": round(audio_duration_s, 1),
                    "journal_lines": journal_lines,
                    "has_summary": (d / "summary.json").exists(),
                    "has_timeline": (d / "timeline.json").exists(),
                    "has_audio": audio_bytes > 1000,
                    "age_hours": round(age_hours, 1),
                    "meeting_dir": d,
                }
            )
        return results

    def _read_meta(self, meeting_id: str) -> MeetingMeta:
        """Read meta.json for a meeting."""
        path = self._meta_path(meeting_id)
        if not path.exists():
            raise FileNotFoundError(f"Meeting not found: {meeting_id}")
        return MeetingMeta.model_validate_json(path.read_text())

    def _write_meta(self, meta: MeetingMeta) -> None:
        """Atomically write meta.json using write-rename.

        Writes to a temporary file first, fsyncs, then renames into
        place. This guarantees that meta.json is never partially written.
        """
        meeting_dir = self._meeting_dir(meta.meeting_id)
        meeting_dir.mkdir(parents=True, exist_ok=True)

        target = meeting_dir / "meta.json"
        tmp = meeting_dir / "meta.json.tmp"

        data = meta.model_dump_json(indent=2).encode("utf-8")

        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, data)
            self._fsync_fd(fd)
        finally:
            os.close(fd)

        tmp.rename(target)

    # ────────────────────────────────────────────────────────────────
    # Per-meeting sidecar files (Phase 1 of the JA↔EN translation-
    # quality plan). Glossary + attendee roster live in independent
    # sidecar files NOT in MeetingMeta - `_write_meta` rewrites the
    # whole MeetingMeta on every state transition / admin edit, so any
    # ad-hoc keys added to MeetingMeta would be silently stripped.
    # Sidecars use the same atomic write-rename pattern as meta.json
    # and have independent lifecycle: stripped only by explicit `clear`
    # operations, never by ordinary meta rewrites.
    # ────────────────────────────────────────────────────────────────

    def _glossary_path(self, meeting_id: str) -> Path:
        return self._meeting_dir(meeting_id) / "glossary.json"

    def _attendees_path(self, meeting_id: str) -> Path:
        return self._meeting_dir(meeting_id) / "attendees.json"

    def read_meeting_glossary(self, meeting_id: str) -> dict[str, str]:
        """Return the per-meeting glossary as a {source: canonical}
        dict, or {} if no sidecar exists yet."""
        path = self._glossary_path(meeting_id)
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text())
        except json.JSONDecodeError:
            return {}
        terms = data.get("terms") if isinstance(data, dict) else None
        return {str(k): str(v) for k, v in (terms.items() if isinstance(terms, dict) else ())}

    def write_meeting_glossary(self, meeting_id: str, terms: dict[str, str]) -> None:
        """Atomically write the glossary sidecar. Empty dict is a
        valid state - equivalent to "no glossary" but distinguishable
        from the file having never been written."""
        meeting_dir = self._meeting_dir(meeting_id)
        meeting_dir.mkdir(parents=True, exist_ok=True)
        self._atomic_write_json(
            meeting_dir / "glossary.json",
            {"terms": {str(k): str(v) for k, v in terms.items()}},
        )

    def clear_meeting_glossary(self, meeting_id: str) -> None:
        path = self._glossary_path(meeting_id)
        if path.exists():
            path.unlink()

    def read_meeting_attendees(self, meeting_id: str) -> list[str]:
        """Return the per-meeting attendee roster, or [] if no sidecar
        exists yet."""
        path = self._attendees_path(meeting_id)
        if not path.exists():
            return []
        try:
            data = json.loads(path.read_text())
        except json.JSONDecodeError:
            return []
        attendees = data.get("attendees") if isinstance(data, dict) else None
        if not isinstance(attendees, list):
            return []
        return [str(a) for a in attendees]

    def write_meeting_attendees(self, meeting_id: str, attendees: list[str]) -> None:
        """Atomically write the attendees sidecar. Empty list is a
        valid state."""
        meeting_dir = self._meeting_dir(meeting_id)
        meeting_dir.mkdir(parents=True, exist_ok=True)
        self._atomic_write_json(
            meeting_dir / "attendees.json",
            {"attendees": [str(a) for a in attendees]},
        )

    def clear_meeting_attendees(self, meeting_id: str) -> None:
        path = self._attendees_path(meeting_id)
        if path.exists():
            path.unlink()

    def _atomic_write_json(self, target: Path, payload: dict) -> None:
        """Write-rename pattern shared by the sidecar writers. Same
        guarantees as `_write_meta`: fsync the data before the rename
        so we never see a half-written sidecar on disk."""
        tmp = target.with_suffix(target.suffix + ".tmp")
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, data)
            self._fsync_fd(fd)
        finally:
            os.close(fd)
        tmp.rename(target)

    def _get_journal_fd(self, meeting_id: str) -> tuple[int, float]:
        """Get or open the journal file descriptor for a meeting.

        Must be called with ``self._lock`` held.
        """
        if meeting_id in self._journals:
            return self._journals[meeting_id]

        journal_path = self._journal_path(meeting_id)
        fd = os.open(
            str(journal_path),
            os.O_WRONLY | os.O_CREAT | os.O_APPEND,
            0o600,
        )
        now = time.monotonic()
        self._journals[meeting_id] = (fd, now)
        return fd, now

    def _close_journal(self, meeting_id: str) -> None:
        """Close a journal file descriptor. Must be called with lock held."""
        if meeting_id not in self._journals:
            return

        fd, _ = self._journals.pop(meeting_id)
        try:
            self._fsync_fd(fd)
        finally:
            os.close(fd)

    @staticmethod
    def _fsync_fd(fd: int) -> None:
        """Fsync a file descriptor, falling back from fdatasync to fsync."""
        try:
            os.fdatasync(fd)
        except AttributeError:
            # Some platforms lack fdatasync; fall back to fsync.
            os.fsync(fd)

    # ── Audio Recording ─────────────────────────────────────

    def open_audio_writer(
        self, meeting_id: str, isolated: bool = True
    ) -> AudioWriter | AudioWriterProcess | NoOpAudioWriter:
        """Open an audio writer for the meeting. Creates audio/ directory.

        Args:
            meeting_id: Meeting identifier.
            isolated: If True, run writer in a separate process for crash
                      resilience. The writer survives main server crashes.
        """
        from meeting_scribe.runtime.ephemeral import is_ephemeral

        # Privacy Mode: raw audio is never persisted (not even to scratch).
        if is_ephemeral(meeting_id):
            return NoOpAudioWriter()
        audio_dir = self._meeting_dir(meeting_id) / "audio"
        audio_dir.mkdir(parents=True, exist_ok=True)
        path = audio_dir / "recording.pcm"
        if isolated:
            writer = AudioWriterProcess(path)
            writer.start()
            return writer
        return AudioWriter(path)

    def audio_offset_ms(self, meeting_id: str) -> int:
        """Get the audio recording offset in milliseconds.

        The PCM file may start later than the meeting's time origin
        (e.g., first audio chunk arrives seconds after meeting creation).
        Journal timestamps are absolute from meeting start, but PCM byte 0
        corresponds to audio_offset_ms. All audio reads must subtract this.

        Stored in meta.json as 'audio_offset_ms'. Falls back to 0 if not set
        (live recordings where AudioWriter.write_at aligns to elapsed_ms).
        """
        import json as _json

        meta_path = self._meeting_dir(meeting_id) / "meta.json"
        if meta_path.exists():
            try:
                meta = _json.loads(meta_path.read_text())
                return int(meta.get("audio_offset_ms", 0))
            except Exception:
                pass
        return 0

    def read_audio_segment(self, meeting_id: str, start_ms: int, end_ms: int) -> bytes:
        """Read a slice of audio from the recording as raw PCM.

        Accounts for audio_offset_ms: journal timestamps are absolute,
        but the PCM file starts at audio_offset_ms.
        """
        path = self._meeting_dir(meeting_id) / "audio" / "recording.pcm"
        if not path.exists():
            return b""
        offset = self.audio_offset_ms(meeting_id)
        bytes_per_sec = 16000 * 2  # s16le 16kHz mono
        start_byte = int(max(0, start_ms - offset) / 1000 * bytes_per_sec)
        end_byte = int(max(0, end_ms - offset) / 1000 * bytes_per_sec)
        with open(path, "rb") as f:
            f.seek(start_byte)
            return f.read(end_byte - start_byte)

    def save_detected_speakers(self, meeting_id: str, speakers: list) -> None:
        """Save detected speakers to detected_speakers.json."""
        import json as _json

        path = self._meeting_dir(meeting_id) / "detected_speakers.json"
        path.write_text(
            _json.dumps([s if isinstance(s, dict) else s.model_dump() for s in speakers], indent=2)
        )

    def load_detected_speakers(self, meeting_id: str) -> list:
        """Load detected speakers from detected_speakers.json."""
        import json as _json

        path = self._meeting_dir(meeting_id) / "detected_speakers.json"
        if not path.exists():
            return []
        try:
            return _json.loads(path.read_text())
        except Exception:
            return []

    def audio_duration_ms(self, meeting_id: str) -> int:
        """Get the total meeting duration in milliseconds (including offset)."""
        path = self._meeting_dir(meeting_id) / "audio" / "recording.pcm"
        if not path.exists():
            return 0
        size = path.stat().st_size
        pcm_duration_ms = int(size / (16000 * 2) * 1000)
        return pcm_duration_ms + self.audio_offset_ms(meeting_id)

    # ── Room Layout Persistence ──────────────────────────────

    def save_room_layout(self, meeting_id: str, layout: RoomLayout) -> None:
        """Atomically write room.json for a meeting."""

        meeting_dir = self._meeting_dir(meeting_id)
        meeting_dir.mkdir(parents=True, exist_ok=True)

        target = meeting_dir / "room.json"
        tmp = meeting_dir / "room.json.tmp"
        data = layout.model_dump_json(indent=2).encode("utf-8")

        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, data)
            self._fsync_fd(fd)
        finally:
            os.close(fd)
        tmp.rename(target)
        logger.info("Saved room layout to %s", target)

    def load_room_layout(self, meeting_id: str) -> RoomLayout | None:
        """Load room.json for a meeting. Returns None if not present."""

        path = self._meeting_dir(meeting_id) / "room.json"
        if not path.exists():
            return None
        try:
            return RoomLayout.model_validate_json(path.read_text())
        except Exception:
            logger.warning("Failed to load room layout from %s", path)
            return None

    def update_journal_speaker_identity(
        self,
        meeting_id: str,
        cluster_id: int,
        display_name: str,
    ) -> int:
        """Rewrite journal.jsonl: set identity=display_name for all events
        where speakers[0].cluster_id == cluster_id.

        Atomic via write-to-tmp + rename. Returns the number of events updated.
        Safe to call on a live meeting: the rename points journal.jsonl at a
        new inode, so the cached append fd (held by the live writer) is closed
        under the same lock. The next append reopens the current inode via
        _get_journal_fd, so no transcript event is written to the orphan.
        """
        import json as _json

        journal_path = self._meeting_dir(meeting_id) / "journal.jsonl"
        if not journal_path.exists():
            return 0

        tmp_path = journal_path.with_suffix(".jsonl.tmp")
        updated = 0
        with self._lock:
            with open(journal_path) as rf, open(tmp_path, "w") as wf:
                for line in rf:
                    if not line.strip():
                        continue
                    try:
                        event = _json.loads(line)
                    except _json.JSONDecodeError:
                        wf.write(line)
                        continue

                    speakers = event.get("speakers") or []
                    if speakers and speakers[0].get("cluster_id") == cluster_id:
                        speakers[0]["identity"] = display_name
                        speakers[0]["source"] = "enrolled"
                        speakers[0]["identity_confidence"] = 1.0
                        event["speakers"] = speakers
                        wf.write(_json.dumps(event) + "\n")
                        updated += 1
                    else:
                        wf.write(line)

            # Atomic rename swaps in a new inode. Any cached append fd now
            # points at the orphaned old inode, so close it under the lock;
            # the next append_event reopens journal.jsonl via _get_journal_fd.
            tmp_path.replace(journal_path)
            self._close_journal(meeting_id)

        logger.info(
            "Journal updated: meeting=%s cluster=%d name=%s events=%d",
            meeting_id,
            cluster_id,
            display_name,
            updated,
        )
        return updated

    def _schedule_cleanup(self) -> None:
        """Schedule the next retention cleanup run."""
        interval_seconds = self._cleanup_interval_hours * 3600
        self._cleanup_timer = threading.Timer(interval_seconds, self._cleanup_tick)
        self._cleanup_timer.daemon = True
        self._cleanup_timer.start()

    def _cleanup_tick(self) -> None:
        """Run retention cleanup and reschedule."""
        try:
            self.cleanup_retention()
        except Exception:
            logger.exception("Retention cleanup failed")
        finally:
            self._schedule_cleanup()
