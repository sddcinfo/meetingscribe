"""Float overlay config endpoints.

Two routes, mirroring the popout-layout split:

  * ``GET /api/float/config`` is public (no auth). The ``/reader`` page
    reads it on load to style the in-browser Document Picture-in-Picture
    float. It leaks nothing sensitive: just opacity, pane choice, font
    scale, fonts, colors, and window geometry.

  * ``PUT /api/admin/float/config`` is admin-gated (``scribe_admin``
    cookie) and used by the pop-out's Float settings panel to persist a
    partial update. Returns the full effective config so the panel can
    re-render from the authoritative merged state.

The float is delivered exclusively as a Chrome Document Picture-in-Picture
window from ``/reader`` (the old downloadable Electron app was dropped: it
needed a signed binary to distribute). So there is no app-zip / cert-pin
endpoint here anymore.
"""

from __future__ import annotations

import logging

import fastapi
from fastapi import APIRouter
from fastapi.responses import JSONResponse

from meeting_scribe.server_support import float_config as _float_config
from meeting_scribe.server_support.admin_guard import _require_admin_response

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/api/float/config")
async def get_float_config(request: fastapi.Request) -> JSONResponse:
    """Return the effective float overlay config (public, read-only)."""
    _ = request
    return JSONResponse(_float_config.effective_float_config())


@router.put("/api/admin/float/config")
async def put_float_config(request: fastapi.Request) -> JSONResponse:
    """Persist a partial float-config update (admin only).

    Body is a JSON object with any subset of the float-config keys (text
    color/font/weight/align/direction, font scale, line height, shadow,
    outline, background mode/color/opacity/blur, panes, opacity, padding,
    width, height, show_chrome, writing_mode, ja_font). Unknown keys or
    out-of-range values are rejected with 400.
    """
    blocked = _require_admin_response(request)
    if blocked is not None:
        return blocked

    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "invalid JSON body"}, status_code=400)

    if not isinstance(body, dict):
        return JSONResponse({"error": "body must be a JSON object"}, status_code=400)

    try:
        effective = _float_config.save_float_config(body)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    logger.info("Float config updated: %s", sorted(body.keys()))
    return JSONResponse(effective)
