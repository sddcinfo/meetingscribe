"""Active-meeting marker persistence (crash-recovery).

A small JSON file in tempdir records the meeting ID + start time of
the in-progress meeting. On clean stop the marker is removed. On
startup the server reads the marker to detect an interrupted
recording - the UI then prompts the user to resume or discard.

PR2: the path now resolves under ``tempfile.gettempdir()`` so two
meeting-scribe instances on the same host (production main + dev
sidecar) honor their own ``TMPDIR`` and don't trample each other's
crash-recovery state. Pre-PR2 this was hardcoded to
``/tmp/meeting-scribe-active.json`` - both instances would write
to the same file, breaking the second one's interrupt detection.
"""

from __future__ import annotations

import tempfile
import time
from pathlib import Path

_ACTIVE_MEETING_FILE = Path(tempfile.gettempdir()) / "meeting-scribe-active.json"


def _persist_active_meeting(meeting_id: str) -> None:
    """Write current meeting ID to disk for crash recovery."""
    import json as _json

    _ACTIVE_MEETING_FILE.write_text(
        _json.dumps({"meeting_id": meeting_id, "start_time": time.time()}) + "\n"
    )


def _clear_active_meeting() -> None:
    """Remove the active meeting marker on clean stop."""
    _ACTIVE_MEETING_FILE.unlink(missing_ok=True)


def _get_interrupted_meeting() -> str | None:
    """Check if a meeting was active when the server last crashed."""
    import json as _json

    if not _ACTIVE_MEETING_FILE.exists():
        return None
    try:
        data = _json.loads(_ACTIVE_MEETING_FILE.read_text())
        return data.get("meeting_id")
    except Exception:
        return None
