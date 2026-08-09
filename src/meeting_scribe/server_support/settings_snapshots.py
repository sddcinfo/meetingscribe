"""Route-bundle snapshots (extracted from settings_store.py).

Imports settings_file + _load_settings_override from settings_store, which
re-exports these functions at its module bottom (avoids an import cycle).
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path

from meeting_scribe.server_support.settings_store import (
    ROUTE_BUNDLE_KEYS,
    ROUTE_SNAPSHOT_RETENTION,
    _load_settings_override,
    settings_file,
)

logger = logging.getLogger("meeting_scribe.server_support.settings_store")


def _route_snapshots_dir() -> Path:
    """Per-instance directory of route-bundle snapshots, sibling of settings.json.

    Resolved off ``settings_file()`` so monkeypatching
    ``SETTINGS_OVERRIDE_FILE`` to a tmp dir automatically isolates the
    snapshot history too - and a dev sidecar with its own
    ``XDG_CONFIG_HOME`` keeps its snapshots off main's.
    """
    return settings_file().parent / "route-snapshots"


def _new_snapshot_id() -> str:
    """Time-prefixed id so a directory listing already sorts oldest → newest.

    Nanoseconds (not milliseconds) so a tight loop of snapshots - common
    in tests and in operator-driven recovery flows that rapid-fire - keeps
    each id strictly increasing. The 4-byte random suffix protects against
    the (vanishingly rare) ns-collision and makes ids unguessable.
    """
    import secrets

    return f"{time.time_ns():019d}-{secrets.token_hex(4)}"


def snapshot_route_bundle(reason: str) -> str:
    """Persist the current audio-route tuple to disk, returning the snapshot id.

    Captures only the keys in :data:`ROUTE_BUNDLE_KEYS`; other settings
    are not snapshotted. The bundle is written atomically (``.tmp`` then
    ``replace``). After write, the snapshots directory is pruned to the
    last :data:`ROUTE_SNAPSHOT_RETENTION` bundles.
    """
    import json as _json

    snapshots_dir = _route_snapshots_dir()
    snapshots_dir.mkdir(parents=True, exist_ok=True)

    settings = _load_settings_override()
    route = {key: settings.get(key) for key in ROUTE_BUNDLE_KEYS}

    snapshot_id = _new_snapshot_id()
    payload = {
        "id": snapshot_id,
        "reason": reason,
        "route": route,
    }
    target = snapshots_dir / f"{snapshot_id}.json"
    tmp = target.with_suffix(target.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(_json.dumps(payload, indent=2, sort_keys=True) + "\n")
    tmp.replace(target)

    _prune_route_snapshots(snapshots_dir)
    return snapshot_id


def _prune_route_snapshots(snapshots_dir: Path) -> None:
    """Keep the newest ROUTE_SNAPSHOT_RETENTION snapshots; delete the rest."""
    try:
        bundles = sorted(snapshots_dir.glob("*.json"))
    except OSError:
        return
    excess = bundles[: max(0, len(bundles) - ROUTE_SNAPSHOT_RETENTION)]
    for old in excess:
        try:
            old.unlink()
        except OSError:
            logger.warning("settings_store: could not prune snapshot %s", old)


def list_route_snapshots() -> list[dict]:
    """Return all snapshots in this instance's snapshot dir, newest first.

    Each entry is the parsed JSON payload (``id``, ``reason``, ``route``);
    unparseable bundles are skipped with a warning.
    """
    import json as _json

    snapshots_dir = _route_snapshots_dir()
    if not snapshots_dir.is_dir():
        return []
    out: list[dict] = []
    for path in sorted(snapshots_dir.glob("*.json"), reverse=True):
        try:
            data = _json.loads(path.read_text())
        except OSError, _json.JSONDecodeError:
            logger.warning("settings_store: skipping unreadable snapshot %s", path)
            continue
        if isinstance(data, dict):
            out.append(data)
    return out


def latest_route_snapshot() -> dict | None:
    """Most recent snapshot for this instance, or None if the dir is empty."""
    bundles = list_route_snapshots()
    return bundles[0] if bundles else None


def get_route_snapshot(snapshot_id: str) -> dict | None:
    """Look up a snapshot by id; returns None if it doesn't exist or is corrupt."""
    import json as _json

    target = _route_snapshots_dir() / f"{snapshot_id}.json"
    if not target.is_file():
        return None
    try:
        data = _json.loads(target.read_text())
    except OSError, _json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None
