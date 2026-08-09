"""Persistent admin notifications surfaced via the ``.meeting-banner`` SPA component.

Producers (``audio_routing.reconcile_audio_routing`` is the first one) call
:func:`put_notification` whenever they encounter a condition the operator
should see - a stale-mic auto-rebind, an ambiguous device fingerprint, a
transient-disconnect that left the mic unresolved, a capture process that
refused to start. Entries are keyed by ``kind`` so a producer can be called
repeatedly without spamming the UI: the latest payload for each ``kind``
replaces the prior un-dismissed row.

The admin SPA polls ``/api/status`` for the ``admin_notifications`` field
and renders each entry into the existing ``.meeting-banner`` element. The
``POST /api/admin/notifications/{kind}/dismiss`` endpoint flips the row's
``dismissed_at`` so subsequent ``/api/status`` polls hide it (the row stays
in storage so the dismissed state survives a reload).

Persistence lives in the regular settings.json blob under
``SETTINGS_KEY``; ``state.pending_admin_notifications`` mirrors the
persisted view for in-process readers. The two are kept in sync via this
module - no direct mutation outside.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from meeting_scribe.runtime import state
from meeting_scribe.server_support.settings_store import (
    _load_settings_override,
    _save_settings_override,
)

logger = logging.getLogger(__name__)


SETTINGS_KEY = "admin_notifications"


# Required fields per notification kind. ``put_notification`` rejects
# (with a logged warning + no write) any call whose required fields
# are missing - that prevents the "(unknown) → (unknown)" banner the
# SPA showed on 2026-05-15 after a settings.json that contained a
# stub mic_rebound row (just ``kind`` + ``dismissed_at``, no
# ``mic_from``/``mic_to``). ``active_notifications`` ALSO filters
# stub rows from disk-loaded state as defense-in-depth so
# pre-existing degenerate rows don't keep flashing until the next
# producer run.
#
# Kinds not listed here are free-form (no required fields) - used by
# the speakerphone notification family that surfaces ad-hoc payload
# from the canonical handlers' rejection responses.
_REQUIRED_FIELDS_BY_KIND: dict[str, tuple[str, ...]] = {
    "mic_rebound": ("mic_from", "mic_to"),
    "mic_migrated": ("mic_to",),
    "mic_unresolved": ("mic_node",),
    "mic_ambiguous": ("candidates",),
    "mic_capture_failed": ("detail",),
    "audio_route_runtime_overridden": ("snapshot_id", "muted_field"),
    "bt_sink_suggestion": ("mac", "sink_node"),
}


def _row_has_required_fields(row: dict[str, Any]) -> bool:
    """True if the row's ``kind`` is free-form OR all required fields are non-empty."""
    kind = row.get("kind")
    required = _REQUIRED_FIELDS_BY_KIND.get(kind) if isinstance(kind, str) else None
    if not required:
        return True
    return all(row.get(field) for field in required)


def _read_persisted() -> dict[str, dict[str, Any]]:
    raw = _load_settings_override().get(SETTINGS_KEY) or {}
    if not isinstance(raw, dict):
        return {}
    # Filter to dict entries; tolerate hand-edits without crashing.
    return {k: v for k, v in raw.items() if isinstance(v, dict)}


def _write_persisted(entries: dict[str, dict[str, Any]]) -> None:
    _save_settings_override({SETTINGS_KEY: entries})


def load_into_state() -> None:
    """Mirror persisted notifications onto ``state.pending_admin_notifications``.

    Called once during lifespan boot so the in-process view matches what's
    on disk before any producer runs.
    """
    state.pending_admin_notifications = _read_persisted()


def put_notification(kind: str, **fields: Any) -> None:
    """Upsert a notification keyed on ``kind``.

    Idempotent: replaces any prior un-dismissed entry for the same ``kind``.
    Always resets ``dismissed_at`` to ``None`` so a recurrence after dismiss
    re-surfaces the banner. Producers pass arbitrary keyword fields
    (``from`` / ``to`` / ``candidates`` / ``detail`` / etc.) - the
    front-end renderer reads them by ``kind`` and ignores unknown fields.

    Defensive: kinds in ``_REQUIRED_FIELDS_BY_KIND`` must have ALL of
    their required fields non-empty in ``fields`` or the call is
    rejected with a logged warning + no write. This prevents the SPA
    from rendering a stub row like "Microphone auto-rebound - (unknown)
    → (unknown)" when a producer forgot a parameter.
    """
    candidate_row = {
        "kind": kind,
        "created_at": time.time(),
        "dismissed_at": None,
        **fields,
    }
    if not _row_has_required_fields(candidate_row):
        required = _REQUIRED_FIELDS_BY_KIND.get(kind, ())
        missing = [f for f in required if not candidate_row.get(f)]
        logger.warning(
            "admin_notifications: rejecting put kind=%s - missing required fields: %s "
            "(call had: %s)",
            kind,
            missing,
            list(fields),
        )
        return

    entries = _read_persisted()
    entries[kind] = candidate_row
    _write_persisted(entries)
    state.pending_admin_notifications = entries
    logger.info("admin_notifications: put kind=%s fields=%s", kind, list(fields))


def dismiss_if_present(kind: str) -> bool:
    """Mark the entry for ``kind`` dismissed if it exists and isn't already dismissed.

    Returns True when an entry transitioned to dismissed; False when there
    was nothing to dismiss. Called from producer success paths to clear
    stale failure-state notifications on recovery, and from the dismiss
    HTTP endpoint when the operator clicks the banner button.
    """
    entries = _read_persisted()
    entry = entries.get(kind)
    if entry is None or entry.get("dismissed_at") is not None:
        return False
    entry["dismissed_at"] = time.time()
    _write_persisted(entries)
    state.pending_admin_notifications = entries
    logger.info("admin_notifications: dismissed kind=%s", kind)
    return True


def active_notifications() -> list[dict[str, Any]]:
    """Return un-dismissed entries that have all their required fields, newest first.

    Used by ``/api/status`` to populate the ``admin_notifications`` field.
    Reads from in-memory state (which load_into_state primes at boot and
    put/dismiss keeps current); a settings.json hand-edit between polls
    won't show up until the next put/dismiss, which is acceptable.

    Defensive filter: rows that pass the dismissal check but are
    missing kind-required fields are still skipped (defense-in-depth
    against rows already on disk before ``put_notification`` started
    rejecting them - see :data:`_REQUIRED_FIELDS_BY_KIND`).
    """
    entries = state.pending_admin_notifications or {}
    active = [
        e for e in entries.values() if e.get("dismissed_at") is None and _row_has_required_fields(e)
    ]
    active.sort(key=lambda e: e.get("created_at", 0.0), reverse=True)
    return active
