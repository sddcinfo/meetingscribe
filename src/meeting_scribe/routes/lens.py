"""Admin lens-preview endpoints: the live INMO GO3 lens frame + OCR verdict.

The glasses display sidecar (a separate process) periodically captures the lens
framebuffer, OCR-checks it against the last delivered line, and publishes the
frame + verdict + write-health into a memory-backed runtime directory shared by
this server (both run as the same user, so they resolve the identical
``$XDG_RUNTIME_DIR/meeting-scribe-lens`` path via ``lens_store``).

Two routes, admin-gated:

* ``GET /api/admin/lens/current`` returns the newest frame's manifest
  (frame_id, ts, meeting_id, mime, verdict) plus the write-health record. The UI
  reads this first, then fetches that exact frame_id, so the frame and its
  verdict can never disagree.
* ``GET /api/admin/lens/frame/{frame_id}`` streams that immutable frame with its
  detected mime. A frame directory is resolved from the CURRENT meeting only, so
  an id from a past meeting cannot be served, and an unknown/evicted id is 404.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from meeting_scribe.runtime import state
from meeting_scribe.server_support.admin_guard import _require_admin_response
from sovereignsight_hub import lens_store

logger = logging.getLogger(__name__)

router = APIRouter()


def _current_lens_dir():
    """Resolve the current meeting's lens directory, or None when idle.

    Scoped to ``state.current_meeting`` so every read is inherently
    meeting-current: a past meeting's frames live under a different path and can
    never be served.
    """
    meeting = state.current_meeting
    if meeting is None:
        return None, None
    try:
        directory = lens_store.lens_dir(lens_store.runtime_root(), meeting.meeting_id)
    except ValueError:
        return None, None
    return meeting.meeting_id, directory


@router.get("/api/admin/lens/current")
async def lens_current(request: Request) -> JSONResponse:
    """Newest lens frame manifest + write-health for the current meeting."""
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    meeting_id, directory = _current_lens_dir()
    if directory is None:
        return JSONResponse({"active": False, "frame_id": None, "verdict": None, "health": None})
    health = lens_store.read_health(directory)
    manifest = lens_store.read_manifest(directory)
    # Refuse a manifest that does not belong to the current meeting (a stale file
    # racing a meeting change); the frame route is scoped the same way.
    if manifest is None or manifest.get("meeting_id") != meeting_id:
        return JSONResponse(
            {
                "active": True,
                "meeting_id": meeting_id,
                "frame_id": None,
                "verdict": None,
                "health": health,
            }
        )
    return JSONResponse(
        {
            "active": True,
            "frame_id": manifest.get("frame_id"),
            "ts": manifest.get("ts"),
            "meeting_id": manifest.get("meeting_id"),
            "mime": manifest.get("mime"),
            "verdict": manifest.get("verdict"),
            "health": health,
        }
    )


@router.get("/api/admin/lens/frame/{frame_id}")
async def lens_frame(frame_id: str, request: Request):
    """Stream one immutable lens frame (detected mime) for the current meeting."""
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    _meeting_id, directory = _current_lens_dir()
    if directory is None:
        return JSONResponse({"error": "no active meeting"}, status_code=404)
    path = lens_store.frame_path(directory, frame_id)
    if path is None:
        return JSONResponse({"error": "frame not found"}, status_code=404)

    from starlette.responses import FileResponse

    # The suffix is the mime detected at publish time (png vs jpg), so serve it
    # verbatim rather than guessing or hardcoding a type.
    mime = "image/png" if path.suffix == ".png" else "image/jpeg"
    return FileResponse(path, media_type=mime)  # nosemgrep: py-path-injection-route-param
