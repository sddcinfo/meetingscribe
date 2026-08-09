"""Minimal FastAPI app served on ``https://10.42.0.1:4443/``.

Mounts the existing ``admin_wan`` + ``admin_warp`` routers verbatim
(no code duplication - they're library code already designed to be
registered into any FastAPI instance). Adds a tiny shell HTML page,
a static-asset mount for ``static/net-daemon/``, and the standard
``/auth`` cookie-issuance flow (also reused from the main app).

Auth coordination: the cookie signer is the same subkey both
processes derive from ``admin-secret`` + ``session-salt`` +
``auth-version`` (see ``server_support.admin_auth_init``). A cookie
minted on ``:443`` validates here, and one minted here validates on
``:443``. Single sign-on across both surfaces.
"""

from __future__ import annotations

import logging
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from meeting_scribe.routes import admin_provision, admin_wan, admin_warp
from meeting_scribe.server_support.admin_guard import has_admin_session

logger = logging.getLogger(__name__)


_PROJECT_ROOT = Path(__file__).resolve().parents[3]
# Mount the WHOLE static/ root so the daemon reuses the existing built
# CSS (static/css/dist/*.css) and the existing admin-wan-card.js
# directly. No duplicate copies, no new build outputs to keep in sync.
# The daemon's CSS entry (static/css/src/net-daemon-admin.css) gets
# its build output at static/css/dist/net-daemon-admin.css via the
# existing scripts/build_css.py glob - same pipeline, no surgery.
_STATIC_DIR = _PROJECT_ROOT / "static"
_SHELL_HTML_PATH = _PROJECT_ROOT / "static" / "net-daemon-shell.html"


def _inject_cookie_header(scope: dict, name: str, value: str) -> None:
    """Append ``name=value`` to the ASGI scope's raw ``cookie`` header.

    BaseHTTPMiddleware builds a fresh ``Request`` for downstream handlers
    from the scope, so mutating ``request.cookies`` in the middleware
    doesn't reach them - the scope header is the source of truth they
    re-parse.
    """
    pair = f"{name}={value}".encode()
    headers = list(scope.get("headers", []))
    for i, (k, v) in enumerate(headers):
        if k == b"cookie":
            headers[i] = (k, v + b"; " + pair)
            break
    else:
        headers.append((b"cookie", pair))
    scope["headers"] = headers


def _load_shell_html() -> str:
    """Read the shell HTML from disk.

    Called on every authenticated root GET - the file is small (~5 KB)
    and this page is loaded at most a handful of times per operator
    session, so disk reads are negligible. Reading on each request means
    a CSS/HTML deploy takes effect immediately without a daemon restart.
    """
    if not _SHELL_HTML_PATH.exists():
        return (
            "<!doctype html><html><body>"
            "<h1>meeting-scribe-net</h1>"
            "<p>shell.html missing - run scripts/build_css.py</p>"
            "</body></html>"
        )
    return _SHELL_HTML_PATH.read_text(encoding="utf-8")


def build_wan_ops_app() -> FastAPI:
    """Loopback-only WAN ops app for the standalone GB10 admin console.

    During the :4443 cutover the standalone ``sddc gb10 admin`` console owns the
    public admin surface, but the WAN/Wi-Fi/portal machinery is the net daemon's
    running state (STA/AP/wpa_supplicant/portal creds) and cannot leave it. So
    the daemon exposes the existing ``admin_wan`` and ``admin_warp`` routers on
    ``127.0.0.1`` (no TLS); the console reverse-proxies ``/api/admin/wan/*`` and
    ``/api/admin/warp/*`` here after its own auth check. WARP egress is wgcf and
    its NM/WireGuard state lives in the daemon, so the console cannot serve those
    routes itself (the old native Zero Trust warp-cli route is gone).

    The loopback bind is the trust boundary on a single-tenant box: any process
    that can reach it is already on the appliance. A middleware mints a valid
    ``scribe_admin`` cookie via the shared signer so the routers'
    ``_require_admin_response`` passes without the console holding a
    meeting-scribe session. The router logic is untouched.
    """
    app = FastAPI(
        title="meeting-scribe-net wan-ops",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.include_router(admin_wan.router)
    app.include_router(admin_warp.router)

    @app.middleware("http")
    async def _inject_admin(request: Request, call_next):
        from meeting_scribe.runtime import state as _state

        signer = getattr(_state, "_terminal_cookie_signer", None)
        if signer is not None and not signer.verify(request.cookies.get("scribe_admin")):
            _inject_cookie_header(request.scope, "scribe_admin", signer.issue())
        return await call_next(request)

    # Network-admin grant/revoke. The :4443 console (a separate process that
    # cannot touch this box's ipsets directly) calls these after it has
    # authenticated an admin, so proving admin on :4443 grants NAT + SSH for
    # that AP client. Loopback-only (this app binds 127.0.0.1), the same trust
    # boundary the WAN proxy uses. add_admin/remove_admin own the ms-allowed-admins
    # ipset AND the D3 MAC-binding (never a bare ipset add), so the grant is
    # MAC-bound and the revoke (console logout / password rotation) drops it.
    async def _client_ip_from_body(request: Request) -> str:
        try:
            body = await request.json()
        except Exception:
            return ""
        ip = (body or {}).get("ip", "")
        return ip if isinstance(ip, str) else ""

    @app.post("/api/admin/network-admin/grant")
    async def _grant_network_admin(request: Request) -> JSONResponse:
        from meeting_scribe.server_support import firewall_allowlist

        ip = await _client_ip_from_body(request)
        if not ip:
            return JSONResponse({"ok": False, "error": "missing ip"}, status_code=400)
        ok = await firewall_allowlist.add_admin(ip)
        return JSONResponse({"ok": bool(ok)})

    @app.post("/api/admin/network-admin/revoke")
    async def _revoke_network_admin(request: Request) -> JSONResponse:
        from meeting_scribe.server_support import firewall_allowlist

        ip = await _client_ip_from_body(request)
        if not ip:
            return JSONResponse({"ok": False, "error": "missing ip"}, status_code=400)
        ok = await firewall_allowlist.remove_admin(ip)
        return JSONResponse({"ok": bool(ok)})

    @app.post("/api/admin/network-admin/revoke-all")
    async def _revoke_all_network_admin() -> JSONResponse:
        # Drop EVERY network-admin grant. Used on console admin-password
        # rotation, which re-keys the cookie signer (invalidating all web
        # sessions) but has no single client IP to revoke.
        from meeting_scribe.server_support import firewall_allowlist

        admins = await firewall_allowlist.list_admins()
        for member_ip in admins:
            await firewall_allowlist.remove_admin(member_ip)
        return JSONResponse({"ok": True, "revoked": len(admins)})

    @app.get("/healthz")
    async def _health() -> JSONResponse:
        return JSONResponse({"ok": True, "surface": "net-daemon-wan-ops"})

    return app


def build_admin_app() -> FastAPI:
    """Construct the daemon's HTTPS admin app.

    Called once at daemon startup, after the cookie signer is ready
    (see ``server_support.admin_auth_init.configure_admin_signer``).
    """
    app = FastAPI(
        title="meeting-scribe-net admin",
        docs_url=None,  # /docs would leak route names; the admin UI is the surface
        redoc_url=None,
    )

    # Reused routers - same handlers, same auth gate, same storage.
    app.include_router(admin_wan.router)
    app.include_router(admin_warp.router)
    # Provisioning is intentionally net-daemon-only - NOT registered in
    # the main app at :443 (see plan placement decision).
    app.include_router(admin_provision.router)

    @app.middleware("http")
    async def _ipset_admin_sso(request: Request, call_next):
        """Captive-gateway SSO bridge for :4443.

        An admin who signed in through the iOS captive sheet (CNA) has
        their IP in the ``ms-allowed-admins`` ipset but NO ``scribe_admin``
        cookie in Safari - the CNA is a separate cookie jar. Without this,
        the operator authenticates on :443 and is then asked to re-auth on
        :4443. Treat ipset-admin membership as a valid admin signal: mint
        a cookie via the shared signer, inject it so downstream guards
        (``has_admin_session`` / ``_require_admin_response``) pass, and set
        it on the response so subsequent requests are cookie-based.

        Same trust as the firewall WAN/SSH gate: an IP in
        ``ms-allowed-admins`` has already authenticated as admin.
        """
        from meeting_scribe.runtime import state as _state

        signer = getattr(_state, "_terminal_cookie_signer", None)
        minted: str | None = None
        if signer is not None and not signer.verify(request.cookies.get("scribe_admin")):
            try:
                from meeting_scribe.server_support import firewall_allowlist

                client = getattr(request, "client", None)
                ip = client.host if client is not None else ""
                if ip and firewall_allowlist.is_admin_mac_bound(ip):
                    # MAC-bound: only mint when the IP's live lease MAC
                    # still matches the one recorded at admin sign-in, so
                    # a recycled IP cannot inherit admin on :4443.
                    minted = signer.issue()
                    # Inject into the raw scope ``cookie`` header so the
                    # downstream handler (a fresh Request built from the
                    # scope, so request.cookies mutation wouldn't reach it)
                    # parses a valid scribe_admin cookie this request too.
                    _inject_cookie_header(request.scope, "scribe_admin", minted)
            except Exception:
                logger.exception("net-daemon ipset admin SSO bridge failed")
        response = await call_next(request)
        if minted is not None:
            response.set_cookie(
                "scribe_admin",
                minted,
                max_age=signer.max_age_seconds,
                httponly=True,
                secure=True,
                samesite="strict",
                path="/",
            )
        return response

    # Static assets (CSS + JS bundles built into static/net-daemon/).
    if _STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")

    @app.get("/")
    async def _shell(request: Request):
        """Root → admin shell.

        Auth-gated: unauthenticated callers (no ``scribe_admin``
        cookie OR an invalid one) get a 303 redirect to ``/auth``,
        the same sign-in page the main service uses. The cookie
        realm is shared (see ``server_support.admin_auth_init``), so
        a successful sign-in via ``/auth`` validates here. This
        matches what the user expects: hitting the daemon URL in a
        private browser should prompt for credentials, not render
        the admin shell to an anonymous visitor.

        Authenticated callers get the HTML shell directly.
        """
        if not has_admin_session(request):
            return RedirectResponse("/auth", status_code=303)
        return HTMLResponse(_load_shell_html())

    @app.get("/healthz")
    async def _health() -> JSONResponse:
        """Liveness probe. No auth - used by systemd / curl smoke tests."""
        return JSONResponse({"ok": True, "surface": "net-daemon-admin"})

    @app.get("/api/admin/system/status")
    async def _system_status(request: Request) -> JSONResponse:
        """Aggregated meeting-scribe system health for the :4443 panel.

        The net daemon (:4443) is a SEPARATE process from the main
        service (:443). To show whether meeting-scribe itself is up, we
        probe the main service's ``/api/status`` **server-side**
        (net-daemon → ``https://10.42.0.1:443``) - same-origin to the
        browser, so no CORS and no hardcoded-AP-IP-in-the-browser problem
        regardless of whether the operator reached :4443 over the AP or
        the wired LAN. ``/api/status`` is gated by the main app's
        hotspot_guard, so we FORWARD the caller's ``scribe_admin`` cookie
        (shared realm) into the upstream probe.

        Always returns 200 with a structured payload; an unreachable /
        warming main service degrades gracefully (``main="warming"``)
        rather than erroring - the whole point is to SEE the system come
        up. Net-daemon-local signals (the WARP boot-teardown degraded
        flag) are merged in even when :443 is down.
        """
        if not has_admin_session(request):
            return JSONResponse({"error": "forbidden"}, status_code=403)

        from meeting_scribe.runtime import state as _state

        warp_degraded = bool(getattr(_state, "warp_boot_teardown_degraded", False))
        payload: dict = {
            "main": "warming",  # reachable | warming | down
            "backends": {},
            "meeting": None,
            "audio_route_status": None,
            "server_mic_active_live": None,
            "warp_degraded": warp_degraded,
        }

        cookie = request.cookies.get("scribe_admin")
        headers = {"Cookie": f"scribe_admin={cookie}"} if cookie else {}
        try:
            import httpx

            async with httpx.AsyncClient(verify=False, timeout=3.0) as client:  # noqa: S501
                resp = await client.get("https://10.42.0.1:443/api/status", headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                payload["main"] = "reachable"
                payload["backends"] = data.get("backend_details") or data.get("backends") or {}
                payload["meeting"] = data.get("meeting")
                payload["audio_route_status"] = data.get("audio_route_status")
                payload["server_mic_active_live"] = data.get("server_mic_active_live")
            elif resp.status_code in (401, 403):
                # Cookie didn't validate upstream - surface as auth so the
                # card routes through the same /auth recovery as the rest.
                payload["main"] = "auth_required"
            else:
                payload["main"] = "down"
                payload["http_status"] = resp.status_code
        except Exception:
            # Connection refused / TLS / timeout → main service not up yet.
            logger.debug("system-status: main-service probe failed", exc_info=True)
            payload["main"] = "warming"
        return JSONResponse(payload)

    # Admin-only sign-in page. The daemon's root accepts ONLY an admin
    # session, so we render WITHOUT the guest-PIN section (a guest
    # sign-in here would dead-end at /) and deliberately do NOT mount
    # the guest router's /api/auth/* endpoints. POST /api/admin/authorize
    # comes from register_bootstrap_routes below; it shares the cookie
    # signer with :443, so a cookie minted here validates there too.
    from meeting_scribe.routes.guest_auth import render_auth_page

    @app.get("/auth")
    async def _auth(request: Request) -> HTMLResponse:
        show_err = request.query_params.get("err") == "1"
        resp = HTMLResponse(render_auth_page(admin_only=True, show_admin_err=show_err))
        resp.headers["Cache-Control"] = "no-store, max-age=0"
        return resp

    # Admin authorize / logout endpoints: ``register_bootstrap_routes``
    # wires up ``/api/admin/authorize``, ``/api/admin/logout``,
    # ``/api/admin/deauthorize``. Same cookie signer + admin secret as
    # the main service → SSO across :443 and :4443.
    from meeting_scribe.runtime import state
    from meeting_scribe.terminal.bootstrap import BootstrapConfig, register_bootstrap_routes

    if (
        getattr(state, "_terminal_admin_secret", None) is not None
        and getattr(state, "_terminal_cookie_signer", None) is not None
    ):
        register_bootstrap_routes(
            app,
            BootstrapConfig(
                admin_secret=state._terminal_admin_secret,
                cookie_signer=state._terminal_cookie_signer,
            ),
        )
    else:
        logger.warning(
            "admin_app: cookie signer not initialised before build_admin_app() - "
            "/api/admin/authorize will be missing. Call "
            "server_support.admin_auth_init.configure_admin_signer() first."
        )

    return app
