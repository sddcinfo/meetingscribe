"""Screen-streaming signaling + pages (WebRTC over the AP).

Routes
------
* ``GET /present`` admin page: mirror this laptop -> HDMI (Dir A source)
* ``GET /desktop`` admin page: view/control GB10 desktop (Dir B viewer)
* ``GET /screen-receiver`` kiosk page (loopback): Dir A sink on HDMI
* ``POST /api/admin/screen/mint-ticket`` admin: single-use attach ticket
* ``WS /api/ws/screen/present`` Dir A - laptop source (public+admin+ticket)
                                  OR kiosk sink (loopback+kiosk-cookie)
* ``WS /api/ws/screen/desktop`` Dir B - admin viewer (public+admin+ticket)
* ``WS /api/ws/screen/source`` Dir B - ms-remote source (loopback+secret only)

Auth is enforced per-connection here (HTTP role middleware does not run
for ``@router.websocket`` routes - it only populates ``request.state``
for HTTP). See :mod:`meeting_scribe.screen` for the model.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
from pathlib import Path

import fastapi
from fastapi import APIRouter, Depends, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse

from meeting_scribe.auth.guards import require_kiosk_listener
from meeting_scribe.runtime import state
from meeting_scribe.screen.signaling import Peer, hub
from meeting_scribe.screen.tickets import VALID_DIRECTIONS, consume_ticket, mint_ticket
from meeting_scribe.server_support.admin_guard import has_admin_session, require_admin
from meeting_scribe.server_support.page_cache import _HTML
from meeting_scribe.terminal.auth import KIOSK_COOKIE_NAME

logger = logging.getLogger(__name__)

router = APIRouter()

_KIOSK_PORT = int(os.environ.get("SCRIBE_KIOSK_LISTENER_PORT", "8444"))
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})
_SOURCE_SECRET_PATH = os.environ.get(
    "SCRIBE_SCREEN_SOURCE_SECRET_PATH", "/etc/meeting-scribe/screen-source.key"
)

# WebSocket close codes (4xxx app range).
_WS_UNAUTHORIZED = 4401
_WS_FORBIDDEN = 4403
_WS_NOT_FOUND = 4404
_WS_SUPERSEDED = 4409


# ── listener / auth helpers ──────────────────────────────────────────


def _on_kiosk_listener(ws: WebSocket) -> bool:
    """True iff the WS arrived on the loopback kiosk listener (127.0.0.1:8444).

    Mirrors the ``listener_tagging`` middleware (which only runs for HTTP)
    by reading the bind port and client host straight from the ASGI
    scope. This is the load-bearing gate that keeps ``/api/ws/screen/source``
    (and the kiosk sink) unreachable from the AP.
    """
    server = ws.scope.get("server")
    client = ws.scope.get("client")
    port = server[1] if isinstance(server, (tuple, list)) and len(server) >= 2 else None
    host = client[0] if isinstance(client, (tuple, list)) and client else None
    return port == _KIOSK_PORT and host in _LOOPBACK_HOSTS


def _has_kiosk_cookie(ws: WebSocket) -> bool:
    signer = getattr(state, "_kiosk_cookie_signer", None)
    if signer is None:
        return False
    return bool(signer.verify(ws.cookies.get(KIOSK_COOKIE_NAME)))


def _load_source_secret() -> str | None:
    """Read the shared desktop-source secret (tiny file; read per connect
    so a rotated secret is picked up without a server restart)."""
    try:
        value = Path(_SOURCE_SECRET_PATH).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value or None


def _verify_source_secret(presented: object) -> bool:
    secret = _load_source_secret()
    if not secret or not isinstance(presented, str) or not presented:
        return False
    return hmac.compare_digest(presented, secret)


async def _recv_json(ws: WebSocket) -> dict | None:
    try:
        text = await ws.receive_text()
        msg = json.loads(text)
    except WebSocketDisconnect, ValueError, TypeError:
        return None
    return msg if isinstance(msg, dict) else None


async def _redeem_hello(ws: WebSocket, direction: str) -> bool:
    """Consume the first ``{"type":"hello","ticket":...}`` message.

    Returns True on a valid single-use ticket for ``direction``; on any
    failure the WS is closed and False returned.
    """
    first = await _recv_json(ws)
    if (
        not first
        or first.get("type") != "hello"
        or not consume_ticket(first.get("ticket"), direction)
    ):
        await ws.close(code=_WS_FORBIDDEN)
        return False
    return True


async def _run_source_session(ws: WebSocket, direction: str) -> None:
    """Drive the room's single source: relay its per-sink (``to``) messages
    out to each sink until disconnect."""
    peer = Peer(ws)
    displaced = await hub.join_source(direction, peer)
    if displaced is not None:
        await displaced.close(code=_WS_SUPERSEDED)
    try:
        while True:
            text = await ws.receive_text()
            await hub.relay_from_source(direction, text)
    except WebSocketDisconnect:
        pass
    finally:
        await hub.leave_source(direction, peer)


async def _run_sink_session(ws: WebSocket, direction: str) -> None:
    """Drive one sink: the hub stamps ``from`` on its messages to the source."""
    peer = Peer(ws)
    sink_id = await hub.join_sink(direction, peer)
    try:
        while True:
            text = await ws.receive_text()
            await hub.relay_from_sink(direction, sink_id, text)
    except WebSocketDisconnect:
        pass
    finally:
        await hub.leave_sink(direction, sink_id, peer)


# ── WebSocket signaling endpoints ────────────────────────────────────


@router.websocket("/api/ws/screen/present")
async def ws_present(ws: WebSocket) -> None:
    """Direction A `present` room. Three shapes:
    * kiosk **sink** - loopback + kiosk cookie (no ticket);
    * laptop **source** - public + admin cookie + a ``present`` ticket
      (``hello.role == "source"``);
    * admin pop-out presentation **sink** - public + admin cookie + a
      ``present-sink`` ticket (``hello.role == "sink"``).
    Guests/readers are excluded (admin/kiosk only)."""
    if _on_kiosk_listener(ws):
        if not _has_kiosk_cookie(ws):
            await ws.close(code=_WS_UNAUTHORIZED)
            return
        await ws.accept()
        await _run_sink_session(ws, "present")
        return

    if not has_admin_session(ws):
        await ws.close(code=_WS_UNAUTHORIZED)
        return
    await ws.accept()
    first = await _recv_json(ws)
    if not first or first.get("type") != "hello":
        await ws.close(code=_WS_FORBIDDEN)
        return
    role, ticket = first.get("role"), first.get("ticket")
    if role == "source" and consume_ticket(ticket, "present"):
        await _run_source_session(ws, "present")
    elif role == "sink" and consume_ticket(ticket, "present-sink"):
        await _run_sink_session(ws, "present")
    else:
        await ws.close(code=_WS_FORBIDDEN)


@router.websocket("/api/ws/screen/desktop")
async def ws_desktop(ws: WebSocket) -> None:
    """Direction B viewer/sink - admin browser (public+admin-cookie+ticket)."""
    if not has_admin_session(ws):
        await ws.close(code=_WS_UNAUTHORIZED)
        return
    await ws.accept()
    if not await _redeem_hello(ws, "desktop"):
        return
    await _run_sink_session(ws, "desktop")


@router.websocket("/api/ws/screen/source")
async def ws_source(ws: WebSocket) -> None:
    """Direction B source - the unprivileged ``ms-remote`` daemon.

    Loopback-only + shared-secret. Never accepts a cookie, and the secret
    is accepted on no other route - so a daemon compromise cannot pivot
    into any admin/kiosk capability.
    """
    if not _on_kiosk_listener(ws):
        # Invisible off the loopback listener.
        await ws.close(code=_WS_NOT_FOUND)
        return
    await ws.accept()
    first = await _recv_json(ws)
    if not first or first.get("type") != "hello" or not _verify_source_secret(first.get("secret")):
        await ws.close(code=_WS_UNAUTHORIZED)
        return
    await _run_source_session(ws, "desktop")


# ── admin REST: mint attach ticket ───────────────────────────────────


@router.post("/api/admin/screen/mint-ticket", dependencies=[Depends(require_admin)])
async def mint_screen_ticket(request: Request) -> JSONResponse:
    """Mint a single-use, direction-bound attach ticket for a screen
    session. Admin-gated; the page presents the ticket as the first WS
    message."""
    try:
        body = await request.json()
    except ValueError, TypeError:
        body = {}
    direction = body.get("direction") if isinstance(body, dict) else None
    if direction not in VALID_DIRECTIONS:
        return JSONResponse(
            {"error": "invalid_direction", "valid": sorted(VALID_DIRECTIONS)},
            status_code=400,
        )
    return JSONResponse({"ticket": mint_ticket(direction), "direction": direction})


# ── pages ────────────────────────────────────────────────────────────


@router.get("/present", response_model=None, dependencies=[Depends(require_admin)])
async def present_page(request: fastapi.Request) -> HTMLResponse:
    """Dir A source page - admin mirrors this browser's screen to HDMI."""
    return HTMLResponse(_HTML.get("present", ""))


@router.get("/desktop", response_model=None, dependencies=[Depends(require_admin)])
async def desktop_page(request: fastapi.Request) -> HTMLResponse:
    """Dir B viewer page - admin views/controls the GB10 desktop."""
    return HTMLResponse(_HTML.get("desktop", ""))


@router.get(
    "/screen-receiver",
    response_model=None,
    dependencies=[Depends(require_kiosk_listener)],
)
async def screen_receiver_page(request: fastapi.Request) -> HTMLResponse:
    """Dir A sink page - loaded by the cage+chromium kiosk on the
    loopback listener; renders the incoming WebRTC stream fullscreen."""
    return HTMLResponse(_HTML.get("screen-receiver", ""))
