"""Persisted glasses + ring battery telemetry: the sidecar writes, the server reads.

The display sidecar (a separate process, ``sovereignsight_hub``) and the
meeting-scribe server share nothing but this file, the same convention as
``lens_store.py`` (kept free of any ``meeting_scribe`` import: the sidecar
treats the server as an external service). The file lives beside the A2DP
connector's own status record (``meeting_scribe.glasses_display.
_glasses_audio_status_path``), under the SAME runtime subdir, so the two
records sit side by side.

The file PERSISTS after the sidecar stops (never unlinked on shutdown): a
doctor run between meetings still reports the last-seen battery level. The
tmpfs runtime dir clears it on reboot, so nothing durable is written.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from pathlib import Path

logger = logging.getLogger(__name__)

# Same runtime subdir as meeting_scribe.glasses_display's A2DP connector
# status file (see module docstring), sibling filename for this record.
_RUNTIME_SUBDIR = "meeting-scribe-glasses"
_STATUS_FILE = "sidecar-battery.json"

# A reading is FRESH within this window past its drain-time ts; older is still
# shown (last-seen), never treated as unavailable, per describe_device.
FRESHNESS_WINDOW_S = 60.0


def status_path() -> Path:
    """Runtime path for the battery status record.

    Mirrors ``glasses_display._glasses_audio_status_path``: prefers
    ``$XDG_RUNTIME_DIR`` (set for every ``systemctl --user`` service), falls
    back to ``/run/user/<uid>``, then the system temp dir for a manual/dev run
    with neither.
    """
    base = os.environ.get("XDG_RUNTIME_DIR")
    if base:
        root = Path(base)
    else:
        candidate = Path(f"/run/user/{os.getuid()}")
        root = candidate if candidate.is_dir() else Path(tempfile.gettempdir())
    return root / _RUNTIME_SUBDIR / _STATUS_FILE


def read_status() -> dict | None:
    """Load the persisted battery record, or None when absent/unreadable/corrupt."""
    try:
        loaded = json.loads(status_path().read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    return loaded if isinstance(loaded, dict) else None


def record_battery(
    *,
    glasses_pct: int | None = None,
    ring_pct: int | None = None,
    ring_mac: str | None = None,
    ts: float | None = None,
) -> None:
    """Merge a fresh device reading into the persisted status file (best-effort).

    Only the device(s) passed here are updated; the other device's last-seen
    entry (if any) is preserved untouched, so a glasses-only update never
    erases a still-valid ring reading and vice versa. A ring reading needs both
    ``ring_pct`` and ``ring_mac`` to count (they always decode together - see
    ``battery.BatteryReading``); a no-op when nothing usable is given at all,
    so an incomplete or empty call never even touches the file. Never raises: a
    runtime write failure must not take the polling task down.
    """
    has_glasses = glasses_pct is not None
    has_ring = ring_pct is not None and ring_mac is not None
    if not has_glasses and not has_ring:
        return
    stamp = time.time() if ts is None else ts
    try:
        current = read_status() or {}
        if has_glasses:
            current["glasses"] = {"pct": glasses_pct, "ts": stamp}
        if has_ring:
            current["ring"] = {"pct": ring_pct, "mac": ring_mac, "ts": stamp}
        current.setdefault("glasses", None)
        current.setdefault("ring", None)
        path = status_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(current), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        logger.exception("glasses battery status write failed (best-effort, not raised)")


def describe_device(entry: object, *, now: float | None = None) -> dict:
    """Compute the presentation-ready state of one device's status entry.

    Returns ``{"available", "pct", "mac", "stale", "age_s"}``. ``available`` is
    False (every other field None/False) when no reading has ever landed for
    this device. Otherwise ``stale`` marks a reading older than
    :data:`FRESHNESS_WINDOW_S`, which callers render as "last seen Ns ago"
    rather than a live percent; ``pct``/``mac`` are returned either way so a
    stale-but-known value can still be shown.
    """
    if not isinstance(entry, dict):
        return {"available": False, "pct": None, "mac": None, "stale": False, "age_s": None}
    ts = entry.get("ts")
    age_s = None
    stale = False
    if isinstance(ts, (int, float)):
        moment = time.time() if now is None else now
        age_s = max(0.0, moment - ts)
        stale = age_s > FRESHNESS_WINDOW_S
    return {
        "available": True,
        "pct": entry.get("pct"),
        "mac": entry.get("mac"),
        "stale": stale,
        "age_s": age_s,
    }
