"""Crash-recovery + retention + phase-B sidecar logic - extracted from storage.py.

Artifact helpers + ``_RecoveryMixin`` (recover_interrupted / cleanup_retention /
phase-B sidecar methods) which MeetingStorage inherits; methods reach sibling
methods + instance state via the MRO.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

from meeting_scribe.models import MeetingMeta, MeetingState

logger = logging.getLogger("meeting_scribe.storage")


class RecoverInterruptedResult(NamedTuple):
    """Triage outcome from :meth:`MeetingStorage.recover_interrupted`.

    Attributes:
        interrupted_count: Number of meetings transitioned to INTERRUPTED
            in this pass (RECORDING/FINALIZING with no resumable
            finalize_context, or REPROCESSING that crashed).
        finalizing_ids: Meetings whose Phase B should be resumed by the
            ``finalize_recovery.replay_pending_finalize`` driver.
        cleanup_ids: Meetings already at COMPLETE but with leftover
            finalize artifacts on disk (Phase B crashed between
            transition_state(COMPLETE) and _cleanup_finalize_context_files).
    """

    interrupted_count: int
    finalizing_ids: list[str]
    cleanup_ids: list[str]


# Names of files Phase A may have written before its `phase_a_done: true`
# rewrite. If the meeting goes to INTERRUPTED before that rewrite, these
# stale partials must be swept so a future Stop on a fresh meeting (or a
# reprocess on this one) doesn't see them and act on bad assumptions.
_PHASE_A_PARTIAL_ARTIFACTS: tuple[str, ...] = (
    "asr_tail.bin",
    "asr_tail.json",
    "eager_summary_cache.json",
    "pending_translations.jsonl",
    "finalize_context.json",
)


# Names of files Phase B may have written during its run. Used by the
# cleanup-only recovery path AND by the in-process Phase B success path
# at end-of-finalize. Removal is idempotent (missing_ok=True).
_PHASE_B_ARTIFACTS: tuple[str, ...] = (
    *_PHASE_A_PARTIAL_ARTIFACTS,
    "finalize_progress.json",
    "tail_events.jsonl",
    "tail_events.jsonl.applied_offset",
    "tail_translations.jsonl",
    ".diarize_attached",
)


def _sweep_phase_a_artifacts(meeting_dir: Path) -> None:
    """Remove every Phase A sidecar file from ``meeting_dir``.

    Idempotent - uses ``unlink(missing_ok=True)`` so concurrent calls
    don't race. Called from ``recover_interrupted`` when Phase A
    crashed mid-write (``phase_a_done: false`` on disk) so the meeting
    is left in a known-clean state before INTERRUPTED.
    """
    for name in _PHASE_A_PARTIAL_ARTIFACTS:
        (meeting_dir / name).unlink(missing_ok=True)


def best_effort_cleanup_finalize_artifacts(meeting_dir: Path) -> None:
    """Remove every Phase A + Phase B sidecar file from ``meeting_dir``.

    Used by the cleanup-only recovery path when a COMPLETE meeting has
    leftover finalize artifacts (Phase B crashed after the COMPLETE
    transition but before its end-of-step-7 cleanup). Idempotent.
    """
    for name in _PHASE_B_ARTIFACTS:
        (meeting_dir / name).unlink(missing_ok=True)


# Valid state transitions.


def _is_reprocess_active(meeting_dir: Path) -> bool:
    """True if ``meeting_dir/.reprocess.lock`` exists AND names a
    still-live process.

    Used by ``MeetingStorage.recover_interrupted`` to distinguish a
    crashed reprocess (recoverable) from one running right now in
    another process (must not be touched). The lock is written by
    ``reprocess_meeting`` at step 0 and removed at step 7.

    Returns False on any parse error or when the PID is dead -
    treating ambiguity as "not active" is safe because the worst
    case is a recovery that races a live reprocess, which is the
    status quo we are trying to fix. A false negative here is no
    worse than today; a false positive (thinking it's active when
    it isn't) would permanently strand the meeting in REPROCESSING.
    """
    lock = meeting_dir / ".reprocess.lock"
    if not lock.exists():
        return False
    try:
        payload = json.loads(lock.read_text())
        pid = int(payload.get("pid", -1))
    except ValueError, OSError, json.JSONDecodeError:
        return False
    if pid <= 0:
        return False
    try:
        # signal 0 is the POSIX "is this PID alive" probe - no
        # signal delivered, just an errno check.
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Another user's PID - treat as alive (conservative). On a
        # single-user dev box this branch shouldn't fire; on a multi-
        # tenant host, better to strand the meeting than race.
        return True
    return True


class _RecoveryMixin:
    def recover_interrupted(self) -> RecoverInterruptedResult:
        """Triage every meeting on disk for crash recovery.

        Per the Phase A / Phase B split's recovery contract, the
        authoritative marker for "this meeting is mid-finalize" is the
        durable ``finalize_context.json`` file (with ``phase_a_done:
        true``), not ``meta.state`` - the meta transition can race the
        durable write in either direction. The mapping:

        =========================  ================  ================  ===========================================
        meta.state                 finalize_context  phase_a_done      Action
        =========================  ================  ================  ===========================================
        RECORDING                  absent            -                 → INTERRUPTED
        RECORDING                  present           false             → INTERRUPTED + sweep partial sidecars
        RECORDING                  present           true              → force FINALIZING, schedule Phase B
        FINALIZING                 present           true              → schedule Phase B
        FINALIZING                 present           false             → INTERRUPTED
        FINALIZING                 absent            -                 → INTERRUPTED
        FINALIZING (mtime > TTL)   any               -                 → INTERRUPTED (defensive)
        COMPLETE                   present           -                 → schedule cleanup-only
        =========================  ================  ================  ===========================================

        Also garbage-collects empty meetings that contain no final
        transcript events - these are the leftovers from a Start →
        nothing-said → Stop / crash path and only clutter the sidebar.

        Returns:
            ``RecoverInterruptedResult`` listing the per-bucket meeting
            ids that the lifespan recovery driver should act on. The
            ``interrupted_count`` is the number marked INTERRUPTED in
            this pass; ``finalizing_ids`` is the list to spawn Phase B
            for; ``cleanup_ids`` is the list with leftover finalize
            artifacts to sweep.
        """
        result = RecoverInterruptedResult(interrupted_count=0, finalizing_ids=[], cleanup_ids=[])
        if not self._meetings_dir.exists():
            return result

        # TTL for stale FINALIZING - anything older than this is no
        # longer worth resuming and falls through to INTERRUPTED so the
        # restart loop can't spin on a permanently-failing meeting.
        max_age_s = float(os.environ.get("SCRIBE_FINALIZE_MAX_AGE_S", "3600"))

        for meeting_dir in self._meetings_dir.iterdir():
            if not meeting_dir.is_dir():
                continue

            meta_path = meeting_dir / "meta.json"
            if not meta_path.exists():
                continue

            try:
                meta = MeetingMeta.model_validate_json(meta_path.read_text())
            except Exception:
                logger.warning("Corrupt meta.json in %s - skipping", meeting_dir.name)
                continue

            ctx_path = meeting_dir / "finalize_context.json"
            ctx_present = ctx_path.exists()
            phase_a_done = False
            if ctx_present:
                try:
                    payload = json.loads(ctx_path.read_text())
                    phase_a_done = bool(payload.get("phase_a_done", False))
                except Exception:
                    logger.warning(
                        "Corrupt finalize_context.json in %s - treating as missing",
                        meeting_dir.name,
                    )
                    ctx_present = False

            # Stale-FINALIZING TTL: if mtime of meta exceeds TTL, downgrade.
            if meta.state == MeetingState.FINALIZING:
                age_s = time.time() - meta_path.stat().st_mtime
                if age_s > max_age_s:
                    logger.warning(
                        "Meeting %s in FINALIZING for %.0fs > %.0fs TTL - "
                        "marking INTERRUPTED and sweeping leftovers",
                        meta.meeting_id,
                        age_s,
                        max_age_s,
                    )
                    _sweep_phase_a_artifacts(meeting_dir)
                    meta.state = MeetingState.INTERRUPTED
                    self._write_meta(meta)
                    result = result._replace(interrupted_count=result.interrupted_count + 1)
                    continue

            # RECORDING with finalize_context.json present and phase_a_done
            # → force-transition to FINALIZING and schedule Phase B
            # resume. (Crash between Phase A's marker rewrite and the
            # transition_state call.)
            if meta.state == MeetingState.RECORDING and ctx_present and phase_a_done:
                self.transition_state(meta.meeting_id, MeetingState.FINALIZING)
                result = result._replace(
                    finalizing_ids=[*result.finalizing_ids, meta.meeting_id],
                )
                logger.info(
                    "Meeting %s: RECORDING + finalize_context (phase_a_done) "
                    "- force-transitioned to FINALIZING for Phase B resume",
                    meta.meeting_id,
                )
                continue

            # FINALIZING with phase_a_done=true → resume Phase B normally.
            if meta.state == MeetingState.FINALIZING and ctx_present and phase_a_done:
                result = result._replace(
                    finalizing_ids=[*result.finalizing_ids, meta.meeting_id],
                )
                logger.info(
                    "Meeting %s: FINALIZING + phase_a_done - scheduling Phase B resume",
                    meta.meeting_id,
                )
                continue

            # COMPLETE with leftover finalize_context.json → cleanup-only
            # (Phase B finished but crashed before _cleanup_finalize_context_files).
            if meta.state == MeetingState.COMPLETE and ctx_present:
                result = result._replace(
                    cleanup_ids=[*result.cleanup_ids, meta.meeting_id],
                )
                logger.info(
                    "Meeting %s: COMPLETE with leftover finalize_context - "
                    "scheduling cleanup-only pass",
                    meta.meeting_id,
                )
                # Don't `continue` - fall through to empty-meeting GC below
                # so a COMPLETE-with-leftovers meeting can still be GC'd
                # if its journal is empty.
                # (Note: cleanup_ids will still get the leftover sweep in
                # the recovery driver. Empty-meeting GC may delete the
                # meeting entirely, in which case the driver's cleanup
                # is a no-op via missing_ok unlinks.)

            # RECORDING + (no ctx OR phase_a_done=false) → INTERRUPTED.
            # FINALIZING + (no ctx OR phase_a_done=false) → INTERRUPTED.
            elif meta.state in (MeetingState.RECORDING, MeetingState.FINALIZING):
                if ctx_present and not phase_a_done:
                    # Phase A crashed mid-write - sweep its partial sidecars
                    # so the meeting_dir is in a known-bad state.
                    _sweep_phase_a_artifacts(meeting_dir)
                meta.state = MeetingState.INTERRUPTED
                self._write_meta(meta)
                result = result._replace(interrupted_count=result.interrupted_count + 1)
                logger.info(
                    "Recovered meeting %s: marked interrupted",
                    meta.meeting_id,
                )
            elif meta.state == MeetingState.REPROCESSING:
                # REPROCESSING on disk has two interpretations:
                # (a) a prior reprocess was killed mid-flight (e.g.
                # systemd stop timeout) - we want to recover it
                # back to COMPLETE so the meeting is viewable.
                # (b) a reprocess is ACTIVELY RUNNING right now in
                # another process (the CLI ``full-reprocess``
                # path, or a second server). Flipping state
                # here would race the live reprocess and crash
                # its step-7 COMPLETE transition.
                #
                # The lock file at ``.reprocess.lock`` distinguishes
                # them: reprocess_meeting writes it before step 0's
                # state flip and removes it after step 7's. A lock
                # whose PID is still alive means (b); a missing or
                # stale-PID lock means (a). Only (a) is recovered.
                if _is_reprocess_active(meeting_dir):
                    logger.info(
                        "Meeting %s: reprocess in progress (lock held) - "
                        "leaving state=reprocessing, not recovering",
                        meta.meeting_id,
                    )
                    continue
                # A reprocess that failed AFTER overwriting the derived
                # artifacts, with no snapshot to restore them, leaves this
                # marker and rolls the journal back to its pre-reprocess
                # content. The derived files (speakers / lanes / timeline) may
                # be stale or partial, so flipping straight to COMPLETE here
                # would re-create the inconsistent COMPLETE the reprocess-time
                # guard refused. Regenerate them from the restored journal
                # first; if that fails, leave REPROCESSING for an operator
                # re-reprocess rather than label a mismatched set COMPLETE.
                failed_marker = meeting_dir / "reprocess_failed.json"
                if failed_marker.exists():
                    if not self._regenerate_derived_from_journal(meeting_dir):
                        logger.warning(
                            "Meeting %s: reprocess_failed marker present and "
                            "derived-artifact regen failed - leaving "
                            "state=reprocessing for an operator re-reprocess",
                            meta.meeting_id,
                        )
                        continue
                    failed_marker.unlink(missing_ok=True)
                self.transition_state(meta.meeting_id, MeetingState.COMPLETE)
                # Clean up the stale lock so a subsequent recovery pass
                # doesn't trip the liveness check against a dead PID.
                (meeting_dir / ".reprocess.lock").unlink(missing_ok=True)
                result = result._replace(interrupted_count=result.interrupted_count + 1)
                logger.info(
                    "Recovered meeting %s: reprocess was killed; state -> complete",
                    meta.meeting_id,
                )

            # Delete any meeting (interrupted, complete, or just-recovered)
            # that has no final transcript events. These are the
            # zero-event carcasses the user doesn't want to see.
            #
            # NOTE (see ../../../UPGRADE-NOTES-2026-04.md): this cleanup
            # is the reason 8 integration tests in tests/test_pipeline.py,
            # tests/test_security.py, tests/test_server_endpoints.py, and
            # tests/test_system.py fail with 404. They do
            # start -> stop -> GET /api/meetings/{id}/... without ever
            # recording audio, so the meeting hits this branch between
            # stop and the follow-up fetch. Fix options: make the tests
            # record a minimal audio blob, expose a preserve_empty knob
            # on the test server, or mark the affected tests xfail.
            if meta.state in (MeetingState.INTERRUPTED, MeetingState.COMPLETE):
                journal_path = meeting_dir / "journal.jsonl"
                if not self._journal_has_final_events(journal_path):
                    # SAFETY INVARIANT (added 2026-04-14): never delete
                    # a meeting that still has real audio on disk.
                    # Audio is unrecoverable - the journal, timeline,
                    # and speaker files can all be regenerated from
                    # the PCM via reprocess, but a deleted PCM is gone
                    # forever. On 2026-04-14 a journal wipe + server
                    # restart triggered this cleanup and destroyed an
                    # 88-minute meeting recording. Never again.
                    pcm_path = meeting_dir / "audio" / "recording.pcm"
                    if pcm_path.exists() and pcm_path.stat().st_size > 0:
                        logger.info(
                            "Preserving %s meeting %s - has %d bytes of audio "
                            "(journal is empty but audio is recoverable via reprocess)",
                            meta.state.value,
                            meta.meeting_id,
                            pcm_path.stat().st_size,
                        )
                        continue
                    try:
                        import shutil

                        shutil.rmtree(meeting_dir)
                        logger.info(
                            "Deleted empty %s meeting %s (no audio, no journal)",
                            meta.state.value,
                            meta.meeting_id,
                        )
                    except Exception as e:
                        logger.warning(
                            "Failed to delete empty meeting %s: %s",
                            meta.meeting_id,
                            e,
                        )

        return result

    def _regenerate_derived_from_journal(self, meeting_dir) -> bool:
        """Rebuild detected_speakers / speaker_lanes / timeline from the
        meeting's journal so they match it again.

        Deterministic and backend-free (the diarize clustering already lives in
        the journal), so it is safe to run at boot recovery. Used to heal a
        meeting whose reprocess failed after overwriting the derived artifacts
        with no snapshot to restore them (the journal was rolled back, the
        derived files were left stale/partial). Returns True on success.
        """
        journal_path = meeting_dir / "journal.jsonl"
        if not journal_path.exists():
            return False
        try:
            import json as _json

            from meeting_scribe.server_support.meeting_artifacts import (
                _generate_speaker_data,
                _generate_timeline,
            )

            _generate_speaker_data(meeting_dir, journal_path, _json)
            _generate_timeline(meeting_dir.name, meeting_dir=meeting_dir)
            return True
        except Exception:
            logger.exception(
                "Could not regenerate derived artifacts for %s from its journal",
                meeting_dir.name,
            )
            return False

    @staticmethod
    def _journal_has_final_events(journal_path) -> bool:
        """Return True if the journal has at least one final, non-empty event."""
        if not journal_path.exists():
            return False
        try:
            import json as _json

            for line in journal_path.read_text().splitlines():
                if not line.strip():
                    continue
                try:
                    e = _json.loads(line)
                except Exception:
                    continue
                if e.get("is_final") and (e.get("text") or "").strip():
                    return True
        except Exception:
            # On unexpected read error, be conservative and keep the meeting.
            return True
        return False

    # ------------------------------------------------------------------
    # Retention cleanup
    # ------------------------------------------------------------------

    def cleanup_retention(self) -> int:
        """Delete meetings older than ``retention_days``.

        Returns:
            Number of meetings deleted.
        """
        if not self._meetings_dir.exists():
            return 0

        cutoff = datetime.now(UTC) - timedelta(days=self._retention_days)
        deleted = 0

        for meeting_dir in self._meetings_dir.iterdir():
            if not meeting_dir.is_dir():
                continue

            meta_path = meeting_dir / "meta.json"
            if not meta_path.exists():
                continue

            try:
                meta = MeetingMeta.model_validate_json(meta_path.read_text())
            except Exception:
                continue

            if not meta.created_at:
                continue

            try:
                created = datetime.fromisoformat(meta.created_at)
            except ValueError:
                continue

            if created < cutoff and meta.state in (
                MeetingState.COMPLETE,
                MeetingState.INTERRUPTED,
            ):
                shutil.rmtree(meeting_dir)
                deleted += 1
                logger.info(
                    "Retention cleanup: deleted meeting %s (created %s)",
                    meta.meeting_id,
                    meta.created_at,
                )

        if deleted:
            logger.info("Retention cleanup: %d meeting(s) deleted", deleted)
        return deleted

    # ------------------------------------------------------------------
    # Read helpers
    # ------------------------------------------------------------------

    def _phase_b_sidecar_path(self, meeting_id: str) -> Path:
        return self._meeting_dir(meeting_id) / "phase_b_progress.json"

    def _write_phase_b_atomic(self, meeting_id: str, payload: dict) -> None:
        path = self._phase_b_sidecar_path(meeting_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps(payload, indent=2) + "\n")
        tmp.replace(path)

    def write_phase_b_progress(
        self,
        meeting_id: str,
        *,
        step: int,
        total: int,
        label: str,
        eta_seconds: int | float,
        session_uuid: str,
        started_at: float,
    ) -> None:
        """Persist an in-flight Phase B progress tick.

        Stamped with the current process's ``session_uuid`` so the boot
        sweep can distinguish "this process is still working" from
        "previous process crashed mid-step".
        """
        self._write_phase_b_atomic(
            meeting_id,
            {
                "terminal": False,
                "step": int(step),
                "total_steps": int(total),
                "label": str(label),
                "eta_seconds": max(0, int(eta_seconds)),
                "session_uuid": str(session_uuid),
                "started_at": float(started_at),
            },
        )

    def write_phase_b_failure(
        self,
        meeting_id: str,
        *,
        step: int,
        total: int,
        label: str,
        code: str,
        message: str,
    ) -> None:
        """Persist a Phase B failure-terminal sidecar.

        ``code`` is a stable string consumed by the UI for branching
        (e.g. ``diarize_failed``, ``summary_failed``, ``interrupted``,
        ``phase_b_failed``). ``message`` is operator-safe text - raw
        exception text is never persisted; it goes to the log instead.
        Sidecar lives until reprocess succeeds or operator dismisses.
        """
        self._write_phase_b_atomic(
            meeting_id,
            {
                "terminal": True,
                "step": int(step),
                "total_steps": int(total),
                "label": str(label),
                "error": {
                    "code": str(code),
                    "message": str(message),
                    "step": int(step),
                },
            },
        )

    def clear_phase_b_progress(self, meeting_id: str) -> None:
        """Remove the sidecar - called on success-terminal and reprocess success."""
        self._phase_b_sidecar_path(meeting_id).unlink(missing_ok=True)

    def read_phase_b_progress(self, meeting_id: str) -> dict | None:
        """Return the sidecar verbatim, or None if absent / unreadable."""
        path = self._phase_b_sidecar_path(meeting_id)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text())
        except OSError, json.JSONDecodeError:
            return None
        return data if isinstance(data, dict) else None

    def sweep_orphan_phase_b_sidecars(self, current_session_uuid: str) -> list[str]:
        """Rewrite stale in-flight sidecars from prior processes.

        Called once at lifespan boot, before any client can read meeting
        metadata. Any sidecar that is ``terminal=false`` AND whose
        ``session_uuid`` doesn't match the current process is by
        definition an orphan from a crashed prior boot - Phase B tasks
        are in-memory and don't survive a process restart. Rewrite it
        as a failure-terminal sidecar with ``code="interrupted"`` so the
        API never returns ambiguous in-flight state.

        Returns the list of meeting IDs that were rewritten.
        """
        rewritten: list[str] = []
        if not self._meetings_dir.exists():
            return rewritten
        for meeting_dir in self._meetings_dir.iterdir():
            if not meeting_dir.is_dir():
                continue
            sidecar = meeting_dir / "phase_b_progress.json"
            if not sidecar.exists():
                continue
            try:
                data = json.loads(sidecar.read_text())
            except OSError, json.JSONDecodeError:
                continue
            if not isinstance(data, dict):
                continue
            if data.get("terminal") is True:
                continue
            if data.get("session_uuid") == current_session_uuid:
                continue
            mid = meeting_dir.name
            self.write_phase_b_failure(
                mid,
                step=int(data.get("step", 0) or 0),
                total=int(data.get("total_steps", 7) or 7),
                label=str(data.get("label", "") or ""),
                code="interrupted",
                message="Finalize was interrupted - try Reprocess",
            )
            rewritten.append(mid)
        return rewritten

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
