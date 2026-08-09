"""Phase 4 admin TTS-output controls: master gate + per-track + status.

Split out of ``admin_audio.py`` (size ceiling). Its own ``APIRouter`` is
included alongside the main audio router in ``server.py``; the shared
``/api/admin/`` path middleware (Cache-Control no-store, Origin CSRF gate)
applies by path, so these endpoints inherit it unchanged.

Control model, derived from the local-sink layer where TTS is actually
delivered:

* The master gate (``tts_master_enabled``, default on) is a true kill
  switch: when off, ``_listener_tts_demand`` (honored by both TTS
  producers) returns nothing and every local sink is torn down.
* The per-track enable toggles Room / Glasses / Admin independently on
  top of the master. Glasses reuses its pre-existing ``glasses_tts_enabled``
  opt-in; admin/room fall back to the legacy ``tts_enabled`` on upgrade.
* The status endpoint surfaces each track's enable + live "playing"
  signal (from the sink layer's last delivery, not listener registration)
  + configured sink node + that node's device volume.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from meeting_scribe.routes.admin_audio_helpers import (
    _bad_request,
    _tts_output_status_payload,
    _tts_track_role_for_ui,
    _tts_track_setting_key,
)
from meeting_scribe.server_support.admin_guard import _require_admin_response
from meeting_scribe.server_support.settings_store import (
    _load_settings_override,
    _save_settings_override,
)

logger = logging.getLogger("meeting_scribe.routes.admin_audio")
router = APIRouter()


def _reconcile_local_sink_after_gate_change(operation: str) -> None:
    """Apply a gate/enable flip to the live fan-out immediately.

    A flip-off tears down the now-unwanted listeners; a flip-on registers
    them when a sink is configured. Failures are logged, never surfaced:
    the persisted flag is the source of truth and the next reconcile
    cycle catches up.
    """
    try:
        from meeting_scribe.audio.local_sink import ensure_local_sink_listener_registered

        ensure_local_sink_listener_registered()
    except Exception:
        logger.exception("%s: local-sink reconcile failed", operation)


@router.get("/api/admin/audio/tts/master")
async def audio_tts_master_get(request: Request) -> JSONResponse:
    """Read the master TTS gate (Phase 4). Default on."""
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    from meeting_scribe.audio.local_sink import _master_tts_enabled

    return JSONResponse({"master_enabled": _master_tts_enabled(_load_settings_override())})


@router.post("/api/admin/audio/tts/master")
async def audio_tts_master_post(request: Request) -> JSONResponse:
    """Flip the master TTS gate (Phase 4).

    Body: ``{"enabled": bool}``. Off suppresses ALL TTS output (room,
    admin, glasses, and browser-listener demand) via the shared
    ``_effective_tts_master_enabled`` the producers honor.
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except Exception:
        return _bad_request("invalid JSON")
    if not isinstance(body, dict) or "enabled" not in body:
        return _bad_request("body must include enabled (bool)")
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        return _bad_request("enabled must be a boolean")

    from meeting_scribe.audio.local_sink import SETTINGS_TTS_MASTER_ENABLED

    _save_settings_override({SETTINGS_TTS_MASTER_ENABLED: enabled})
    _reconcile_local_sink_after_gate_change("audio_tts_master_post")
    logger.info("admin_audio: tts_master_enabled=%s", enabled)
    return JSONResponse({"applied": True, "master_enabled": enabled})


@router.post("/api/admin/audio/tts/track")
async def audio_tts_track_post(request: Request) -> JSONResponse:
    """Toggle one TTS track's independent enable (Phase 4).

    Body: ``{"track": "room"|"glasses"|"admin", "enabled": bool}``.
    Persists the track's own enable key and reconciles the fan-out so
    the flip is immediate. Independent of the master gate: a track
    enabled here still stays silent while the master is off.
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except Exception:
        return _bad_request("invalid JSON")
    if not isinstance(body, dict):
        return _bad_request("body must be an object")
    track = body.get("track")
    setting_key = _tts_track_setting_key(track) if isinstance(track, str) else None
    if setting_key is None:
        return _bad_request("track must be one of room, glasses, admin")
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        return _bad_request("enabled must be a boolean")

    _save_settings_override({setting_key: enabled})
    _reconcile_local_sink_after_gate_change("audio_tts_track_post")
    logger.info("admin_audio: %s=%s", setting_key, enabled)
    return JSONResponse({"applied": True, "track": track, "enabled": enabled})


@router.post("/api/admin/audio/tts/track/toggle")
async def audio_tts_track_toggle_post(request: Request) -> JSONResponse:
    """Atomically flip one TTS track's enable (no read-then-write from the caller).

    Body: ``{"track": "room"|"glasses"|"admin"}``. A glasses-button dispatcher
    cannot safely read the current state over one request and write the
    negation over a second: a concurrent admin change in between would race
    it. This reads the track's current persisted enable through the same
    accessor the status endpoint already reports (``_track_own_enabled``),
    negates it, and persists + reconciles through the identical
    ``_save_settings_override`` + fan-out path ``POST .../track`` uses.
    Returns the authoritative resulting state.
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except Exception:
        return _bad_request("invalid JSON")
    if not isinstance(body, dict):
        return _bad_request("body must be an object")
    track = body.get("track")
    role = _tts_track_role_for_ui(track) if isinstance(track, str) else None
    setting_key = _tts_track_setting_key(track) if isinstance(track, str) else None
    if role is None or setting_key is None:
        return _bad_request("track must be one of room, glasses, admin")

    from meeting_scribe.audio.local_sink import _track_own_enabled

    current = _track_own_enabled(_load_settings_override(), role)
    enabled = not current

    _save_settings_override({setting_key: enabled})
    _reconcile_local_sink_after_gate_change("audio_tts_track_toggle_post")
    logger.info("admin_audio: %s=%s (toggled)", setting_key, enabled)
    return JSONResponse({"track": track, "enabled": enabled})


@router.get("/api/admin/audio/tts/status")
async def audio_tts_status_get(request: Request) -> JSONResponse:
    """Master + per-track TTS-output status (Phase 4).

    Returns ``{master_enabled, tracks: {room, glasses, admin}}`` where
    each track carries ``{enabled, playing, last_delivery_ago_s,
    sink_node, volume, muted}``. ``playing`` is derived from the sink
    layer's last delivery, not listener registration.
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    return JSONResponse(await _tts_output_status_payload())
