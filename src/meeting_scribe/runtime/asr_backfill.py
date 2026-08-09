"""Durable per-meeting store of post-stop ASR back-fill obligations.

Stage 1 (``routes/meeting_stop_asr_gap``) only LOGGED a warning when a meeting
was stopped while the ASR backend still held unresolved failed submissions, so
the audio for those byte-ranges sat on disk (``recording.pcm``) with no
transcript. Stage 2 gives that gap a durable home: an on-disk obligation that
survives an app restart and a new meeting starting, so a stopped-while-ASR-down
meeting is always back-filled once ASR recovers.

Modeled on ``translation/failed_backlog`` (the sibling store for retryable
translation failures): one JSONL file per meeting, one line per unresolved audio
byte-range, rewritten in place as ranges are discharged. The resumer
(``runtime/asr_backfill_supervisor``) parks on ``obligations_event`` and drains
each meeting's ranges through an isolated, meeting-bound sink.

Why one line per range (not one record with a range list): discharge is
range-at-a-time and success-gated, so the same drop-consumed / keep-survivor
merge the translation store already proved out maps directly onto it.

The per-range segment_id is DETERMINISTIC in the audio byte-range, so a re-run
(after a mid-obligation app restart) writes the identical segment_id and the
journal's segment_id dedup (``storage.read_journal_raw``) collapses it to
exactly one entry. The obligation record is the primary idempotency ledger; the
deterministic key is the second line of defense.

Privacy Mode: an ephemeral meeting never wrote ``recording.pcm`` and must leave
nothing on disk, so it is never enqueued here (the stop path stays log-only).
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from pathlib import Path
from typing import Any

from meeting_scribe.runtime import state
from meeting_scribe.runtime.ephemeral import is_ephemeral
from meeting_scribe.util.atomic_io import atomic_append_jsonl, read_jsonl

logger = logging.getLogger(__name__)

BACKFILL_FILENAME = "asr_backfill.jsonl"

# A range that keeps failing every discharge pass is eventually abandoned rather
# than retried forever: a permanently rejecting endpoint must not spin one range
# indefinitely. The gap is logged loudly on the way out (better degraded than a
# hot loop). Five attempts spans well past a normal ASR pod cold reload.
MAX_BACKFILL_ATTEMPTS = 5

# One lock serializes every file mutation (append + rewrite) so a discharge
# rewrite can never lose an enqueue append that lands between its read and write.
_io_lock_obj: asyncio.Lock | None = None

# Lazily-created so importing this module never touches a running loop (mirrors
# the failed_backlog / translate_ready singleflight locks).
_obligations_event_obj: asyncio.Event | None = None

# Meeting ids known to carry an outstanding back-fill obligation. The union of
# live-recorded ids (enqueue on stop) and the startup disk scan.
_outstanding: set[str] = set()


def backfill_segment_id(meeting_id: str, start: int, end: int) -> str:
    """Deterministic segment_id for one audio byte-range of one meeting.

    The journal is per-meeting, so the (start, end) byte-range alone identifies
    the segment within it; the id is stable across re-runs so the journal's
    segment_id dedup makes a repeated back-fill (e.g. after an app restart mid
    obligation) land exactly once. ``meeting_id`` is unused in the string on
    purpose: it is already the directory scope, and a readable id aids debugging.
    """
    return f"asr-backfill-{start}-{end}"


def _io_lock() -> asyncio.Lock:
    global _io_lock_obj
    if _io_lock_obj is None:
        _io_lock_obj = asyncio.Lock()
    return _io_lock_obj


def obligations_event() -> asyncio.Event:
    """Lazily-created singleton the resumer parks on; set on every enqueue."""
    global _obligations_event_obj
    if _obligations_event_obj is None:
        _obligations_event_obj = asyncio.Event()
    return _obligations_event_obj


def has_outstanding() -> bool:
    """True iff any meeting currently carries an outstanding obligation."""
    return bool(_outstanding)


def outstanding_meeting_ids() -> list[str]:
    """Snapshot of meeting ids with an outstanding obligation."""
    return sorted(_outstanding)


def _meeting_dir(meeting_id: str) -> Path | None:
    """Resolve a meeting's dir via storage, or None when storage is absent."""
    storage = state.storage
    if storage is None:
        return None
    try:
        return storage.get_meeting_dir(meeting_id)
    except Exception:
        return None


def _backfill_path(meeting_id: str) -> Path | None:
    meeting_dir = _meeting_dir(meeting_id)
    return (meeting_dir / BACKFILL_FILENAME) if meeting_dir is not None else None


def _dedup_by_segment(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse to one record per segment_id, last line wins.

    A re-enqueue of the same range reuses the same deterministic segment_id, so
    the newest record (the last written) is the one to discharge.
    """
    by_key: dict[Any, dict[str, Any]] = {}
    for rec in records:
        seg = rec.get("segment_id")
        if seg is None:
            continue
        by_key[seg] = rec
    return list(by_key.values())


async def enqueue_obligation(
    *,
    meeting_id: str,
    pcm_path: str,
    language_pair: list[str],
    ranges: list[tuple[int, int]],
) -> int:
    """Persist an obligation for a stopped meeting's unresolved audio ranges.

    Writes one JSONL line per range carrying the shared context (frozen
    ``recording.pcm`` path + language pair) plus the deterministic per-range
    segment_id, registers the meeting outstanding, and wakes the resumer.
    Returns the number of ranges enqueued. Ephemeral meetings are skipped
    (Privacy Mode leaves nothing on disk).
    """
    if is_ephemeral(meeting_id) or not ranges:
        return 0
    path = _backfill_path(meeting_id)
    if path is None:
        logger.warning("asr_backfill: no meeting dir for %s; obligation dropped", meeting_id)
        return 0
    pair = list(language_pair or [])
    async with _io_lock():
        for start, end in ranges:
            atomic_append_jsonl(
                path,
                {
                    "meeting_id": meeting_id,
                    "pcm_path": pcm_path,
                    "language_pair": pair,
                    "start": int(start),
                    "end": int(end),
                    "segment_id": backfill_segment_id(meeting_id, int(start), int(end)),
                    "attempt_count": 0,
                },
            )
    _outstanding.add(meeting_id)
    obligations_event().set()
    return len(ranges)


async def load_ranges(meeting_id: str) -> list[dict[str, Any]]:
    """Return the outstanding range records for a meeting (deduped by segment)."""
    path = _backfill_path(meeting_id)
    if path is None:
        return []
    async with _io_lock():
        records = read_jsonl(path)
    return _dedup_by_segment(records)


async def commit(
    meeting_id: str,
    survivors: list[dict[str, Any]],
    resolved_ids: set[str],
) -> None:
    """Merge one discharge pass's outcome without clobbering a concurrent write.

    Under one lock hold: re-read the store, drop every range the pass RESOLVED
    (transcribed + journaled, or confirmed empty), replace retained ranges with
    the ``survivors`` (their bumped attempt_count revisions), and keep any record
    the pass never touched. Only an empty merged result unlinks the file and
    deregisters the meeting, so a range that is still outstanding keeps the
    meeting armed for the next cycle. This is the success-GATE: a range is only
    evicted here, after its ASR response was confirmed by the caller.
    """
    survivor_ids = {r.get("segment_id") for r in survivors}

    def _merge(current: list[dict[str, Any]]) -> list[dict[str, Any]]:
        kept = [
            rec
            for rec in current
            if rec.get("segment_id")
            and rec["segment_id"] not in resolved_ids
            and rec["segment_id"] not in survivor_ids
        ]
        return _dedup_by_segment(kept) + survivors

    async with _io_lock():
        path = _backfill_path(meeting_id)
        if path is None:
            return
        merged = _merge(read_jsonl(path))
        if not merged:
            path.unlink(missing_ok=True)
            _outstanding.discard(meeting_id)
            return
        _atomic_rewrite_jsonl(path, merged)
        _outstanding.add(meeting_id)


def scan_disk_for_obligations(meetings_root: Path) -> list[str]:
    """Register + return meeting ids whose obligation file survived a restart.

    Called first by the resumer so a process that persisted an obligation then
    died (before or mid discharge) still drains it, even though no live stop
    fires the enqueue this boot.
    """
    found: list[str] = []
    if not meetings_root.exists():
        return found
    for child in meetings_root.iterdir():
        if not child.is_dir():
            continue
        path = child / BACKFILL_FILENAME
        try:
            has_data = path.exists() and path.stat().st_size > 0
        except OSError:
            has_data = False
        if has_data:
            _outstanding.add(child.name)
            found.append(child.name)
    return found


def _atomic_rewrite_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    """Rewrite a JSONL file in full via tmp + rename (atomic_append only adds)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{uuid.uuid4().hex}.tmp")
    body = "".join(json.dumps(rec, ensure_ascii=False) + "\n" for rec in records)
    tmp.write_text(body, encoding="utf-8")
    tmp.replace(path)


def _reset_for_tests() -> None:
    """Test hook: drop all module state so each test starts from a clean slate."""
    global _io_lock_obj, _obligations_event_obj
    _io_lock_obj = None
    _obligations_event_obj = None
    _outstanding.clear()
