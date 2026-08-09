"""ASR stop-time gap accounting, extracted from routes/meeting_stop.py.

Split out to keep meeting_stop.py under the file-size ceiling. Holds the
Stage 1 stop-time honesty helper: if the ASR backend still holds unresolved
failed submissions after the flush, do not drop them silently. The logger name
is intentionally the shared ``meeting_scribe.routes.meeting_lifecycle`` (same as
meeting_stop.py) so a single caplog filter covers the whole stop path.
"""

from __future__ import annotations

import asyncio
import logging
import time

from meeting_scribe.runtime import state

logger = logging.getLogger("meeting_scribe.routes.meeting_lifecycle")

# Best-effort window at stop for an in-flight ASR replay to close a gap before
# we declare it. Bounded so stop never wedges on a stuck recovery.
_ASR_STOP_RECOVERY_BUDGET_S = 3.0


async def _honor_unresolved_asr_gaps_on_stop(mid: str) -> None:
    """Stop-time honesty for ASR failures, with a durable back-fill obligation.

    If the ASR backend still holds unresolved failed/inflight submissions after
    the flush, those audio byte-ranges never produced a transcript. Do not drop
    them silently: give any in-flight live replay a brief bounded window to catch
    up, then, for any remaining gap, log an explicit WARNING AND write a durable
    back-fill obligation (frozen recording.pcm path + byte-ranges + language pair
    + stable per-range keys) that the resumer discharges once ASR recovers. This
    survives ``state.current_meeting`` being cleared and a new meeting starting.
    Clears the live recovery/submission state on the way out so it cannot leak
    into the next meeting (the durable obligation is independent of it)."""
    backend = state.asr_backend
    if backend is None or not hasattr(backend, "unresolved_failed_ranges"):
        return
    if not backend.unresolved_failed_ranges():
        return

    deadline = time.monotonic() + _ASR_STOP_RECOVERY_BUDGET_S
    while (
        getattr(backend, "_recovery_state", "NORMAL") != "NORMAL"
        and time.monotonic() < deadline
        and backend.unresolved_failed_ranges()
    ):
        await asyncio.sleep(0.25)

    ranges = backend.unresolved_failed_ranges()
    if ranges:
        logger.warning(
            "ASR transcript gap at stop meeting=%s: %d unresolved submission(s), "
            "audio byte-range(s)=%s. Audio is on disk (recording.pcm); enqueuing "
            "durable back-fill.",
            mid,
            len(ranges),
            ranges,
        )
        await _enqueue_durable_backfill(mid, backend, ranges)
    if hasattr(backend, "reset_for_new_meeting"):
        backend.reset_for_new_meeting()


async def _enqueue_durable_backfill(mid: str, backend, ranges: list[tuple[int, int]]) -> None:
    """Persist an isolated back-fill obligation for the stopped meeting's gaps.

    Runs while ``state.current_meeting`` is still set (the stop path clears it
    right after this helper), so it can read the meeting's authoritative language
    pair. Ephemeral (Privacy Mode) meetings never wrote recording.pcm, so they
    stay log-only. Best-effort: an enqueue failure must never wedge stop, the
    gap warning above already stands as the honesty record."""
    from meeting_scribe.runtime import asr_backfill
    from meeting_scribe.runtime.ephemeral import is_ephemeral

    if is_ephemeral(mid) or state.storage is None or state.current_meeting is None:
        return
    try:
        meeting_dir = state.storage.get_meeting_dir(mid)
        pcm_path = meeting_dir / "audio" / "recording.pcm"
        language_pair = list(
            getattr(state.current_meeting, "language_pair", None)
            or sorted(getattr(backend, "_language_pair", None) or [])
        )
        n = await asr_backfill.enqueue_obligation(
            meeting_id=mid,
            pcm_path=str(pcm_path),
            language_pair=language_pair,
            ranges=ranges,
        )
        logger.warning(
            "ASR transcript gap at stop meeting=%s: durable back-fill obligation "
            "enqueued for %d range(s); resumer re-transcribes once ASR recovers.",
            mid,
            n,
        )
    except Exception:
        logger.exception("ASR gap: durable back-fill enqueue failed meeting=%s", mid)
