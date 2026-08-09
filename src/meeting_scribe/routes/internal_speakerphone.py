"""Internal speakerphone endpoints - daemon-facing, UDS-only.

These routes are mounted **only** on the UDS ASGI app
(``speakerphone/uds.py``). They are not reachable from the public TCP
listener. Authentication = filesystem permissions on the UDS socket
(0600, user-owned).

The daemon calls these endpoints to advance interpretation, toggle the
mic, toggle the meeting record state, and report button presses. The
GUI never touches this namespace.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from meeting_scribe.speakerphone import api as sp_api

logger = logging.getLogger(__name__)

router = APIRouter()


def _bad_request(msg: str) -> JSONResponse:
    return JSONResponse({"error": msg}, status_code=400)


@router.get("/api/internal/speakerphone/state")
async def state_get() -> JSONResponse:
    return JSONResponse(sp_api.build_state_payload())


@router.post("/api/internal/speakerphone/interpretation")
async def interpretation_post(request: Request) -> JSONResponse:
    """Apply an interpretation update.

    Accepts ``{enabled?, room_tts_language?}``. The server side updates
    ``interpretation_last_room_tts_language`` as a side effect on
    direction changes. Re-enable without a direction picks up the
    persisted last direction automatically.
    """
    try:
        body = await request.json()
    except Exception:
        return _bad_request("JSON object expected")
    if not isinstance(body, dict):
        return _bad_request("JSON object expected")

    enabled = body.get("enabled")
    if enabled is not None and not isinstance(enabled, bool):
        return _bad_request("enabled must be a boolean")
    room = body.get("room_tts_language")
    if room is not None and not isinstance(room, str):
        return _bad_request("room_tts_language must be a string")

    payload = await sp_api.apply_interpretation(
        enabled=enabled,
        room_tts_language=room,
    )
    return JSONResponse(payload)


@router.post("/api/internal/speakerphone/tts-on")
async def tts_on_post() -> JSONResponse:
    """Turn room/GB10 TTS ON deterministically. Body is ignored.

    The server resolves the current direction and sets both ``tts_enabled``
    and ``interpretation_enabled`` atomically, so the daemon sends pure intent
    with no stale-read window.
    """
    payload = await sp_api.apply_tts_on()
    return JSONResponse(payload)


@router.post("/api/internal/speakerphone/tts-off")
async def tts_off_post() -> JSONResponse:
    """Turn room/GB10 TTS OFF deterministically. Body is ignored."""
    payload = await sp_api.apply_tts_off()
    return JSONResponse(payload)


@router.post("/api/internal/speakerphone/mic-mute")
async def mic_mute_post() -> JSONResponse:
    """Toggle the soft mic mute. Body is ignored."""
    payload = await sp_api.apply_mic_mute_toggle()
    return JSONResponse(payload)


@router.post("/api/internal/speakerphone/meeting-toggle")
async def meeting_toggle_post() -> JSONResponse:
    """Start a meeting (default profile) or stop the active one atomically.

    Server decides start vs. stop based on ``state.current_meeting``.
    On start, the default profile in the sidecar mapping is applied
    *before* the meeting create. If start fails, the prior settings
    snapshot is restored so a half-applied profile is never visible
    to the next press.
    """
    payload = await sp_api.apply_meeting_record_toggle()
    return JSONResponse(payload)


@router.post("/api/internal/speakerphone/press")
async def press_post(request: Request) -> JSONResponse:
    """Record a button-press event (with action outcome) for the GUI/kiosk.

    Body: ``{device_key, button, press_kind, action?, status?, reason?}``.
    ``status`` is ``ok``/``rejected``/``failed``; the kiosk renders a
    truthful confirmation/error toast from it (replacing the old spoken
    feedback).
    """
    try:
        body = await request.json()
    except Exception:
        return _bad_request("JSON object expected")
    if not isinstance(body, dict):
        return _bad_request("JSON object expected")
    device_key = body.get("device_key")
    button = body.get("button")
    press_kind = body.get("press_kind")
    if not all(isinstance(x, str) for x in (device_key, button, press_kind)):
        return _bad_request("device_key, button, press_kind must be strings")
    action = body.get("action")
    if action is not None and not isinstance(action, str):
        return _bad_request("action must be a string")
    status = body.get("status", "ok")
    if not isinstance(status, str):
        return _bad_request("status must be a string")
    reason = body.get("reason")
    if reason is not None and not isinstance(reason, str):
        return _bad_request("reason must be a string")
    sp_api.record_press(
        device_key,
        button,
        press_kind,
        action=action,
        status=status,
        reason=reason,
    )
    return JSONResponse({"ok": True})
