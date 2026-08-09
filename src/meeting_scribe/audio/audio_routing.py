"""Audio routing settings + PipeWire device enumeration.

Single source of truth for "which physical audio device feeds ASR"
(``audio_meeting_mic_node``) and "which physical audio device plays
admin TTS" (``audio_admin_tts_sink_node``). The admin UI in
``admin-audio-card.js`` reads + writes these via
``GET / POST /api/admin/audio/*``; the lifespan starts the
:mod:`server_mic` capture and the :mod:`local_sink` listener with
their target nodes pulled from these settings.

Why a routing layer at all
--------------------------
v1 wired the audio fan-out to a single hardcoded path: browser-mic →
``ws/audio_input`` → ASR, plus a guest WebSocket that distributed TTS.
A meeting room with a USB speakerphone (the Dell SP325, the canonical
case) wants the server itself to capture from the device's mic and
play TTS through the device's speaker - no operator browser tab in
the loop. Splitting source / sink configuration out of bt.py and into
this module lets BT, USB, and ALSA devices be selected uniformly from
one UI control.

Pure-function ``parse_pw_dump_devices`` is unit-tested with a fixture;
the IO functions wrap pw-dump + wpctl in async ``run_in_executor``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

logger = logging.getLogger(__name__)


# Settings keys (persisted in ``~/.config/meeting-scribe/settings.json``)


SETTINGS_AUDIO_MEETING_MIC_NODE = "audio_meeting_mic_node"
SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE = "audio_admin_tts_sink_node"
SETTINGS_AUDIO_ROOM_TTS_SINK_NODE = "audio_room_tts_sink_node"
SETTINGS_AUDIO_GLASSES_TTS_SINK_NODE = "audio_glasses_tts_sink_node"
SETTINGS_AUDIO_MEETING_MIC_ACTIVE = "audio_meeting_mic_active"
# Durable identity for the configured mic, used by ``reconcile_audio_routing``
# to auto-rebind when the literal node name drifts (wireplumber's per-instance
# ``.N`` suffix changes on USB reconnect). ``stable_id`` is the
# ``_physical_audio_device_id`` output (``usb:<vid:pid+serial>`` /
# ``bluez:<MAC>`` / ``pci:<addr>``). The ``discriminator`` (port / nick /
# channels / direction) narrows when a single physical device exposes
# multiple sources - see ``resolve_node_for_stable_id``.
SETTINGS_AUDIO_MEETING_MIC_STABLE_ID = "audio_meeting_mic_stable_id"
SETTINGS_AUDIO_MEETING_MIC_DISCRIMINATOR = "audio_meeting_mic_discriminator"
SETTINGS_AUDIO_MEETING_MIC_REBOUND_FROM = "audio_meeting_mic_rebound_from"
SETTINGS_AUDIO_MEETING_MIC_REBOUND_TO = "audio_meeting_mic_rebound_to"
SETTINGS_AUDIO_MEETING_MIC_REBOUND_AT = "audio_meeting_mic_rebound_at"
SETTINGS_AUDIO_MIC_AMBIGUOUS_CANDIDATES = "audio_meeting_mic_ambiguous_candidates"

# Legacy storage key (pre-routing-card era). Read only by the one-shot
# migration in :mod:`meeting_scribe.server_support.settings_store`. The
# canonical value lives at :data:`SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE`;
# the legacy key is dropped after the migration copies its value forward.
LEGACY_SETTINGS_AUDIO_MEETING_SINK_NODE = "audio_meeting_sink_node"


# Capture format defaults - most USB speakerphones expose a 48 kHz mono
# fallback that ``_handle_audio``'s torchaudio
# resampler downsamples to 16 kHz with anti-aliasing. Higher rate +
# better DSP than HFP-mSBC's 16 kHz transparent SCO.
DEFAULT_CAPTURE_RATE = 48000
DEFAULT_CAPTURE_CHANNELS = 1


# Device IO + durable-identity resolution live one layer down in
# ``audio_devices``; re-exported here so existing callers + tests that reference
# ``audio_routing.<fn>`` (and the reconciliation/auto-select code below, which
# calls them by bare name) keep working unchanged.
from meeting_scribe.audio.audio_devices import (  # noqa: F401
    _looks_like_speakerphone,
    _run,
    enumerate_audio_devices,
    fetch_device_volume,
    resolve_node_for_stable_id,
    set_device_volume,
)
from meeting_scribe.audio.audio_pw_parse import (  # noqa: F401
    Ambiguous,
    NotFound,
    Resolved,
    ResolveResult,
    _classify_device,
    _DeviceKind,
    _discriminator_matches,
    _parse_pw_dump_arrays,
    _physical_audio_device_id,
    admin_room_sinks_collide,
    audio_nodes_share_physical_device,
    parse_pw_dump_devices,
    parse_wpctl_defaults,
    parse_wpctl_volume,
)

# ── Zero-touch speakerphone auto-selection ─────────────────────────
#
# A reimaged appliance has no audio route configured (the first-touch
# wizard that used to seed it was removed). The supported USB conference
# speakerphone (the Dell SP325) exposes a combined mic source +
# speaker sink on ONE physical USB device, so when nothing is configured
# yet we pick the speakerphone's source as the meeting mic (+ enable
# server-side capture) and its paired sink as the room TTS speaker. This
# runs at server boot so the box is mic-ready with zero human steps.


async def derive_stable_identity_for_node(node_name: str) -> tuple[str, dict[str, Any] | None]:
    """Look up the live ``(stable_id, discriminator)`` pair for a node name.

    Used by the admin route handler when the operator picks a mic without
    explicitly supplying stable_id / discriminator - we resolve them from
    the live enumeration so persistence is self-consistent without making
    the UI do the work. Returns ``("", None)`` when the node isn't present
    in the current enumeration (the route handler logs a WARN and persists
    only the node name in that case; auto-rebind won't be possible until
    the operator re-saves while the device is connected).

    Stays in this module (not ``audio_devices``) so its bare-name
    ``enumerate_audio_devices`` call resolves to the ``audio_routing`` global
    that the reconciliation tests patch.
    """
    if not node_name:
        return "", None
    devices = await enumerate_audio_devices()
    for entry in devices.get("sources", []) + devices.get("sinks", []):
        if entry.get("node_name") == node_name:
            return entry.get("stable_id") or "", entry.get("discriminator")
    return "", None


async def auto_select_speakerphone_route() -> dict[str, Any]:
    """Auto-configure a detected USB speakerphone as mic + room speaker.

    Idempotent and non-destructive: returns early WITHOUT touching
    settings when a ``mic_node`` is already persisted - an operator-set
    route is never clobbered. Persists through the same
    :func:`validate_routing_payload` path the admin UI/CLI use; the
    caller applies it live via :func:`reconcile_audio_routing`.

    Returns ``{"applied": bool, "reason": str, "mic_node": str | None,
    "room_sink_node": str | None}``.
    """
    from meeting_scribe.server_support.settings_store import (
        _load_settings_override,
        _save_settings_override,
    )

    def _result(applied: bool, reason: str, mic: str = "", sink: str = "") -> dict[str, Any]:
        return {
            "applied": applied,
            "reason": reason,
            "mic_node": mic or None,
            "room_sink_node": sink or None,
        }

    settings = _load_settings_override()
    if (settings.get(SETTINGS_AUDIO_MEETING_MIC_NODE) or "").strip():
        return _result(False, "route_already_configured")

    try:
        devices = await enumerate_audio_devices()
    except Exception:
        logger.exception("auto-select: audio device enumeration failed")
        return _result(False, "enumeration_failed")

    candidates = [s for s in devices.get("sources", []) if _looks_like_speakerphone(s)]
    if not candidates:
        return _result(False, "no_speakerphone_detected")
    # Prefer the system-default source when it's a speakerphone; else the
    # first match (enumeration order is stable per pw-dump).
    mic = next((s for s in candidates if s.get("is_default")), candidates[0])
    mic_node = mic.get("node_name") or ""
    if not mic_node:
        return _result(False, "no_speakerphone_detected")

    # Pair the room TTS speaker with the SAME physical device so the
    # source+sink stay together (room-TTS validation requires this).
    room_sink_node = ""
    for sink in devices.get("sinks", []):
        if audio_nodes_share_physical_device(mic_node, sink.get("node_name")):
            room_sink_node = sink.get("node_name") or ""
            break

    body: dict[str, Any] = {"mic_node": mic_node, "mic_active": True}
    if room_sink_node:
        body["room_sink_node"] = room_sink_node
    updates, error = validate_routing_payload(body)
    if error:
        logger.warning("auto-select: route payload rejected: %s", error)
        return _result(False, f"validation_failed:{error}")

    stable_id, discriminator = await derive_stable_identity_for_node(mic_node)
    updates[SETTINGS_AUDIO_MEETING_MIC_STABLE_ID] = stable_id
    updates[SETTINGS_AUDIO_MEETING_MIC_DISCRIMINATOR] = discriminator

    _save_settings_override(updates)
    logger.info(
        "auto-select: speakerphone route configured - mic_node=%s room_sink=%s stable_id=%s",
        mic_node,
        room_sink_node or "(none)",
        stable_id or "(unresolved)",
    )
    return _result(True, "configured", mic_node, room_sink_node)


def _routing_from_persisted(settings: dict[str, Any]) -> dict[str, Any]:
    """Pure projection of the persisted settings into the routing tuple.

    No runtime override layered. Used by the dry-run evaluator and by
    callers that explicitly want the saved-on-disk view (e.g. operator
    UI showing "what's stored vs what's effective").
    """
    discriminator = settings.get(SETTINGS_AUDIO_MEETING_MIC_DISCRIMINATOR)
    if not isinstance(discriminator, dict):
        discriminator = None
    return {
        "mic_node": settings.get(SETTINGS_AUDIO_MEETING_MIC_NODE) or "",
        "admin_sink_node": settings.get(SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE) or "",
        "room_sink_node": settings.get(SETTINGS_AUDIO_ROOM_TTS_SINK_NODE) or "",
        "mic_active": bool(settings.get(SETTINGS_AUDIO_MEETING_MIC_ACTIVE, False)),
        "mic_stable_id": settings.get(SETTINGS_AUDIO_MEETING_MIC_STABLE_ID) or "",
        "mic_discriminator": discriminator,
    }


# Names in the routing-tuple shape (return value of ``get_routing_settings``)
# that the runtime-override layer is allowed to mask. Mirroring the
# settings.json keys would be confusing here - the override speaks the
# UI's vocabulary, not the storage layer's.
_OVERRIDABLE_ROUTING_KEYS: frozenset[str] = frozenset(
    {"mic_node", "admin_sink_node", "room_sink_node", "mic_active"}
)


def get_routing_settings(settings: dict[str, Any]) -> dict[str, Any]:
    """Read the persisted routing config, normalized + with defaults filled,
    then layer ``state.audio_route_runtime_override`` on top.

    The override is set by :func:`reconcile_audio_routing` when a
    misconfigured route would cause a dual-render echo on boot - instead
    of silently mutating ``settings.json`` (which would lose the
    operator's saved choice), the live audio subsystem reads the masked
    value and the persisted file remains authoritative. Operators
    inspect the override via ``meeting-scribe audio route override-status``
    and clear it via a successful PATCH or ``audio route restore``.

    Pure with respect to the inputs: takes a settings dict so callers
    don't have to thread file IO through their tests, and reads the
    override off ``runtime.state``. Does not write anything.
    """
    from meeting_scribe.runtime import state as _state

    base = _routing_from_persisted(settings)
    override = getattr(_state, "audio_route_runtime_override", None)
    if isinstance(override, dict):
        for key, value in override.items():
            if key in _OVERRIDABLE_ROUTING_KEYS:
                base[key] = value
    return base


def validate_routing_payload(
    body: dict[str, Any],
) -> tuple[dict[str, Any], str | None]:
    """Validate a routing-config payload coming from the setup wizard or
    the admin POST route.

    Returns ``(updates, error_message)`` - exactly one of which is
    non-empty. ``updates`` is the settings.json patch keyed by the
    canonical SETTINGS_AUDIO_* keys; ``error_message`` is a short
    human-readable string ready to embed in a 400 response.

    Accepts any subset of ``{mic_node, admin_sink_node, room_sink_node,
    mic_active}``. Strings are normalized: empty string clears, ``None``
    is treated as empty. The companion ``validate_room_tts_route``
    check happens in the route handler since it needs the merged
    "current settings + this patch" view.
    """
    updates: dict[str, Any] = {}
    if "mic_node" in body:
        v = body.get("mic_node")
        if v is not None and not isinstance(v, str):
            return {}, "mic_node must be string or null"
        updates[SETTINGS_AUDIO_MEETING_MIC_NODE] = (v or "").strip()
    if "admin_sink_node" in body:
        v = body.get("admin_sink_node")
        if v is not None and not isinstance(v, str):
            return {}, "admin_sink_node must be string or null"
        updates[SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE] = (v or "").strip()
    if "room_sink_node" in body:
        v = body.get("room_sink_node")
        if v is not None and not isinstance(v, str):
            return {}, "room_sink_node must be string or null"
        updates[SETTINGS_AUDIO_ROOM_TTS_SINK_NODE] = (v or "").strip()
    if "mic_active" in body:
        v = body.get("mic_active")
        if not isinstance(v, bool):
            return {}, "mic_active must be boolean"
        updates[SETTINGS_AUDIO_MEETING_MIC_ACTIVE] = v
    if "mic_stable_id" in body:
        v = body.get("mic_stable_id")
        if v is not None and not isinstance(v, str):
            return {}, "mic_stable_id must be string or null"
        updates[SETTINGS_AUDIO_MEETING_MIC_STABLE_ID] = (v or "").strip()
    if "mic_discriminator" in body:
        v = body.get("mic_discriminator")
        if v is not None and not isinstance(v, dict):
            return {}, "mic_discriminator must be object or null"
        updates[SETTINGS_AUDIO_MEETING_MIC_DISCRIMINATOR] = v
    return updates, None


def _clear_audio_route_failure_state() -> None:
    """Flip the route status back to ``"ok"`` and dismiss stale failure notices.

    Called by both success paths in :func:`_reconcile_mic_with_stable_id`.
    Without this, a device that recovers leaves
    ``audio_route_status`` latched on ``"ambiguous"`` / ``"unresolved"`` /
    ``"capture_failed"`` and Phase 5 meeting-start preflight blocks the
    meeting forever. Calling this on every successful reconcile is cheap:
    if nothing was latched, the dismiss helpers no-op.
    """
    from meeting_scribe.runtime import state as _state
    from meeting_scribe.server_support import admin_notifications
    from meeting_scribe.server_support.settings_store import (
        _load_settings_override,
        _save_settings_override,
    )

    _state.audio_route_status = "ok"
    # Drop the ambiguous-candidates row if present.
    if SETTINGS_AUDIO_MIC_AMBIGUOUS_CANDIDATES in _load_settings_override():
        _save_settings_override({SETTINGS_AUDIO_MIC_AMBIGUOUS_CANDIDATES: None})
    admin_notifications.dismiss_if_present("mic_ambiguous")
    admin_notifications.dismiss_if_present("mic_unresolved")
    admin_notifications.dismiss_if_present("mic_capture_failed")


async def _verify_server_mic_started(*, timeout_s: float = 2.0) -> bool:
    """Poll ``state.server_mic_active`` for up to ``timeout_s`` seconds.

    ``ServerMicCapture.start()`` flips the flag synchronously today, but
    the reader task can die immediately after (bad node name, kernel mic
    busy, etc.). A brief poll catches the case where reconcile_server_mic
    "succeeded" by API but the capture is already dead.
    """
    from meeting_scribe.runtime import state as _state

    deadline = asyncio.get_event_loop().time() + timeout_s
    while True:
        if _state.server_mic_active:
            return True
        if asyncio.get_event_loop().time() >= deadline:
            return False
        await asyncio.sleep(0.1)


async def _reconcile_mic_with_stable_id(
    *,
    mic_node: str,
    mic_active: bool,
    mic_stable_id: str,
    mic_discriminator: dict[str, Any] | None,
    reconcile_server_mic_fn: Any,
) -> dict[str, Any]:
    """Resolve the persisted mic binding against the live PipeWire enumeration
    and apply the appropriate routing path. Returns the ``result["mic"]``
    sub-dict described in :func:`reconcile_audio_routing`.

    Split out into its own function so the route handler and meeting-start
    preflight can call it without duplicating the path logic, and so the
    unit-test fixtures can drive it without spawning pw-dump.
    """
    from meeting_scribe.runtime import state as _state
    from meeting_scribe.server_support import admin_notifications
    from meeting_scribe.server_support.settings_store import _save_settings_override

    # mic_active=False shortcuts everything - the operator deliberately
    # disabled the server-side mic. Push the disabled state through and
    # clear any stale failure status.
    if not mic_active or not mic_node:
        try:
            await reconcile_server_mic_fn(mic_node=mic_node, mic_active=mic_active)
        except Exception:
            logger.exception("audio_routing: server-mic reconcile (disabled path) failed")
        _clear_audio_route_failure_state()
        return {"ok": True, "error_message": None, "status": "ok"}

    devices = await enumerate_audio_devices()
    sources = devices.get("sources", [])
    present_node_names = {s.get("node_name") for s in sources}

    if mic_node in present_node_names:
        # ── Path A: node still present. Verify identity hasn't drifted.
        live_entry = next((s for s in sources if s.get("node_name") == mic_node), None)
        live_stable = (live_entry or {}).get("stable_id") or ""
        live_disc = (live_entry or {}).get("discriminator")
        identity_ok = True
        if mic_stable_id and live_stable and mic_stable_id != live_stable:
            identity_ok = False
        if mic_discriminator and not _discriminator_matches(mic_discriminator, live_disc):
            identity_ok = False
        if identity_ok:
            try:
                await reconcile_server_mic_fn(mic_node=mic_node, mic_active=True)
            except Exception as exc:
                logger.exception(
                    "audio_routing: path A - server-mic reconcile raised for node=%s",
                    mic_node,
                )
                return _capture_failed_path(
                    detail=f"{exc!s}", admin_notifications=admin_notifications
                )
            if not await _verify_server_mic_started():
                logger.error(
                    "audio_routing: path A - capture process did not start for node=%s",
                    mic_node,
                )
                return _capture_failed_path(
                    detail="server_mic_active did not flip to True within 2s",
                    admin_notifications=admin_notifications,
                )
            _clear_audio_route_failure_state()
            return {"ok": True, "error_message": None, "status": "ok"}
        # Identity drift - fall through to resolver as if node was missing.
        logger.warning(
            "audio_routing: path A - node %s present but identity drifted "
            "(persisted stable_id=%s discriminator=%s, live stable_id=%s discriminator=%s); "
            "falling through to resolver",
            mic_node,
            mic_stable_id,
            mic_discriminator,
            live_stable,
            live_disc,
        )

    # ── Resolver: stable_id-driven rebind / ambiguous / not_found
    if not mic_stable_id:
        # Legacy persisted binding with no stable_id - the node is gone and we
        # can't auto-rebind it. But if a DIFFERENT supported speakerphone is
        # present, the device was swapped: migrate to it rather than dead-ending.
        migrated = await _attempt_removed_device_migration(
            sources=sources,
            persisted_mic_node=mic_node,
            persisted_stable_id="",
            reconcile_server_mic_fn=reconcile_server_mic_fn,
            admin_notifications=admin_notifications,
        )
        if migrated is not None:
            return migrated
        # No replacement present - same as NotFound, just a different detail.
        _state.audio_route_status = "unresolved"
        admin_notifications.put_notification(
            "mic_unresolved",
            mic_node=mic_node,
            detail=(
                "Configured mic node is not currently present and no stable identity "
                "is stored - re-save the mic selection while the device is connected."
            ),
        )
        logger.warning(
            "audio_routing: mic node %s not present; no stable_id stored - "
            "no auto-rebind possible until operator re-saves",
            mic_node,
        )
        return {
            "ok": False,
            "error_message": "mic node missing (legacy binding)",
            "status": "unresolved",
        }

    resolved = resolve_node_for_stable_id(mic_stable_id, mic_discriminator, sources)

    if isinstance(resolved, Resolved):
        # ── Path B: rebound. Update persisted mic_node, keep identity.
        rebound_to = resolved.node_name
        rebound_from = mic_node
        # No-op detection: the stable-id resolver returned the same
        # node we already had pinned. Nothing actually changed for the
        # operator - wireplumber refreshed, our `.N` suffix happened to
        # match, capture stayed up the whole time. Surfacing this as a
        # banner notification is a UX wart: the operator sees
        # "Microphone auto-rebound - X → X" and has no idea why they
        # were just told their mic moved. Skip the notification + the
        # persisted "rebind happened" trio for the no-op case; still
        # run the reconcile to be sure the server-mic process is alive.
        # ALSO actively dismiss any stale mic_rebound row whose
        # from == to so existing bad notifications fade on the next
        # /api/status tick after this fix ships.
        if rebound_from == rebound_to:
            admin_notifications.dismiss_if_present("mic_rebound")
            try:
                await reconcile_server_mic_fn(mic_node=rebound_to, mic_active=True)
            except Exception as exc:
                logger.exception(
                    "audio_routing: path B (no-op) - server-mic reconcile raised at %s",
                    rebound_to,
                )
                return _capture_failed_path(
                    detail=f"{exc!s}",
                    admin_notifications=admin_notifications,
                )
            _state.audio_route_status = "ok"
            return {
                "ok": True,
                "error_message": None,
                "mic_node": rebound_to,
                "status": "ok",
            }
        _save_settings_override(
            {
                SETTINGS_AUDIO_MEETING_MIC_NODE: rebound_to,
                SETTINGS_AUDIO_MEETING_MIC_REBOUND_FROM: rebound_from,
                SETTINGS_AUDIO_MEETING_MIC_REBOUND_TO: rebound_to,
                SETTINGS_AUDIO_MEETING_MIC_REBOUND_AT: time.time(),
            }
        )
        admin_notifications.put_notification(
            "mic_rebound",
            mic_from=rebound_from,
            mic_to=rebound_to,
            stable_id=mic_stable_id,
        )
        logger.info(
            "audio_routing: auto-rebound mic %s → %s (stable_id=%s)",
            rebound_from,
            rebound_to,
            mic_stable_id,
        )
        try:
            await reconcile_server_mic_fn(mic_node=rebound_to, mic_active=True)
        except Exception as exc:
            logger.exception(
                "audio_routing: path B - server-mic reconcile raised after rebind to %s",
                rebound_to,
            )
            return _capture_failed_path(
                detail=f"{exc!s}",
                admin_notifications=admin_notifications,
            )
        if not await _verify_server_mic_started():
            logger.error(
                "audio_routing: path B - capture process did not start after rebind to %s",
                rebound_to,
            )
            return _capture_failed_path(
                detail="server_mic_active did not flip to True within 2s after rebind",
                admin_notifications=admin_notifications,
            )
        # Clear stale failure notifications (the new rebound notice is the
        # only one that should remain visible) - call AFTER put_notification
        # so we don't accidentally dismiss the row we just persisted.
        _state.audio_route_status = "ok"
        admin_notifications.dismiss_if_present("mic_ambiguous")
        admin_notifications.dismiss_if_present("mic_unresolved")
        admin_notifications.dismiss_if_present("mic_capture_failed")
        return {
            "ok": True,
            "error_message": None,
            "status": "rebound",
            "rebound_from": rebound_from,
            "rebound_to": rebound_to,
        }

    if isinstance(resolved, Ambiguous):
        # ── Path C: keep persisted, surface candidates.
        _state.audio_route_status = "ambiguous"
        _save_settings_override({SETTINGS_AUDIO_MIC_AMBIGUOUS_CANDIDATES: resolved.candidates})
        admin_notifications.put_notification(
            "mic_ambiguous",
            stable_id=mic_stable_id,
            candidates=resolved.candidates,
            detail=(
                "Multiple sources match the configured device identity - open the "
                "audio route admin page to pick the intended source."
            ),
        )
        logger.error(
            "audio_routing: mic stable_id=%s matches %d sources; need operator pick",
            mic_stable_id,
            len(resolved.candidates),
        )
        return {
            "ok": False,
            "error_message": "ambiguous mic identity (multiple matching sources)",
            "status": "ambiguous",
            "candidates": resolved.candidates,
        }

    # ── Path D: NotFound. Either a transient disconnect of the configured
    # device, or it was removed and a different speakerphone took its place.
    # Try a removed-device migration first; only treat as transient if no other
    # supported speakerphone is present (so the binding restores on reconnect).
    migrated = await _attempt_removed_device_migration(
        sources=sources,
        persisted_mic_node=mic_node,
        persisted_stable_id=mic_stable_id,
        reconcile_server_mic_fn=reconcile_server_mic_fn,
        admin_notifications=admin_notifications,
    )
    if migrated is not None:
        return migrated

    _state.audio_route_status = "unresolved"
    admin_notifications.put_notification(
        "mic_unresolved",
        mic_node=mic_node,
        stable_id=mic_stable_id,
        detail=(
            "Configured mic is not currently connected. The binding will be "
            "restored automatically when the device reappears."
        ),
    )
    logger.warning(
        "audio_routing: mic stable_id=%s not present in current enumeration (last node=%s)",
        mic_stable_id,
        mic_node,
    )
    return {
        "ok": False,
        "error_message": "mic device not currently connected",
        "status": "unresolved",
    }


def _capture_failed_path(*, detail: str, admin_notifications: Any = None) -> dict[str, Any]:
    """Build the path-E result + notification. Shared by the two callers
    in :func:`_reconcile_mic_with_stable_id` so the failure-state shape
    cannot drift. ``admin_notifications`` is passed in to keep the
    caller-side imports tight; falls back to a local import for unit
    tests that exercise this helper directly."""
    from meeting_scribe.runtime import state as _state

    if admin_notifications is None:
        from meeting_scribe.server_support import admin_notifications as _an

        admin_notifications = _an

    _state.audio_route_status = "capture_failed"
    admin_notifications.put_notification(
        "mic_capture_failed",
        detail=detail,
    )
    return {
        "ok": False,
        "error_message": f"mic capture failed to start: {detail}",
        "status": "capture_failed",
        "detail": detail,
    }


async def _attempt_removed_device_migration(
    *,
    sources: list[dict[str, Any]],
    persisted_mic_node: str,
    persisted_stable_id: str,
    reconcile_server_mic_fn: Any,
    admin_notifications: Any,
) -> dict[str, Any] | None:
    """Re-seed the route when the configured mic was REMOVED and a different
    supported speakerphone is now present.

    The stable-id rebind path only re-binds the SAME physical device, so a
    persisted node whose identity no longer resolves to any live source stays
    ``unresolved`` forever - the present SP325 is never promoted. That is exactly
    the state left behind when a Poly/legacy device is unplugged (or removed from
    the catalog in WS6) and the SP325 is plugged in instead.

    This runs only from the unresolved exits of
    :func:`_reconcile_mic_with_stable_id` (the persisted device is already known
    absent). If a present speakerphone source carries a stable_id that differs
    from the persisted one, the device was physically swapped: clear the stale
    mic route, re-run :func:`auto_select_speakerphone_route` to seed the present
    device, and bring its capture up. Returns the migrated mic-result, or None
    when no present speakerphone qualifies, so the caller falls through to the
    transient-disconnect ``unresolved`` path that rebinds when the original
    device returns.
    """
    from meeting_scribe.runtime import state as _state
    from meeting_scribe.server_support.settings_store import _save_settings_override

    fresh = [
        s
        for s in sources
        if _looks_like_speakerphone(s)
        and (s.get("stable_id") or "")
        and (s.get("stable_id") or "") != persisted_stable_id
    ]
    if not fresh:
        return None

    # Drop the stale mic identity + its paired room sink so auto-select re-seeds
    # from the present device (it returns early while a mic_node is still set).
    _save_settings_override(
        {
            SETTINGS_AUDIO_MEETING_MIC_NODE: "",
            SETTINGS_AUDIO_MEETING_MIC_STABLE_ID: "",
            SETTINGS_AUDIO_MEETING_MIC_DISCRIMINATOR: None,
            SETTINGS_AUDIO_ROOM_TTS_SINK_NODE: "",
            SETTINGS_AUDIO_MIC_AMBIGUOUS_CANDIDATES: None,
        }
    )
    auto = await auto_select_speakerphone_route()
    new_node = auto.get("mic_node") or ""
    if not auto.get("applied") or not new_node:
        logger.warning(
            "audio_routing: removed-device migration could not seed a replacement "
            "(auto-select reason=%s)",
            auto.get("reason"),
        )
        return None

    try:
        await reconcile_server_mic_fn(mic_node=new_node, mic_active=True)
    except Exception as exc:
        logger.exception(
            "audio_routing: removed-device migration - server-mic reconcile raised at %s",
            new_node,
        )
        return _capture_failed_path(detail=f"{exc!s}", admin_notifications=admin_notifications)
    if not await _verify_server_mic_started():
        return _capture_failed_path(
            detail="server_mic_active did not flip to True within 2s after device migration",
            admin_notifications=admin_notifications,
        )

    _state.audio_route_status = "ok"
    admin_notifications.dismiss_if_present("mic_unresolved")
    admin_notifications.dismiss_if_present("mic_ambiguous")
    admin_notifications.put_notification(
        "mic_migrated",
        mic_from=persisted_mic_node,
        mic_to=new_node,
        detail=(
            "The previously configured microphone was removed; auto-selected the "
            "connected speakerphone."
        ),
    )
    logger.info(
        "audio_routing: removed-device migration %s -> %s (configured speakerphone gone)",
        persisted_mic_node or "(none)",
        new_node,
    )
    return {
        "ok": True,
        "error_message": None,
        "status": "migrated",
        "migrated_from": persisted_mic_node,
        "migrated_to": new_node,
    }


async def evaluate_route_dry_run(candidate: dict[str, Any]) -> dict[str, Any]:
    """What route would the live system end up with if ``candidate`` were persisted?

    Pure with respect to side effects: writes nothing to disk, does not
    reconfigure the live audio subsystem, does not touch
    ``state.audio_route_runtime_override``. Reads ``enumerate_audio_devices()``
    (which spawns ``pw-dump``) for the mic-rebind step - that call is
    read-only.

    The transactional ``/api/admin/audio/route/restore`` endpoint calls
    this with a snapshot's tuple, byte-compares the returned dict to the
    candidate, and only persists when they're identical. Two mutations
    can make the effective route differ from ``candidate``:

      * **Collision self-heal** - if admin & room sinks would dual-render
        (``admin_room_sinks_collide``), ``audio_admin_tts_sink_node``
        is blanked in the returned dict.
      * **Mic-rebind** - if the persisted ``audio_meeting_mic_node`` is
        missing from the live PipeWire enumeration but the stable id
        resolves to exactly one currently-present node, the node name
        is replaced with the live one. Ambiguous / not-found mic
        identities are left as-is so the caller can decide.

    Other reconcile concerns (interpretation buffer wiring, local-sink
    listener registration, capture-process startup) are intentionally
    not modelled - they're not observable in the persisted-route tuple
    and so can't change the byte-compare outcome.

    Keys preserved: every key in ``candidate`` is present in the return
    value (no additions, no deletions). Use this property in tests.
    """
    effective = dict(candidate)

    # ── Step 1: collision self-heal evaluation ────────────────────────
    admin_sink = (effective.get(SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE) or "").strip()
    room_sink = (effective.get(SETTINGS_AUDIO_ROOM_TTS_SINK_NODE) or "").strip()
    admin_lang = effective.get("admin_tts_language") or effective.get("local_sink_language") or "en"
    room_lang = effective.get("room_tts_language") or "all"
    if admin_room_sinks_collide(
        admin_sink=admin_sink,
        room_sink=room_sink,
        admin_lang=admin_lang,
        room_lang=room_lang,
    ):
        effective[SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE] = ""

    # ── Step 2: mic-rebind evaluation ─────────────────────────────────
    # Only relevant when mic_active is on and a node was named. The
    # enumerator call is the one I/O dependency and we keep it scoped
    # to this branch so collision-only callers don't pay for pw-dump.
    mic_active = bool(effective.get(SETTINGS_AUDIO_MEETING_MIC_ACTIVE, False))
    mic_node = (effective.get(SETTINGS_AUDIO_MEETING_MIC_NODE) or "").strip()
    mic_stable_id = (effective.get(SETTINGS_AUDIO_MEETING_MIC_STABLE_ID) or "").strip()
    mic_discriminator = effective.get(SETTINGS_AUDIO_MEETING_MIC_DISCRIMINATOR)
    if not isinstance(mic_discriminator, dict):
        mic_discriminator = None

    if mic_active and mic_node:
        try:
            devices = await enumerate_audio_devices()
        except Exception:
            # Enumeration failed - leave the node as-is; the caller's
            # byte-compare will still hold for the no-rebind case, and
            # the live reconcile will surface the actual capture error
            # later if the device really is gone.
            logger.warning("evaluate_route_dry_run: enumeration failed; skipping mic-rebind step")
            return effective
        sources = devices.get("sources", [])
        present_node_names = {s.get("node_name") for s in sources}
        if mic_node not in present_node_names and mic_stable_id:
            outcome = resolve_node_for_stable_id(mic_stable_id, mic_discriminator, sources)
            if isinstance(outcome, Resolved):
                effective[SETTINGS_AUDIO_MEETING_MIC_NODE] = outcome.node_name

    return effective


async def reconcile_audio_routing() -> dict[str, Any]:
    """Apply the persisted routing config to the live audio subsystem.

    Combines :func:`reconcile_server_mic` + the local-sink listener
    reconcile + interpretation buffer wiring into one helper. Returns
    a structured result so callers can decide whether to surface the
    failure as a 500/503 (route handler) or a soft warning (meeting
    start when no explicit ``audio_config`` was provided).

    Result shape::

        {
            "ok": bool,
            "mic": {"ok": bool, "error_message": str | None},
            "sink": {"ok": bool, "error_message": str | None},
        }
    """
    from meeting_scribe.audio.interpretation_buffer import InterpretationBuffer
    from meeting_scribe.audio.local_sink import (
        ensure_local_sink_listener_registered,
    )
    from meeting_scribe.audio.server_mic import reconcile_server_mic
    from meeting_scribe.runtime import state as _state
    from meeting_scribe.server_support import admin_notifications
    from meeting_scribe.server_support.settings_store import (
        _effective_interpretation_enabled,
        _effective_interpretation_idle_drain_ms,
        _effective_interpretation_pause_flush_ms,
        _load_settings_override,
        snapshot_route_bundle,
    )

    settings = _load_settings_override()

    # Detect a colliding admin/room sink config - same physical device
    # with overlapping language would dual-render. PR1.D's PATCH validator
    # blocks NEW collisions; this background path sees state that's
    # already on disk (legacy installs, hand-edited settings.json, or a
    # collision we accepted with allow_admin_clear=true). Historically
    # we silently rewrote settings.json here, which lost the operator's
    # saved choice and produced the "audio routing got wiped" outage
    # (see plans/rosy-leaping-clover.md). Now: leave the persisted
    # config alone, suppress the offending output via a runtime override
    # in ``_state``, and surface an admin notification so the operator
    # sees what happened and how to resolve it.
    admin_sink_now = (settings.get(SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE) or "").strip()
    room_sink_now = (settings.get(SETTINGS_AUDIO_ROOM_TTS_SINK_NODE) or "").strip()
    admin_lang_now = (
        settings.get("admin_tts_language") or settings.get("local_sink_language") or "en"
    )
    room_lang_now = settings.get("room_tts_language") or "all"
    if admin_room_sinks_collide(
        admin_sink=admin_sink_now,
        room_sink=room_sink_now,
        admin_lang=admin_lang_now,
        room_lang=room_lang_now,
    ):
        snapshot_id = snapshot_route_bundle(reason="reconcile_collision_runtime_override")
        logger.warning(
            "audio_routing: collision detected (admin=%s room=%s admin_lang=%s room_lang=%s); "
            "applying RUNTIME override to mute admin sink (snapshot=%s) - "
            "settings.json left untouched. Run `meeting-scribe audio route restore %s` "
            "to re-apply the prior route once the collision is resolved.",
            admin_sink_now,
            room_sink_now,
            admin_lang_now,
            room_lang_now,
            snapshot_id,
            snapshot_id,
        )
        existing = _state.audio_route_runtime_override or {}
        _state.audio_route_runtime_override = {**existing, "admin_sink_node": ""}
        admin_notifications.put_notification(
            "audio_route_runtime_overridden",
            snapshot_id=snapshot_id,
            reason="admin_room_sinks_collide",
            muted_field="admin_sink_node",
            prior_value=admin_sink_now,
            collision_room_sink=room_sink_now,
            collision_admin_lang=admin_lang_now,
            collision_room_lang=room_lang_now,
            hint=(
                "Admin TTS muted at runtime to stop a dual-render echo. "
                "Either change the room sink/language to clear the collision and "
                "POST the route to clear the override, or run "
                "`meeting-scribe audio route restore` to roll back."
            ),
        )

    selection = get_routing_settings(settings)

    result: dict[str, Any] = {
        "ok": True,
        "mic": {"ok": True, "error_message": None, "status": "ok"},
        "sink": {"ok": True, "error_message": None},
    }

    # ── Stable-identity mic auto-rebind ─────────────────────────
    # Five outcomes, all set ``_state.audio_route_status`` and ``result["mic"]``:
    # path A - node still present, identity matches → reconcile + clear failure state
    # path B - node missing, resolver returns Resolved → rebind + emit notice
    # path C - resolver returns Ambiguous → fail closed, surface candidates
    # path D - resolver returns NotFound → keep persisted, treat as transient
    # path E - routing resolved but capture process refused to start
    mic_result = await _reconcile_mic_with_stable_id(
        mic_node=selection["mic_node"],
        mic_active=selection["mic_active"],
        mic_stable_id=selection["mic_stable_id"],
        mic_discriminator=selection["mic_discriminator"],
        reconcile_server_mic_fn=reconcile_server_mic,
    )
    result["mic"] = mic_result
    if not mic_result["ok"]:
        result["ok"] = False

    try:
        interpretation_enabled = _effective_interpretation_enabled()
        if interpretation_enabled and _state.interpretation_buffer is None:
            _state.interpretation_buffer = InterpretationBuffer(
                pause_flush_ms=_effective_interpretation_pause_flush_ms(),
                idle_drain_ms=_effective_interpretation_idle_drain_ms(),
            )
        elif not interpretation_enabled and _state.interpretation_buffer is not None:
            await _state.interpretation_buffer.set_enabled(False)
            _state.interpretation_buffer = None

        ensure_local_sink_listener_registered()
    except Exception:
        logger.exception("audio_routing: local-sink reconcile failed")
        result["ok"] = False
        result["sink"] = {
            "ok": False,
            "error_message": (
                "Could not switch the speaker routing - check device availability and retry."
            ),
        }

    return result
