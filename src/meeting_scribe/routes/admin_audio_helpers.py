"""Admin-audio route helpers (extracted from admin_audio.py).

Non-route support functions (validation, interpretation payload/apply,
transport counts) used by the @router handlers, which re-export them.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

from fastapi.responses import JSONResponse

from meeting_scribe.audio.audio_routing import (
    SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE,
    SETTINGS_AUDIO_MEETING_MIC_ACTIVE,
    SETTINGS_AUDIO_MEETING_MIC_NODE,
    SETTINGS_AUDIO_ROOM_TTS_SINK_NODE,
    admin_room_sinks_collide,
    audio_nodes_share_physical_device,
)
from meeting_scribe.runtime import state
from meeting_scribe.server_support.settings_store import (
    _effective_interpretation_enabled,
    _effective_interpretation_idle_drain_ms,
    _effective_interpretation_pause_flush_ms,
    _load_settings_override,
)

logger = logging.getLogger("meeting_scribe.routes.admin_audio")


def _bad_request(detail: str, code: int = 400) -> JSONResponse:
    return JSONResponse({"error": detail}, status_code=code)


# Per-operation operator-safe failure text. Full exception (including
# traceback) goes to the structured log; the HTTP response carries the
# stable operation code + a short message so the UI can render a useful
# error without leaking implementation detail.
_ROUTE_ERROR_MESSAGES: dict[str, str] = {
    "reconcile_server_mic": (
        "Could not switch the microphone routing - check device availability and retry."
    ),
    "ensure_local_sink_listener": (
        "Could not switch the speaker routing - check device availability and retry."
    ),
    "reconcile_audio_routing": (
        "Could not apply the audio routing change - check device availability and retry."
    ),
    "interpretation_status": "Could not refresh interpretation status.",
    "apply_interpretation_mute": "Could not change the mute state.",
    "apply_mic_mute": "Could not change the mic mute state.",
    "apply_device_volume": (
        "Could not adjust the device volume - wpctl rejected the change. "
        "Confirm the device is still attached."
    ),
}


def _route_failure(operation: str) -> JSONResponse:
    """Log + return a 500 JSON envelope without leaking exception text."""
    logger.exception("admin_audio %s failed", operation)
    return JSONResponse(
        {
            "error": operation,
            "message": _ROUTE_ERROR_MESSAGES.get(
                operation, "Audio operation failed - check server logs."
            ),
        },
        status_code=500,
    )


def _audio_transport_counts() -> dict[str, dict[str, int]]:
    counts = {
        "room_sink": {"total": 0, "active": 0, "muted": 0},
        "web_browser": {"total": 0, "active": 0, "muted": 0},
        "admin_monitor": {"total": 0, "active": 0, "muted": 0},
        "bt_headset": {"total": 0, "active": 0, "muted": 0},
        "glasses_sink": {"total": 0, "active": 0, "muted": 0},
    }
    for pref in state._audio_out_prefs.values():
        transport = getattr(pref, "transport", "web_browser")
        if transport not in counts:
            counts[transport] = {"total": 0, "active": 0, "muted": 0}
        counts[transport]["total"] += 1
        if getattr(pref, "delivery_mode", "simultaneous") == "drop":
            counts[transport]["muted"] += 1
        else:
            counts[transport]["active"] += 1
    return counts


def _effective_settings_after_updates(
    current: dict[str, Any],
    updates: dict[str, Any],
) -> dict[str, Any]:
    merged = dict(current)
    merged.update(updates)
    return merged


def _validate_room_tts_route(
    *,
    body: dict[str, Any],
    current: dict[str, Any],
    updates: dict[str, Any],
) -> JSONResponse | None:
    """Keep room speaker TTS physically paired with server-side capture.

    The SP325 can cancel its own speaker output from its microphone path, but a
    laptop/browser mic cannot. Requiring the same physical source and sink keeps
    room TTS from feeding back into an unrelated capture device.
    """
    effective = _effective_settings_after_updates(current, updates)
    room_sink = str(effective.get(SETTINGS_AUDIO_ROOM_TTS_SINK_NODE) or "").strip()
    mic_node = str(effective.get(SETTINGS_AUDIO_MEETING_MIC_NODE) or "").strip()
    mic_active = bool(effective.get(SETTINGS_AUDIO_MEETING_MIC_ACTIVE, False))

    if not mic_active or not mic_node:
        if body.get("room_sink_node"):
            return _bad_request("Room TTS requires an active matching server mic.")
        if room_sink:
            updates[SETTINGS_AUDIO_ROOM_TTS_SINK_NODE] = ""
        return None

    if room_sink and not audio_nodes_share_physical_device(mic_node, room_sink):
        if "room_sink_node" in body:
            return _bad_request(
                "Room TTS output must use the same physical device as the server mic."
            )
        updates[SETTINGS_AUDIO_ROOM_TTS_SINK_NODE] = ""
    return None


def _validate_admin_room_collision(
    *,
    body: dict[str, Any],
    current: dict[str, Any],
    updates: dict[str, Any],
) -> JSONResponse | None:
    """Reject (or auto-clear) configurations that would render the same
    language to one physical speaker via two parallel TTS pipelines.

    Background: when ``audio_admin_tts_sink_node`` and
    ``audio_room_tts_sink_node`` resolve to the same speakerphone speaker AND
    the room TTS language covers the admin's target language ("all" or
    equal), both render paths emit the same audio at slight offsets,
    producing the dual-render echo Brad hit on J→E during a 2026-05-11
    live meeting. Admin output via the same shared speaker is always
    redundant in that overlap - room sink already covers it.

    Resolution rule:

    * If the operator explicitly set ``admin_sink_node`` in this request
      (and it would create the collision), reject with a 400 so the
      conflict surfaces in the UI rather than getting silently dropped.
    * Otherwise the collision was caused by changing the room sink (or
      room language) underneath an existing admin sink - auto-clear
      ``audio_admin_tts_sink_node`` in the same patch so the user
      doesn't have to chase it.
    """
    effective = _effective_settings_after_updates(current, updates)
    admin_sink = str(effective.get(SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE) or "").strip()
    room_sink = str(effective.get(SETTINGS_AUDIO_ROOM_TTS_SINK_NODE) or "").strip()
    admin_lang = effective.get("admin_tts_language") or effective.get("local_sink_language") or "en"
    room_lang = effective.get("room_tts_language") or "all"

    if not admin_room_sinks_collide(
        admin_sink=admin_sink,
        room_sink=room_sink,
        admin_lang=admin_lang,
        room_lang=room_lang,
    ):
        return None

    if "admin_sink_node" in body:
        return _bad_request(
            "Admin TTS output cannot share the room speaker - they would render the "
            "same language twice and echo. Pick a different physical device "
            "(e.g. a headset), or leave Default sink."
        )
    # Caller changed the room sink / language out from under the admin
    # sink; silently clear the redundant admin route.
    logger.info(
        "admin_audio: auto-clearing admin TTS sink (%s) - collides with room sink (%s) "
        "after caller changed %s",
        admin_sink,
        room_sink,
        sorted(body.keys()),
    )
    updates[SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE] = ""
    return None


def _reconcile_local_sink_or_log() -> bool:
    """Reconcile the local sink listeners; return False on failure.

    The companion to :func:`_interpretation_payload` for callers that
    need a hard signal (route handlers that should return 500 on
    failure). Broadcast paths that call ``_interpretation_payload``
    directly keep swallowing the failure - there's nowhere to surface
    an error on a websocket fan-out.
    """
    try:
        from meeting_scribe.audio.local_sink import ensure_local_sink_listener_registered

        ensure_local_sink_listener_registered()
        return True
    except Exception:
        logger.exception("local-sink reconcile failed")
        return False


def _interpretation_payload() -> dict[str, Any]:
    """Build the interpretation status snapshot.

    Pure payload assembly - no reconcile side-effect. Route handlers
    that mutate routing call :func:`_reconcile_local_sink_or_log` and
    then this helper; broadcast paths emit the snapshot as-is.
    """
    from meeting_scribe.languages import LANGUAGE_REGISTRY
    from meeting_scribe.server_support.settings_store import (
        _effective_tts_voice_mode,
    )

    settings = _load_settings_override()
    language_options = [
        {"code": code, "name": lang.name}
        for code, lang in LANGUAGE_REGISTRY.items()
        if lang.tts_native
    ]
    return {
        "enabled": _effective_interpretation_enabled(),
        "pause_flush_ms": _effective_interpretation_pause_flush_ms(),
        "idle_drain_ms": _effective_interpretation_idle_drain_ms(),
        "admin_tts_language": settings.get(
            "admin_tts_language", settings.get("local_sink_language", "en")
        ),
        "room_tts_language": settings.get("room_tts_language", "all"),
        "local_sink_language": settings.get(
            "admin_tts_language", settings.get("local_sink_language", "en")
        ),
        "local_sink_language_options": language_options,
        # Voice mode is the same value /api/admin/settings exposes; included
        # here so the in-meeting + setup-screen audio cards can render and
        # update it without a second fetch. Listener WS handshakes still
        # read this value at connect time via _effective_tts_voice_mode().
        "tts_voice_mode": _effective_tts_voice_mode(),
        # Single-option list: cloned per-speaker voices retired, studio
        # is the only supported mode.
        "tts_voice_mode_options": [
            {"code": "studio", "name": "Studio (one voice per language)"},
        ],
        "listener_counts": _audio_transport_counts(),
        # Soft input mute is meeting-scoped runtime state - never read
        # from settings.json. Surfaced here so the UI's "Mute mic"
        # button has a single status payload to subscribe to.
        "mic_muted": bool(state.mic_input_muted),
        "room_sink_mode": next(
            (
                getattr(pref, "delivery_mode", "simultaneous")
                for pref in state._audio_out_prefs.values()
                if getattr(pref, "transport", "") == "room_sink"
            ),
            "unregistered",
        ),
    }


def _glasses_payload() -> dict[str, Any]:
    """Build the glasses TTS effective-state snapshot.

    Pure read, like :func:`_interpretation_payload`: settings-store values
    plus the live ``should_enable_glasses_sink()`` check. Persistence and
    the reconcile side-effect live in ``apply_glasses_core`` - this helper
    is shared by that POST's response and the GET route.
    """
    from meeting_scribe.audio.audio_routing import SETTINGS_AUDIO_GLASSES_TTS_SINK_NODE
    from meeting_scribe.audio.local_sink import (
        SETTINGS_GLASSES_TTS_ENABLED,
        SETTINGS_GLASSES_TTS_LANGUAGE,
        should_enable_glasses_sink,
    )
    from meeting_scribe.glasses_display import SETTINGS_GLASSES_DISPLAY_ENABLED

    settings = _load_settings_override()
    return {
        "ok": True,
        "enabled": bool(settings.get(SETTINGS_GLASSES_TTS_ENABLED, False)),
        "sink_node": str(settings.get(SETTINGS_AUDIO_GLASSES_TTS_SINK_NODE, "") or ""),
        "language": str(settings.get(SETTINGS_GLASSES_TTS_LANGUAGE, "en") or "en"),
        "listener_active": bool(should_enable_glasses_sink()),
        "display_enabled": bool(settings.get(SETTINGS_GLASSES_DISPLAY_ENABLED, False)),
    }


async def _bt_glasses_connected(mac: str | None) -> bool | None:
    """Single-MAC Bluetooth connected probe for the glasses status endpoint.

    Returns ``None`` when no MAC is resolvable at all - nothing to probe,
    distinct from ``False`` (a resolved MAC that bluetoothctl reports as
    not connected). Reuses ``bt.py``'s ``_run``/``_parse_bluetoothctl_info``
    pair, the same primitives ``bt_status_sync`` already runs per device,
    instead of adding a second bluetoothctl invocation path. Best-effort:
    any failure (bluetoothctl missing, timeout, malformed output) reads as
    not connected rather than raising, matching the status endpoint's
    never-500 contract.
    """
    if not mac:
        return None
    try:
        from meeting_scribe.bt import _parse_bluetoothctl_info, _run

        proc = await _run(["bluetoothctl", "info", mac], timeout=4.0)
        if proc.returncode != 0:
            return False
        return bool(_parse_bluetoothctl_info(proc.stdout).get("connected", False))
    except Exception:
        logger.exception("glasses status: bt connected probe failed for %s", mac)
        return False


async def _glasses_status_payload() -> dict[str, Any]:
    """Real glasses connection signals, distinct from :func:`_glasses_payload`'s
    ``listener_active`` (which only means settings permit registration - not
    that the device is paired, connected, or the lens is drawing anything).

    Three independently-wrapped probes so a hiccup in one backend never
    blanks the other two signals:

      * ``sink_present`` - is the configured glasses A2DP sink node
        currently enumerated by PipeWire (the device is actually present,
        not just configured).
      * ``bt_connected`` - is the resolved glasses MAC connected per BlueZ.
        ``None`` when no MAC is resolvable at all.
      * ``lens_service_active`` - is ``meeting-scribe-glasses.service``
        (the lens sidecar) currently active per systemd.

    Last-write / last-error timestamps from the sidecar itself are not
    surfaced here - the sidecar exposes no IPC/status channel to read them
    from cheaply, and Phase 1 does not add one.
    """
    from meeting_scribe.audio.audio_routing import (
        SETTINGS_AUDIO_GLASSES_TTS_SINK_NODE,
        enumerate_audio_devices,
    )
    from meeting_scribe.glasses_display import (
        GLASSES_UNIT,
        _effective_presentation_mode,
        _effective_presentation_version,
        _resolve_glasses_mac,
    )
    from sovereignsight_hub import battery_status

    settings = _load_settings_override()
    sink_node = str(settings.get(SETTINGS_AUDIO_GLASSES_TTS_SINK_NODE, "") or "")

    # Lens display filter, derived from the same loaded settings dict (an
    # unrecognized value reads as the "both" default). The GO3 lens shows both
    # language columns, or a single language, but keeps translating both ways.
    lens_display_mode = settings.get("glasses_lens_display_mode", "both")
    if lens_display_mode not in ("both", "en", "ja"):
        lens_display_mode = "both"

    # Lens brightness/volume (0-100), seeded for the UI slider on load. This is
    # write-only device state (no read-back over ch5), so the persisted value
    # is purely what the operator last set here, not a live hardware read; an
    # unrecognized/out-of-range persisted value falls back to the 50 default.
    lens_brightness = settings.get("glasses_lens_brightness", 50)
    if (
        not isinstance(lens_brightness, int)
        or isinstance(lens_brightness, bool)
        or not 0 <= lens_brightness <= 100
    ):
        lens_brightness = 50

    lens_volume = settings.get("glasses_lens_volume", 50)
    if (
        not isinstance(lens_volume, int)
        or isinstance(lens_volume, bool)
        or not 0 <= lens_volume <= 100
    ):
        lens_volume = 50

    sink_present = False
    if sink_node:
        try:
            devices = await enumerate_audio_devices()
            sink_present = any(d.get("node_name") == sink_node for d in devices.get("sinks", []))
        except Exception:
            logger.exception("glasses status: sink enumeration failed")

    mac: str | None = None
    try:
        mac = _resolve_glasses_mac()
    except Exception:
        logger.exception("glasses status: mac resolution failed")

    bt_connected = await _bt_glasses_connected(mac)

    lens_service_active = False
    try:
        from meeting_scribe.cli.install_service import _systemctl_user

        rc, out, _err = await asyncio.to_thread(_systemctl_user, "is-active", GLASSES_UNIT)
        lens_service_active = rc == 0 and out.strip() == "active"
    except Exception:
        logger.exception("glasses status: systemctl is-active probe failed")

    # Sidecar-published battery telemetry (the sidecar and this server share
    # nothing but this runtime file - see battery_status.py). Best-effort: a
    # missing/corrupt record just reads as unavailable, never a 500.
    glasses_battery: dict[str, Any] = {
        "pct": None,
        "available": False,
        "stale": False,
        "age_s": None,
    }
    ring_battery: dict[str, Any] = {"pct": None, "available": False, "stale": False, "age_s": None}
    try:
        battery = battery_status.read_status() or {}
        glasses_desc = battery_status.describe_device(battery.get("glasses"))
        ring_desc = battery_status.describe_device(battery.get("ring"))
        glasses_battery = {
            "pct": glasses_desc["pct"],
            "available": glasses_desc["available"],
            "stale": glasses_desc["stale"],
            "age_s": glasses_desc["age_s"],
        }
        ring_battery = {
            "pct": ring_desc["pct"],
            "available": ring_desc["available"],
            "stale": ring_desc["stale"],
            "age_s": ring_desc["age_s"],
        }
    except Exception:
        logger.exception("glasses status: battery status read failed")

    presentation_mode = _effective_presentation_mode()
    presentation_version = _effective_presentation_version()

    # Available only when there is something to present: a live meeting whose
    # active deck exists, narrowed (best-effort) to "that deck actually has
    # notes" when slide_notes.json is readable. A deck confirmed to have no
    # notes reads as unavailable (mirrors the toggle's own "needs a deck with
    # notes" hint); a legacy/absent/unreadable notes file falls back to
    # "deck present" rather than blocking the toggle on a sidecar detail.
    # Wrapped broadly - a status probe must never 500.
    presentation_available = False
    try:
        if state.current_meeting is not None and state.slide_job_runner is not None:
            meeting_id = state.current_meeting.meeting_id
            deck_id = state.slide_job_runner.get_meeting_deck_id(meeting_id)
            if deck_id:
                presentation_available = True
                notes_path = (
                    state.slide_job_runner._deck_dir(meeting_id, deck_id) / "slide_notes.json"
                )
                if notes_path.exists():
                    try:
                        notes_data = json.loads(notes_path.read_text())
                        presentation_available = bool(notes_data.get("deck_has_any_notes", False))
                    except Exception:
                        pass  # keep the "deck present" fallback
    except Exception:
        logger.exception("glasses status: presentation availability probe failed")
        presentation_available = False

    return {
        "ok": True,
        "mac": mac,
        "sink_present": sink_present,
        "bt_connected": bt_connected,
        "lens_service_active": lens_service_active,
        "lens_display_mode": lens_display_mode,
        "lens_brightness": lens_brightness,
        "lens_volume": lens_volume,
        "presentation_mode": presentation_mode,
        "presentation_version": presentation_version,
        "presentation_available": presentation_available,
        "glasses": glasses_battery,
        "ring": ring_battery,
    }


async def _apply_interpretation_live(enabled: bool) -> None:
    from meeting_scribe.audio.interpretation_buffer import InterpretationBuffer
    from meeting_scribe.audio.local_sink import (
        ensure_local_sink_listener_registered,
    )

    if enabled and state.interpretation_buffer is None:
        state.interpretation_buffer = InterpretationBuffer(
            pause_flush_ms=_effective_interpretation_pause_flush_ms(),
            idle_drain_ms=_effective_interpretation_idle_drain_ms(),
        )
    elif not enabled and state.interpretation_buffer is not None:
        await state.interpretation_buffer.set_enabled(False)
        state.interpretation_buffer = None

    ensure_local_sink_listener_registered()


async def _apply_interpretation_mute(mute: str) -> None:
    target_transports: set[str]
    unmute = mute.startswith("unmute_")
    if mute.endswith("room_speaker"):
        target_transports = {"room_sink"}
    elif mute.endswith("web"):
        target_transports = {"web_browser", "admin_monitor"}
    else:
        # Only the headset action lands here today - "glasses_sink" has no
        # mute action of its own yet, so it must stay out of this literal
        # set rather than being swept in as a catch-all.
        target_transports = {"bt_headset"}

    for pref in state._audio_out_prefs.values():
        if getattr(pref, "transport", "web_browser") not in target_transports:
            continue
        if unmute:
            if getattr(pref, "transport", "") == "room_sink":
                pref.delivery_mode = (
                    "consecutive" if _effective_interpretation_enabled() else "simultaneous"
                )
            else:
                pref.delivery_mode = "simultaneous"
        else:
            pref.delivery_mode = "drop"
    if "room_sink" in target_transports and state.interpretation_buffer is not None:
        await state.interpretation_buffer.cancel_all(clear=True)


# ── Phase 4: master + per-track TTS-output status ──────────────────
#
# The TTS-output card exposes a master kill switch plus one row per
# local-sink track (Room / Glasses / Admin). Each row carries the
# track's own enable state, a live "playing" indicator derived from the
# sink layer's last delivery (NOT listener_counts.active, which only
# means registered-and-unmuted), the configured sink node, and that
# node's device volume so the shared /api/admin/audio/volume slider can
# bind to it.

# UI track name -> local-sink role. Ordered Room, Glasses, Admin to
# match the card layout.
_TTS_TRACK_ROLES: tuple[tuple[str, str], ...] = (
    ("room", "room_tts"),
    ("glasses", "glasses_tts"),
    ("admin", "admin_tts"),
)


def _tts_track_role_for_ui(track: str) -> str | None:
    """Map a UI track name (room/glasses/admin) to its local-sink role."""
    for ui_name, role in _TTS_TRACK_ROLES:
        if ui_name == track:
            return role
    return None


def _tts_track_setting_key(track: str) -> str | None:
    """Map a UI track name to its per-track enable settings key."""
    from meeting_scribe.audio.local_sink import _TRACK_ENABLE_KEY

    role = _tts_track_role_for_ui(track)
    if role is None:
        return None
    return _TRACK_ENABLE_KEY.get(role)


def _track_last_delivery_at(role: str) -> float | None:
    """Monotonic timestamp of the last PCM this role's listener played.

    Reads the live ``LocalSinkListener`` for ``role`` from the fan-out.
    Returns None when no such listener is registered or nothing has ever
    played through it (the two cases the UI renders identically as
    "not playing").
    """
    from meeting_scribe.audio.local_sink import LocalSinkListener

    for client in state._audio_out_clients:
        if isinstance(client, LocalSinkListener) and getattr(client, "role", None) == role:
            last = getattr(client, "last_delivery_at", 0.0)
            return last if last > 0 else None
    return None


async def _tts_output_status_payload() -> dict[str, Any]:
    """Assemble the master + per-track TTS-output status.

    Enumerates PipeWire once so each track can surface its sink node's
    current volume/mute alongside the enable + playing state. ``enabled``
    is the track's OWN persisted flag (what its toggle reflects), kept
    independent of the master so the UI can show both switches.
    """
    from meeting_scribe.audio.audio_routing import enumerate_audio_devices
    from meeting_scribe.audio.local_sink import (
        LOCAL_SINK_PLAYING_WINDOW_S,
        _master_tts_enabled,
        _resolve_sink_target,
        _track_own_enabled,
    )

    settings = _load_settings_override()
    try:
        devices = await enumerate_audio_devices()
    except Exception:
        logger.exception("tts-output status: device enumeration failed")
        devices = {"sources": [], "sinks": []}
    sinks_by_name = {d.get("node_name"): d for d in devices.get("sinks", []) if d.get("node_name")}
    now = time.monotonic()

    tracks: dict[str, Any] = {}
    for ui_name, role in _TTS_TRACK_ROLES:
        sink_node = _resolve_sink_target(settings, role) or ""
        device = sinks_by_name.get(sink_node)
        last = _track_last_delivery_at(role)
        ago = (now - last) if last is not None else None
        tracks[ui_name] = {
            "enabled": _track_own_enabled(settings, role),
            "playing": ago is not None and ago <= LOCAL_SINK_PLAYING_WINDOW_S,
            "last_delivery_ago_s": round(ago, 2) if ago is not None else None,
            "sink_node": sink_node,
            "volume": device.get("volume") if device else None,
            "muted": device.get("muted") if device else None,
        }

    return {"master_enabled": _master_tts_enabled(settings), "tracks": tracks}
