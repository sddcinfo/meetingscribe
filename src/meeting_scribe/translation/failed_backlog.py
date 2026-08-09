"""Durable per-meeting store of retryable translation failures + replay claims.

When the shared translate backend goes down mid-meeting, every segment fails
translation with ``reason=None`` (a retryable failure): the live queue marks it
FAILED, broadcasts, bumps a metric, and persists nothing, so the content is lost
forever. This module gives those retryable failures a durable home so a
supervisor can replay them once the backend is really healthy again.

Two files live in each meeting dir:
  * ``failed_translations.jsonl`` - the outstanding retryable failures.
  * ``failed_translations.dead.jsonl`` - records that exhausted
    ``MAX_REPLAY_ATTEMPTS`` (kept for forensics, never replayed).

Why NOT reuse ``pending_translations.jsonl`` (the A4 quiesce backlog): that
file's consumers defer while a meeting is live and only ever append; this store
is rewritten in place as attempt counts accumulate. Sharing one file would race
a rewrite against an append and a live-defer against a live-replay.

Privacy Mode: an ephemeral meeting must leave nothing on disk. Its retryable
failures go to a bounded in-process deque instead, discarded (never persisted)
once the meeting is no longer ephemeral-registered.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from meeting_scribe.runtime import state
from meeting_scribe.runtime.ephemeral import is_ephemeral
from meeting_scribe.util.atomic_io import atomic_append_jsonl, read_jsonl

logger = logging.getLogger(__name__)

FAILED_FILENAME = "failed_translations.jsonl"
DEAD_FILENAME = "failed_translations.dead.jsonl"

# A retryable failure that keeps failing every replay is eventually dead-lettered
# rather than retried forever - a wedged backend must not spin one segment
# indefinitely. Five attempts spans well past a normal 35B cold reload.
MAX_REPLAY_ATTEMPTS = 5

# Cap on in-process ephemeral (Privacy Mode) records per meeting.
_EPHEMERAL_MAX = 500


# One lock serializes every file mutation (append / rewrite / dead-letter) so a
# rewrite can never lose an append that lands between its read and its write.
_io_lock_obj: asyncio.Lock | None = None

# Lazy so importing this module never touches a running loop (mirrors the
# translate_ready / tts_ready singleflight locks).
_failures_event_obj: asyncio.Event | None = None

# Meeting ids known to carry outstanding retryable failures. The supervisor
# reads this to decide which meetings to replay; it is the union of live-recorded
# ids and the startup disk scan.
_outstanding: set[str] = set()

# Privacy Mode: retryable failures for ephemeral meetings, never on disk.
_ephemeral_buffers: dict[str, deque[dict[str, Any]]] = {}

# Per-(meeting, segment, target) claim locks shared by BOTH replay paths (this
# supervisor and finalize-time ``_replay_one_meeting``) so check-translate-append
# is atomic per key across the process. Refcounted so idle keys are pruned.
_claim_locks: dict[tuple[str, str, str], asyncio.Lock] = {}
_claim_refcount: dict[tuple[str, str, str], int] = {}


def _io_lock() -> asyncio.Lock:
    global _io_lock_obj
    if _io_lock_obj is None:
        _io_lock_obj = asyncio.Lock()
    return _io_lock_obj


def failures_event() -> asyncio.Event:
    """Lazily-created singleton the supervisor parks on; set on every record."""
    global _failures_event_obj
    if _failures_event_obj is None:
        _failures_event_obj = asyncio.Event()
    return _failures_event_obj


def has_outstanding() -> bool:
    """True iff any meeting currently carries outstanding retryable failures."""
    return bool(_outstanding)


def outstanding_meeting_ids() -> list[str]:
    """Snapshot of meeting ids with outstanding retryable failures."""
    return sorted(_outstanding)


def _meeting_dir(meeting_id: str) -> Path | None:
    """Resolve a meeting's dir via storage, or None when storage is absent.

    Privacy Mode never reaches here (ephemeral records live in memory), so this
    always resolves the durable tree for a persisted meeting.
    """
    storage = state.storage
    if storage is None:
        return None
    try:
        return storage.get_meeting_dir(meeting_id)
    except Exception:
        return None


def _dedup_last_wins(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collapse to one record per ``(segment_id, target_lang)``, last line wins.

    A later ASR revision of the same segment reuses the same key, so the newest
    record (the last written) is the one to replay.
    """
    by_key: dict[tuple[Any, Any], dict[str, Any]] = {}
    for rec in records:
        by_key[(rec.get("segment_id"), rec.get("target_lang"))] = rec
    return list(by_key.values())


async def record_retryable_failure(
    *,
    meeting_id: str,
    event: Any,
    target_lang: str,
    kind: str,
    is_baseline: bool,
) -> None:
    """Persist one retryable failure for later replay.

    ``kind`` is ``"timeout"`` / ``"backend_error"`` / ``"wrong_script"``. The
    record mirrors the pending-backlog shape plus ``kind`` / ``failed_at`` /
    ``attempt_count`` so the replay key stays ``(segment_id, target_lang)``.
    """
    record = {
        "meeting_id": meeting_id,
        "segment_id": event.segment_id,
        "target_lang": target_lang,
        "source_text": event.text,
        "source_lang": event.language,
        "is_baseline": is_baseline,
        "kind": kind,
        "failed_at": time.time(),
        "attempt_count": 0,
    }

    if is_ephemeral(meeting_id):
        buf = _ephemeral_buffers.setdefault(meeting_id, deque(maxlen=_EPHEMERAL_MAX))
        buf.append(record)
        _outstanding.add(meeting_id)
        failures_event().set()
        return

    meeting_dir = _meeting_dir(meeting_id)
    if meeting_dir is None:
        logger.warning(
            "failed_backlog: no meeting dir for %s; retryable failure dropped seg=%s",
            meeting_id,
            event.segment_id,
        )
        return
    path = meeting_dir / FAILED_FILENAME
    async with _io_lock():
        atomic_append_jsonl(path, record)
    _outstanding.add(meeting_id)
    failures_event().set()


async def load_records(meeting_id: str) -> list[dict[str, Any]]:
    """Return the outstanding retryable records for a meeting (deduped).

    Ephemeral meetings whose registration has ended (meeting stopped +
    privacy-wiped) yield nothing and are dropped without ever hitting disk.
    """
    buf = _ephemeral_buffers.get(meeting_id)
    if buf is not None:
        if not is_ephemeral(meeting_id):
            _ephemeral_buffers.pop(meeting_id, None)
            _outstanding.discard(meeting_id)
            return []
        return _dedup_last_wins(list(buf))

    meeting_dir = _meeting_dir(meeting_id)
    if meeting_dir is None:
        return []
    path = meeting_dir / FAILED_FILENAME
    async with _io_lock():
        records = read_jsonl(path)
    return _dedup_last_wins(records)


async def commit_replay_results(
    meeting_id: str,
    survivors: list[dict[str, Any]],
    consumed_keys: set[tuple[str, str]],
) -> None:
    """Merge one replay cycle's outcome without clobbering mid-cycle arrivals.

    A replay cycle spans many seconds (translate time + spacing per item), and a
    live worker can record NEW failures while it runs. A wholesale rewrite from
    the cycle's starting snapshot would silently drop those, so this re-reads
    the store and rewrites it under ONE lock hold: records whose
    ``(segment_id, target_lang)`` key the cycle consumed (replayed to DONE,
    journal-skipped, dead-lettered) are dropped, ``survivors`` (the bumped
    attempt-count revisions of retryably-failed records) are appended, and every
    unconsumed record (a mid-cycle arrival) is kept for the next cycle. Records
    missing their key fields are dropped as malformed. Only an empty merged
    result unlinks the file (or drops the ephemeral buffer) and deregisters the
    meeting; otherwise the meeting stays registered so the supervisor re-arms.
    """

    def _merge(current: list[dict[str, Any]]) -> list[dict[str, Any]]:
        kept = [
            rec
            for rec in current
            if rec.get("segment_id")
            and rec.get("target_lang")
            and (rec.get("segment_id"), rec.get("target_lang")) not in consumed_keys
        ]
        return _dedup_last_wins(kept) + survivors

    buf = _ephemeral_buffers.get(meeting_id)
    if buf is not None or is_ephemeral(meeting_id):
        if not is_ephemeral(meeting_id):
            # Privacy registration ended mid-cycle: discard, never persist.
            _ephemeral_buffers.pop(meeting_id, None)
            _outstanding.discard(meeting_id)
            return
        merged = _merge(list(buf) if buf is not None else [])
        if not merged:
            _ephemeral_buffers.pop(meeting_id, None)
            _outstanding.discard(meeting_id)
            return
        _ephemeral_buffers[meeting_id] = deque(merged, maxlen=_EPHEMERAL_MAX)
        _outstanding.add(meeting_id)
        return

    meeting_dir = _meeting_dir(meeting_id)
    if meeting_dir is None:
        return
    path = meeting_dir / FAILED_FILENAME
    async with _io_lock():
        merged = _merge(read_jsonl(path))
        if not merged:
            path.unlink(missing_ok=True)
            _outstanding.discard(meeting_id)
            return
        _atomic_rewrite_jsonl(path, merged)
        _outstanding.add(meeting_id)


async def dead_letter(meeting_id: str, records: list[dict[str, Any]]) -> None:
    """Append exhausted records to the dead-letter file (never for ephemeral)."""
    if not records or meeting_id in _ephemeral_buffers or is_ephemeral(meeting_id):
        return
    meeting_dir = _meeting_dir(meeting_id)
    if meeting_dir is None:
        return
    path = meeting_dir / DEAD_FILENAME
    async with _io_lock():
        for rec in records:
            atomic_append_jsonl(path, rec)


def scan_disk_for_outstanding(meetings_root: Path) -> list[str]:
    """Register + return meeting ids whose failed-backlog file survived a restart.

    Called first by the supervisor so a process that persisted failures then died
    before replaying still replays them, even though no live failure fires this
    boot.
    """
    found: list[str] = []
    if not meetings_root.exists():
        return found
    for child in meetings_root.iterdir():
        if not child.is_dir():
            continue
        path = child / FAILED_FILENAME
        try:
            has_data = path.exists() and path.stat().st_size > 0
        except OSError:
            has_data = False
        if has_data:
            _outstanding.add(child.name)
            found.append(child.name)
    return found


@asynccontextmanager
async def replay_claim(meeting_id: str, segment_id: str, target_lang: str):
    """Serialize check-translate-append for one ``(segment, target)`` key.

    Both replay paths (this supervisor and finalize-time ``_replay_one_meeting``)
    run in one process and can race the same key. Holding this claim around the
    journal re-check + translate + append makes exactly-once landing structural,
    not timing-dependent. Locks are refcounted so an idle key is pruned.
    """
    key = (meeting_id, segment_id, target_lang)
    lock = _claim_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _claim_locks[key] = lock
    _claim_refcount[key] = _claim_refcount.get(key, 0) + 1
    try:
        async with lock:
            yield
    finally:
        _claim_refcount[key] -= 1
        if _claim_refcount[key] <= 0:
            _claim_refcount.pop(key, None)
            _claim_locks.pop(key, None)


def _atomic_rewrite_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    """Rewrite a JSONL file in full via tmp + rename (atomic_append only adds)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{uuid.uuid4().hex}.tmp")
    body = "".join(json.dumps(rec, ensure_ascii=False) + "\n" for rec in records)
    tmp.write_text(body, encoding="utf-8")
    tmp.replace(path)


def _reset_for_tests() -> None:
    """Test hook: drop all module state so each test starts from a clean slate."""
    global _io_lock_obj, _failures_event_obj
    _io_lock_obj = None
    _failures_event_obj = None
    _outstanding.clear()
    _ephemeral_buffers.clear()
    _claim_locks.clear()
    _claim_refcount.clear()
