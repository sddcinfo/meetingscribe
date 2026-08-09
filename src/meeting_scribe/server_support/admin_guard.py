"""Admin-scope authentication helpers.

Admin auth is **cookie-only**. The HTTPS listener binds to all
interfaces on port 443 so admin can reach the appliance from the AP
(``https://10.42.0.1``) OR from the LAN
(``https://<lan-ip>``) - same port, no special variables, no
listener-per-interface dance. The ``scribe_admin`` cookie's HMAC is
the gate; ``Origin`` allowlist + the cookie's HttpOnly+SameSite
attributes provide the CSRF defense-in-depth on top.

The wizard at ``/setup`` is also reachable from any interface - the
v1.0 simplification dropped the AP-subnet origin gate so a freshly
imaged appliance can be claimed from the LAN side as well. Race
between two simultaneous claimants is handled by the cookie-bound
session in setup_state (first writer wins, second client gets the
"already in progress" page).
"""

from __future__ import annotations

from typing import Any

import fastapi
from fastapi import Request, WebSocket
from fastapi.responses import JSONResponse

from meeting_scribe.runtime import state

# Tiered auth (route classification). When the profile default is auth-OFF
# (linux-server / macos: the LAN is the trust boundary), the OPEN tier serves
# without a cookie so the meeting app is walk-up usable, but the PRIVILEGED
# tier - anything that grants a shell, screen share, or host/system control -
# STILL requires a verified admin cookie on every host. Classification is
# fail-closed: a route is OPEN only when it matches an explicit rule below,
# otherwise it is PRIVILEGED.

# Shell / screen surfaces and the entire admin API are always privileged.
_PRIVILEGED_WS = frozenset(
    {
        "/api/ws/terminal",
        "/api/ws/admin",
        "/api/ws/screen/present",
        "/api/ws/screen/desktop",
        "/api/ws/screen/source",
    }
)
_PRIVILEGED_PAGES = frozenset({"/present", "/desktop"})

# The only non-GET routes that stay OPEN off-appliance: core meeting operation
# (start/stop a meeting, guest sign-in, the browser diag beacons). Host control
# is never here.
_OPEN_MUTATIONS = frozenset(
    {
        "/api/meeting/start",
        "/api/meeting/stop",
        "/api/meeting/cancel",
        "/api/auth/guest-pin",
        "/api/auth/guest-logout",
        "/api/diag/listener",
        "/api/diag/client-error",
    }
)


def is_open_route(request_or_ws: Any) -> bool:
    """True only for the explicit OPEN tier; everything else is privileged."""
    url = getattr(request_or_ws, "url", None)
    path = url.path if url is not None else ""
    method = getattr(request_or_ws, "method", "GET")  # WS handshake is GET-shaped
    if path in _PRIVILEGED_PAGES or path in _PRIVILEGED_WS:
        return False
    if path.startswith("/api/admin/") or path.startswith("/api/terminal"):
        return False
    if method in ("GET", "HEAD"):
        return True  # pages, /api/status, diag reads, meetings, static, audio/view WS
    # The open mutations are POST-only; any other verb to them is fail-closed.
    return method == "POST" and path in _OPEN_MUTATIONS


def has_admin_session(request_or_ws: Any) -> bool:
    """Does this caller pass the admin gate for THIS route?

    The single choke point for the view gate, require_admin, the admin
    WebSockets, and the console. Full-gate hosts (gb10, or
    SCRIBE_AUTH_REQUIRED=1) need a valid cookie for everything. Auth-off
    hosts pass the OPEN tier without a cookie but STILL require a valid cookie
    for the PRIVILEGED tier (see is_open_route) - so a passwordless LAN box
    never exposes its shell/host-control to an unauthenticated client.
    """
    from meeting_scribe.device_identity import auth_required
    from meeting_scribe.terminal.auth import COOKIE_NAME

    cookie = request_or_ws.cookies.get(COOKIE_NAME) if hasattr(request_or_ws, "cookies") else None
    signer = getattr(state, "_terminal_cookie_signer", None)
    cookie_ok = signer is not None and bool(signer.verify(cookie))

    if auth_required():
        return cookie_ok
    if is_open_route(request_or_ws):
        return True
    return cookie_ok


def require_admin(request: Request) -> None:
    """FastAPI dependency: ``scribe_admin`` cookie gate.

    Use as ``dependencies=[Depends(require_admin)]`` on every admin
    HTTP route. Returns 401 ``admin_session_required`` when the
    cookie is missing or invalid. ``Origin`` allowlist (run by the
    middleware) + the cookie's HttpOnly+SameSite attributes are
    the CSRF defense; subnet enforcement was removed in v1.0 to
    let admin reach the appliance from the LAN as well as the AP."""
    if not has_admin_session(request):
        raise fastapi.HTTPException(401, "admin_session_required")


async def require_admin_ws(ws: WebSocket) -> bool:
    """Same gate as ``require_admin`` for WebSockets. Returns True
    when accepted; on rejection, closes the WS with code 4401 and
    returns False so the caller can short-circuit cleanly."""
    if not has_admin_session(ws):
        await ws.close(code=4401, reason="admin_session_required")
        return False
    return True


def _require_admin_response(request: Any) -> JSONResponse | None:
    """Return a 403 ``JSONResponse`` if the caller has no valid admin
    cookie, else ``None``. Caller pattern::

        blocked = _require_admin_response(request)
        if blocked is not None:
            return blocked

    The 403 is preserved (rather than 401) because every existing
    JSON client mapped the old ``forbidden`` code to "not signed in"
    copy. Switching to 401 would invalidate that mapping for no
    benefit - both codes signal the same operator action ("sign in
    again")."""
    if not has_admin_session(request):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    return None


def _require_admin_or_raise(request: Any) -> None:
    """Raise ``HTTPException(403)`` if the caller has no valid admin
    cookie. Same predicate as ``require_admin`` /
    ``_require_admin_response`` - just the raise-shape variant for
    handlers that prefer fail-fast over return-value contracts."""
    if not has_admin_session(request):
        raise fastapi.HTTPException(403, "Admin access required")
