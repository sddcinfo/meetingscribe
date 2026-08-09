"""Privacy-Mode (ephemeral meeting) support - the single source of truth
for where a meeting's on-disk tree lives.

When Privacy Mode is on, a meeting must leave **nothing** durable on disk.
The codebase builds meeting-tree paths in many places (storage, slides,
route-level speaker edits via ``safe_paths``), so per-writer gating does not
converge. Instead this module is the *one* meeting-root resolver every
in-tree path goes through:

* normal meetings resolve to ``<meetings_dir>/<id>`` (durable), and
* ephemeral meetings resolve to ``<scratch_root>/<id>`` - a temp tree that
  is wiped on stop/cancel and on server startup.

Combined with no-op'ing the raw-audio + journal writers (so the most
sensitive data never touches disk at all - see ``storage.py``) and a small
set of explicitly out-of-tree gates (enrollment WAVs, telemetry sinks), the
guarantee is categorical: it does not depend on having enumerated every
writer under the meeting tree.

A ``scripts/ci_local.py`` grep-guard forbids constructing
``…_meetings_dir / <id>`` outside this module so new bypasses can't reappear.
"""

from __future__ import annotations

import shutil
import tempfile
from collections import deque
from pathlib import Path
from typing import Any

# Process-wide set of meeting ids currently running in ephemeral mode.
# Populated at meeting start (before the dir is created) and cleared when
# the scratch tree is wiped. Only one meeting records at a time, but a set
# keeps the contract simple and reentrant.
_EPHEMERAL_IDS: set[str] = set()

# In-memory transcript-event ring buffer for ephemeral meetings.
# Privacy Mode skips the journal.jsonl write (see ``storage.py``), but
# every live transcript-aware surface - the popout's cold-open
# /api/meetings/{id} backfill, the admin SPA reload-rehydration -
# needs SOMEWHERE to source the events it already broadcast. Without
# this buffer, an operator closing and reopening the popout on a
# Privacy-Mode meeting sees a blank transcript even though events
# were flowing live a moment ago.
#
# Each entry is the JSON-shaped dict the broadcaster would have
# written to journal.jsonl; readers dedup by (segment_id, revision)
# the same way the journal walker does. The cap exists so a long
# meeting can't grow the buffer unboundedly; older events fall off
# the head. The buffer is process-local - server restart wipes it,
# matching the rest of the Privacy-Mode guarantee.
_BUFFER_MAX = 2000
_EPHEMERAL_EVENT_BUFFERS: dict[str, deque[dict[str, Any]]] = {}

# Subdirectory of the system temp dir that holds every ephemeral meeting
# tree. The whole directory is disposable; it is rmtree'd on startup so a
# crash mid-meeting can't strand transcript/audio scratch across reboots.
# Honors ``TMPDIR`` (the dev sidecar overrides it for per-instance
# isolation), since ``tempfile.gettempdir()`` reads it.
_SCRATCH_DIRNAME = "ms-ephemeral"


def scratch_root() -> Path:
    """Root directory for all ephemeral meeting scratch trees."""
    return Path(tempfile.gettempdir()) / _SCRATCH_DIRNAME


def mark_ephemeral(meeting_id: str) -> None:
    """Register ``meeting_id`` as ephemeral. Call BEFORE creating its dir."""
    _EPHEMERAL_IDS.add(meeting_id)
    _EPHEMERAL_EVENT_BUFFERS[meeting_id] = deque(maxlen=_BUFFER_MAX)


def unmark_ephemeral(meeting_id: str) -> None:
    _EPHEMERAL_IDS.discard(meeting_id)
    _EPHEMERAL_EVENT_BUFFERS.pop(meeting_id, None)


def is_ephemeral(meeting_id: str | None) -> bool:
    return bool(meeting_id) and meeting_id in _EPHEMERAL_IDS


def record_ephemeral_event(meeting_id: str, event: dict[str, Any]) -> None:
    """Append a transcript event to the ephemeral in-memory buffer.

    No-op when the meeting isn't ephemeral, when the buffer wasn't
    pre-allocated (in tests that bypass ``mark_ephemeral``), or when
    the event isn't a transcript segment (no ``segment_id``).
    """
    if not event.get("segment_id"):
        return
    buf = _EPHEMERAL_EVENT_BUFFERS.get(meeting_id)
    if buf is None:
        return
    buf.append(event)


def get_ephemeral_events(meeting_id: str) -> list[dict[str, Any]]:
    """Snapshot of the ephemeral event buffer for a meeting.

    Returns a list copy (safe to iterate without holding any lock) in
    arrival order. Empty list if the meeting isn't ephemeral, isn't
    being tracked, or hasn't seen any events yet.
    """
    buf = _EPHEMERAL_EVENT_BUFFERS.get(meeting_id)
    return list(buf) if buf else []


def meeting_root(meeting_id: str, durable_root: Path) -> Path:
    """Resolve a meeting's root directory.

    Returns the scratch path for ephemeral meetings, else
    ``durable_root / meeting_id``. This is the ONLY place meeting-tree
    path resolution should branch on privacy mode.

    Refuses ids that are not a single, benign path segment. Server-minted
    meeting ids are uuid4 strings, but several routes feed a client-supplied
    path parameter straight into this join, and Starlette decodes %2F AFTER
    route matching, so "..", "a/../b", or an absolute path in the parameter
    would otherwise walk out of the meetings tree.
    """
    if (
        not meeting_id
        or meeting_id in (".", "..")
        or "/" in meeting_id
        or "\\" in meeting_id
        or "\x00" in meeting_id
    ):
        raise ValueError(f"invalid meeting id: {meeting_id!r}")
    if is_ephemeral(meeting_id):
        return scratch_root() / meeting_id
    return durable_root / meeting_id


def wipe_meeting(meeting_id: str) -> None:
    """Remove an ephemeral meeting's scratch tree and unregister it.

    Best-effort + idempotent: safe to call for non-ephemeral ids (no-op)
    and for already-wiped trees.
    """
    if meeting_id in _EPHEMERAL_IDS:
        shutil.rmtree(scratch_root() / meeting_id, ignore_errors=True)
        _EPHEMERAL_IDS.discard(meeting_id)
        _EPHEMERAL_EVENT_BUFFERS.pop(meeting_id, None)


def wipe_all_scratch() -> None:
    """Remove the entire scratch root - call on server startup to clear
    orphans left by a crash mid-ephemeral-meeting."""
    shutil.rmtree(scratch_root(), ignore_errors=True)
    _EPHEMERAL_IDS.clear()
    _EPHEMERAL_EVENT_BUFFERS.clear()
