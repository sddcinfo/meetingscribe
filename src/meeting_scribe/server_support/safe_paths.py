"""Path validation helpers - prevent directory traversal via meeting_id
or segment_id.

Every route that accepts a ``{meeting_id}`` or ``{segment_id}`` path
parameter passes it through one of these helpers BEFORE touching the
filesystem. Returning ``None`` lets the caller respond with a 400 /
404 instead of letting a crafted ``..`` walk out of the meetings
tree.
"""

from __future__ import annotations

from pathlib import Path

from meeting_scribe.runtime import state


def _safe_meeting_dir(meeting_id: str) -> Path | None:
    """Resolve a meeting directory path, rejecting traversal attacks.

    Goes through the privacy-aware resolver so route-level meeting writes
    (e.g. live speaker edits in ``routes/speaker.py``) land in the scratch
    tree for ephemeral meetings. The character checks below fully exclude
    traversal - ``meeting_id`` is a single path segment - so the resolved
    path is always exactly ``<root>/<meeting_id>`` for the active root.
    """
    if (
        not meeting_id
        or meeting_id in (".", "..")
        or "/" in meeting_id
        or "\\" in meeting_id
        or "\x00" in meeting_id
    ):
        # "." and "\x00" matter specifically: `_safe_meeting_dir(".")` used to
        # resolve to the meetings ROOT, so DELETE /api/meetings/. could have
        # wiped every meeting. meeting_root() also rejects these now; catching
        # its ValueError below keeps a crafted id a clean None (-> 404) rather
        # than a 500 on the ~25 routes that funnel through here.
        return None
    from meeting_scribe.runtime.ephemeral import meeting_root

    try:
        return meeting_root(meeting_id, state.storage._meetings_dir).resolve()
    except ValueError:
        return None


def _safe_segment_path(meeting_id: str, subdir: str, filename: str) -> Path | None:
    """Resolve a file path within a meeting subdirectory, rejecting traversal."""
    meeting_dir = _safe_meeting_dir(meeting_id)
    if not meeting_dir:
        return None
    if ".." in filename or "/" in filename or "\\" in filename:
        return None
    path = (meeting_dir / subdir / filename).resolve()
    if not path.is_relative_to(meeting_dir.resolve()):
        return None
    return path
