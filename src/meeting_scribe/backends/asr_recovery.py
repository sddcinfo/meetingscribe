"""ASR recovery state machine (W6a) - submission tracking + replay.

Extracted from asr_vllm.py as a mixin to keep the backend under the size
ceiling. ``VllmASRBackend`` inherits ``_RecoveryMixin``; every method here
operates on instance state created in ``VllmASRBackend.__init__`` and may
call sibling methods (e.g. ``process_audio_bytes``) resolved via the MRO.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Literal

import httpx

from meeting_scribe.runtime import state

# Log under the backend's namespace, not this module's - these methods are
# mixed into VllmASRBackend and their log lines are part of the ASR backend's
# operational surface (dashboards/tests key on ``...backends.asr_vllm``).
logger = logging.getLogger("meeting_scribe.backends.asr_vllm")

# Defensive ceiling on `_submissions` size - see W6a plan note.
# At a worst-case sustained submission rate of ~3 Hz during failure,
# 500 entries covers ~3 minutes of complete inability to recover
# before any submissions get dropped.
_MAX_UNRESOLVED_SUBMISSIONS = 500

# Hard cap on total replay duration. If a single recovery's replay
# would take >120s of audio, log ERROR and skip the remainder -
# better degraded than dead.
_REPLAY_DURATION_CAP_S = 120.0


def _is_retriable_asr_error(exc: BaseException) -> bool:
    """True for transport-level ASR failures where a retry (or a replay
    once the backend recovers) can plausibly succeed: a 5xx server error,
    or any httpx transport fault (ConnectError, ReadTimeout, and the rest
    of the httpx.TransportError tree). A 4xx is the caller's request being
    rejected and a KeyError/IndexError is a malformed 200 body: replaying
    the identical bytes cannot fix either, so both are non-retriable."""
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500
    return isinstance(exc, httpx.TransportError)


@dataclass
class InflightSubmission:
    """Tracks a single ASR submission's audio offsets + status, so
    after a watchdog escalation we can replay from the EARLIEST
    unresolved offset (not from the much-later escalation tail).

    Eviction policy:
    - status="complete" → REMOVED from `_submissions` immediately
      (successful submissions never accumulate).
    - status="failed" or "inflight" → KEPT until either a successful
      replay supersedes them (offset < replay_end_offset) or the
      defensive ceiling fires.
    """

    request_id: int
    audio_start_offset: int  # recording.pcm byte offset of first chunk
    audio_end_offset: int  # one past the last chunk
    submitted_at: float  # time.monotonic()
    status: Literal["inflight", "complete", "failed"]
    generation: int  # _recovery_generation at submission time


class _RecoveryMixin:
    # ── W6a - Recovery state machine helpers ────────────────────
    # All offset capture goes through `_begin_recovery_pending()`. Do
    # NOT inline `current_recording_pcm_offset()` on the watchdog
    # escalation path elsewhere - that's the iteration-3/4 bug the
    # plan explicitly forbids.

    # Bounded in-place retry for a single ASR submission. One retry (two
    # attempts total) with a short backoff absorbs a transient 5xx / connection
    # blip in place, so the operator never sees the segment drop. Past the
    # budget the submission is terminal and routed into replay. Class-level so a
    # test can shrink the backoff per instance without touching __init__.
    _submit_max_attempts: int = 2
    _submit_retry_backoff_s: float = 0.35

    async def _transcribe_with_retry(
        self,
        *,
        base: str,
        audio_b64: str,
        system_prompt: str,
        transport: str,
        language_hint: str | None,
    ) -> tuple[str, str | None]:
        """POST one chunk to Qwen3-ASR under GPU admission, retrying once on a
        retriable transport/5xx fault before giving up.

        Re-raises the final exception (a re-raised CancelledError, a
        non-retriable 4xx or parse error, or a retriable error whose retry also
        failed) so the caller owns submission-tracking + recovery. The
        gpu_admission abort path is untouched: PreemptedByProd / AdmissionRefused
        are RuntimeError, not httpx errors, so they propagate without a retry."""
        from meeting_scribe.asr_request import transcribe_audio_chunk
        from meeting_scribe.runtime.gpu_admission import gpu_admission

        attempt = 0
        while True:
            attempt += 1
            try:
                return await gpu_admission().guarded_call(
                    lambda: transcribe_audio_chunk(
                        client=self._client,
                        asr_url=base,
                        model=self._model,
                        audio_b64=audio_b64,
                        system_prompt=system_prompt,
                        transport=transport,  # type: ignore[arg-type]
                        language=language_hint,
                        max_tokens=512,
                        # knob B locked in 2026-05-21 after reprocess A/B
                        # (97/105 identical) + live test (no regressions on
                        # 18-segment recording 0b29a856 vs baseline ee0498cc).
                        # vLLM Qwen3-ASR recipe recommends 0.01 over 0.0 to
                        # avoid greedy-decode stuck-token loops on ambiguous
                        # audio.
                        temperature=0.01,
                        # Live ASR is the tightest-SLA path in the stack (user
                        # hears silence otherwise). vLLM priority: lower = earlier.
                        priority=-20,
                    ),
                    label="asr",
                )
            except asyncio.CancelledError:
                raise
            except (httpx.HTTPError, KeyError, IndexError) as exc:
                if attempt >= self._submit_max_attempts or not _is_retriable_asr_error(exc):
                    raise
                logger.info(
                    "vLLM ASR request failed (attempt %d/%d), retrying: %s",
                    attempt,
                    self._submit_max_attempts,
                    exc,
                )
                await asyncio.sleep(self._submit_retry_backoff_s)

    def unresolved_failed_ranges(self) -> list[tuple[int, int]]:
        """Audio byte-range(s) of submissions with no landed transcript, for the
        stop-time honesty check. Same unresolved set (`inflight` + `failed`) that
        `_begin_recovery_pending` replays from, sorted by start offset."""
        return sorted(
            (s.audio_start_offset, s.audio_end_offset)
            for s in self._submissions
            if s.status in ("inflight", "failed")
        )

    def reset_for_new_meeting(self) -> None:
        """Clear per-meeting LIVE recovery + submission state.

        Submission tracking is meeting-scoped: `_submissions` is never cleared on
        the live path, so a terminal failure from a prior meeting would otherwise
        leak in and seed the next recovery's earliest-unresolved capture with a
        stale byte-range. Bumping the generation makes any still-in-flight task
        from the old meeting read as stale on return.

        Stage 2 will add a DURABLE back-fill obligation (an on-disk record of
        unresolved gaps). That record MUST NOT be cleared here: this resets only
        the in-memory live state, never the durable obligation."""
        self._submissions.clear()
        self._recovery_state = "NORMAL"
        self._recovery_start_offset = None
        self._recovery_generation += 1
        self._watchdog_consecutive_fires = 0
        self._recovery_requested.clear()

    def _begin_recovery_pending(self) -> None:
        """Single source of truth for offset capture on watchdog escalation.

        Replay must cover audio submitted to a hung backend during the
        multi-watchdog-fire window before escalation, so we capture
        the earliest unresolved submission's start offset, NOT the
        current tail of recording.pcm.

        Idempotent: if state is already RECOVERY_PENDING or REPLAYING
        the call is a no-op. This blocks stale-task-driven re-entry
        - a superseded httpx request whose timeout fires mid-recovery
        cannot bump the watchdog counter past 3 again and re-trigger
        this method (the response-path generation guard already
        ignores its result; this guard is the second line of defence).
        """
        if self._recovery_state != "NORMAL":
            return  # already in recovery; no-op

        # Bump epoch FIRST - older submissions become stale before
        # they have a chance to mutate any shared state.
        self._recovery_generation += 1

        # Best-effort cancel of in-flight tasks. The generation guard
        # remains the safety net regardless of cancellation.
        for task in list(self._inflight_tasks):
            if not task.done():
                task.cancel()

        unresolved = [s for s in self._submissions if s.status in ("inflight", "failed")]
        if unresolved:
            self._recovery_start_offset = min(s.audio_start_offset for s in unresolved)
        else:
            # Defensive fallback. Shouldn't happen because watchdog
            # fires imply timed-out submissions exist; if it does we
            # may have lost some audio - log loudly.
            logger.warning(
                "ASR recovery escalation with empty in-flight submissions "
                "deque; falling back to current recording offset, "
                "transcript may have a hole"
            )
            self._recovery_start_offset = state.current_recording_pcm_offset()

        self._recovery_state = "RECOVERY_PENDING"
        try:
            state.metrics.watchdog_escalations_total += 1
        except AttributeError:
            pass  # metrics not yet wired (warmup); harmless
        self._recovery_requested.set()

    def _track_submission_start(
        self, audio_start_offset: int, audio_end_offset: int
    ) -> InflightSubmission:
        """Record an outgoing transcribe request. Caller is
        responsible for calling `_track_submission_complete` /
        `_track_submission_failed` exactly once per submission (with
        the generation guard built in). Enforces the
        _MAX_UNRESOLVED_SUBMISSIONS ceiling defensively."""
        self._next_request_id += 1
        sub = InflightSubmission(
            request_id=self._next_request_id,
            audio_start_offset=audio_start_offset,
            audio_end_offset=audio_end_offset,
            submitted_at=time.monotonic(),
            status="inflight",
            generation=self._recovery_generation,
        )
        self._submissions.append(sub)

        # Defensive ceiling - drop oldest "failed" entry if exceeded.
        # Never drop "inflight" (those are still pending real outcome).
        if len(self._submissions) > _MAX_UNRESOLVED_SUBMISSIONS:
            for i, s in enumerate(self._submissions):
                if s.status == "failed":
                    del self._submissions[i]
                    logger.error(
                        "ASR submission tracking exceeded %d unresolved "
                        "entries; dropping oldest failed entry "
                        "(request_id=%d offset=%d) - transcript may have "
                        "a hole",
                        _MAX_UNRESOLVED_SUBMISSIONS,
                        s.request_id,
                        s.audio_start_offset,
                    )
                    # Future: emit a structured `submission_tracking_overflow`
                    # WS event (W6b will own that wiring).
                    break

        return sub

    def _track_submission_complete(self, sub: InflightSubmission) -> bool:
        """Mark a submission complete. Returns True if the result
        should be processed (generation matches), False if it's a
        stale-generation response that must be silently discarded."""
        if sub.generation != self._recovery_generation:
            logger.debug(
                "ignoring stale response from generation %d (current=%d)",
                sub.generation,
                self._recovery_generation,
            )
            return False
        # Success → REMOVE the entry (do not let completed submissions
        # accumulate; the deque retains only inflight + failed).
        try:
            self._submissions.remove(sub)
        except ValueError:
            pass  # already evicted by replay; harmless
        return True

    def _track_submission_failed(self, sub: InflightSubmission, exc: BaseException) -> bool:
        """Mark a submission failed. Returns True if the failure
        should be processed (generation matches), False if it's a
        stale-generation result that must be silently discarded.

        Failed entries are RETAINED in `_submissions` so the next
        recovery escalation knows the earliest unresolved offset.
        Replay (or the defensive ceiling) is what eventually evicts
        them."""
        if sub.generation != self._recovery_generation:
            logger.debug(
                "ignoring stale failure from generation %d (current=%d): %s",
                sub.generation,
                self._recovery_generation,
                exc,
            )
            return False
        sub.status = "failed"
        return True

    async def replay_until_caught_up(self, start_offset: int) -> int:
        """Replay recording.pcm from `start_offset` to the current
        write head, submitting each chunk through the production
        transcribe path. Returns the final replay-end offset.

        Bounded by `_REPLAY_DURATION_CAP_S` (120s of audio); past
        that, log ERROR + advance offset to live + return. Better
        degraded than dead.

        Caller (W6b supervisor) is responsible for setting state to
        REPLAYING before calling this and resetting to NORMAL after
        completion. The replay submissions themselves go through the
        normal `process_audio_bytes` path with `_is_replay=True` so
        the live-suppression check skips them."""
        offset = start_offset
        bytes_per_sec = 16000 * 2  # s16le @ 16 kHz
        replay_started_at = time.monotonic()
        # Read a 3.5s buffer's worth of audio per replay step - same
        # natural cadence as the normal flush threshold.
        chunk_bytes = int(3.5 * bytes_per_sec)
        chunk_bytes -= chunk_bytes % 2  # keep alignment

        meeting_dir = state.current_meeting and state.storage.get_meeting_dir(
            state.current_meeting.meeting_id
        )
        pcm_path = meeting_dir / "audio" / "recording.pcm" if meeting_dir else None
        if pcm_path is None or not pcm_path.exists():
            logger.warning("replay_until_caught_up: no recording.pcm path; nothing to replay")
            return offset

        with pcm_path.open("rb") as fh:
            while True:
                live_offset = state.current_recording_pcm_offset()
                if offset >= live_offset:
                    break  # caught up

                # Cap total replay duration.
                replayed_s = (offset - start_offset) / bytes_per_sec
                if replayed_s > _REPLAY_DURATION_CAP_S:
                    skipped_s = (live_offset - offset) / bytes_per_sec
                    logger.error(
                        "ASR replay duration exceeded %.0fs, skipping "
                        "%.1fs of audio (offset=%d → %d)",
                        _REPLAY_DURATION_CAP_S,
                        skipped_s,
                        offset,
                        live_offset,
                    )
                    offset = live_offset
                    break

                fh.seek(offset)
                read_n = min(chunk_bytes, live_offset - offset)
                pcm = fh.read(read_n)
                if not pcm:
                    break
                # Sample offset for transcript alignment is byte-offset
                # divided by 2 (s16le).
                sample_offset = offset // 2
                await self.process_audio_bytes(pcm, sample_offset=sample_offset, _is_replay=True)
                offset += len(pcm)

        replay_end_offset = offset

        # Drop submissions superseded by replay (those whose
        # audio_start_offset falls in [start_offset, replay_end_offset)).
        self._submissions = [
            s for s in self._submissions if s.audio_start_offset >= replay_end_offset
        ]
        logger.info(
            "ASR replay caught up at offset=%d (replayed %d bytes, %.1fs, %.1fs wall)",
            replay_end_offset,
            replay_end_offset - start_offset,
            (replay_end_offset - start_offset) / bytes_per_sec,
            time.monotonic() - replay_started_at,
        )
        return replay_end_offset
