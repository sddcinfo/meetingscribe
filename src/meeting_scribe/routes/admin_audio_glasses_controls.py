"""Glasses lens brightness/volume controls: absolute SET (0-100) and
relative ADJUST (server-owned step, up/down). Also presentation mode: an
operator-wide SET that is not glasses-specific but lives here alongside its
nearest siblings.

Split out of ``admin_audio.py`` (size ceiling), mirroring how
``admin_audio_tts.py`` was already split out. Its own ``APIRouter`` is
included alongside the main audio router in ``server.py``; the shared
``/api/admin/`` path middleware (Cache-Control no-store, Origin CSRF gate)
applies by path, so these endpoints inherit it unchanged.

All endpoints mirror ``POST /api/admin/audio/glasses/display-mode`` in
``admin_audio.py``: admin-gated, validate the body, delegate to a canonical
``meeting_scribe.glasses_display`` core (persist + broadcast), and never
reconcile audio routing or restart the display unit - a control-only change
must not fail on an unrelated audio-routing error. Unlike the display mode,
brightness/volume are write-only device state: the persisted setting is UI
seeding for the slider on next load, never read back and reissued to the
glasses (the level lives in the lens hardware itself). The ADJUST endpoints
exist for a glasses-button dispatcher that cannot safely read-then-write
across two requests: the current level, the clamped step, and the persist
all happen inside the one ``glasses_display.adjust_glasses_*`` call.
Presentation mode is a pure explicit SET (never a read-then-write) whose
persist -> version-bump -> broadcast is serialized under a module-level
lock in ``glasses_display.set_presentation_mode``.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from meeting_scribe.routes.admin_audio_helpers import _bad_request
from meeting_scribe.server_support.admin_guard import _require_admin_response

logger = logging.getLogger("meeting_scribe.routes.admin_audio")
router = APIRouter()


def _parse_level(body: object) -> tuple[int | None, JSONResponse | None]:
    """Pull + type-check ``level`` from an already-JSON-decoded body.

    Shared by both endpoints below. Returns ``(level, None)`` on success or
    ``(None, response)`` with the 400 to return. Only the type is checked
    here (int, not bool); the 0-100 range is enforced by the
    ``glasses_display`` setter so both endpoints raise the identical
    ``ValueError`` message on an out-of-range value.
    """
    if not isinstance(body, dict) or "level" not in body:
        return None, _bad_request("body must include level (0-100)")
    level = body.get("level")
    if isinstance(level, bool) or not isinstance(level, int):
        return None, _bad_request("level must be an integer")
    return level, None


def _parse_direction(body: object) -> tuple[str | None, JSONResponse | None]:
    """Pull + type-check ``direction`` from an already-JSON-decoded body.

    Shared by both ADJUST endpoints below, mirroring :func:`_parse_level`'s
    shape for the relative up/down control instead of an absolute level.
    """
    if not isinstance(body, dict) or "direction" not in body:
        return None, _bad_request("body must include direction (up|down)")
    direction = body.get("direction")
    if direction not in ("up", "down"):
        return None, _bad_request("direction must be 'up' or 'down'")
    return direction, None


@router.post("/api/admin/audio/glasses/brightness")
async def audio_glasses_brightness_post(request: Request) -> JSONResponse:
    """Set the lens brightness: ``{"level": 0-100}`` -> ``{"brightness": level}``."""
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except Exception:
        return _bad_request("invalid JSON")
    level, err = _parse_level(body)
    if err is not None:
        return err

    from meeting_scribe.glasses_display import set_glasses_brightness

    try:
        applied = await set_glasses_brightness(level)
    except ValueError as exc:
        return _bad_request(str(exc))
    return JSONResponse({"brightness": applied})


@router.post("/api/admin/audio/glasses/volume")
async def audio_glasses_volume_post(request: Request) -> JSONResponse:
    """Set the lens volume: ``{"level": 0-100}`` -> ``{"volume": level}``."""
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except Exception:
        return _bad_request("invalid JSON")
    level, err = _parse_level(body)
    if err is not None:
        return err

    from meeting_scribe.glasses_display import set_glasses_volume

    try:
        applied = await set_glasses_volume(level)
    except ValueError as exc:
        return _bad_request(str(exc))
    return JSONResponse({"volume": applied})


@router.post("/api/admin/audio/glasses/brightness/adjust")
async def audio_glasses_brightness_adjust_post(request: Request) -> JSONResponse:
    """Nudge the lens brightness one server-owned step:
    ``{"direction": "up"|"down"}`` -> ``{"level": applied}``.

    Atomic server-side read-compute-write; see
    :func:`meeting_scribe.glasses_display.adjust_glasses_brightness`.
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except Exception:
        return _bad_request("invalid JSON")
    direction, err = _parse_direction(body)
    if err is not None:
        return err

    from meeting_scribe.glasses_display import adjust_glasses_brightness

    try:
        applied = await adjust_glasses_brightness(direction)
    except ValueError as exc:
        return _bad_request(str(exc))
    return JSONResponse({"level": applied})


@router.post("/api/admin/audio/glasses/volume/adjust")
async def audio_glasses_volume_adjust_post(request: Request) -> JSONResponse:
    """Nudge the lens volume one server-owned step:
    ``{"direction": "up"|"down"}`` -> ``{"level": applied}``. See
    ``audio_glasses_brightness_adjust_post``.
    """
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except Exception:
        return _bad_request("invalid JSON")
    direction, err = _parse_direction(body)
    if err is not None:
        return err

    from meeting_scribe.glasses_display import adjust_glasses_volume

    try:
        applied = await adjust_glasses_volume(direction)
    except ValueError as exc:
        return _bad_request(str(exc))
    return JSONResponse({"level": applied})


@router.post("/api/admin/audio/glasses/presentation")
async def audio_glasses_presentation_post(request: Request) -> JSONResponse:
    """Set presentation mode: ``{"enabled": bool}`` -> ``{"presentation_mode":
    enabled, "version": version}``.

    An explicit SET, not a toggle: the same body applied twice persists
    ``enabled`` both times but still bumps the version each call. The
    persist -> version-bump -> broadcast critical section is serialized in
    :func:`meeting_scribe.glasses_display.set_presentation_mode` under a
    module-level lock, so two opposing concurrent requests can't interleave.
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

    from meeting_scribe.glasses_display import set_presentation_mode

    result = await set_presentation_mode(enabled)
    return JSONResponse(result)
