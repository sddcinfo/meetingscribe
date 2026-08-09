"""HTTP captive sub-app - port-80 sign-in surface for the captive gateway.

Port 80 hosts:

* OS captive-portal probes (Apple `/hotspot-detect.html`, Android
  `/generate_204`, Windows `/connecttest.txt`, Firefox `/success.txt`,
  RFC 8910 `/api/captive`) re-registered from
  `hotspot/captive_portal.py` so the captive-ack state machine stays
  the single source of truth.
* `GET /` → inline sign-in page. Guest PIN form posts back to
  `POST /captive/guest-pin` on port 80 (works inside the iOS/Android
  CNA sandbox); admin sign-in is a vanilla `<a target="_blank">` link
  to the canonical HTTPS origin (the admin password is too sensitive
  to accept over HTTP - the user clicks through the cert warning on
  the canonical origin instead).
* `POST /captive/guest-pin` → validate the 4-digit PIN against the
  same HMAC the canonical HTTPS bridge uses, drop the caller IP into
  the `ms-allowed-guests` ipset on success, render an inline success
  page that triggers `/hotspot-detect.html` so the OS CNA dismisses.
* `GET/HEAD /{path:path}` → 308 to the canonical HTTPS origin so
  operator-typed paths still hand off correctly.
"""

from __future__ import annotations

import logging
import os

import fastapi
from fastapi import FastAPI
from fastapi.responses import Response

from meeting_scribe.hotspot.captive_portal import (
    captive_204,
    captive_apple,
    captive_firefox,
    captive_ncsi,
    captive_rfc8910,
    captive_windows,
)

logger = logging.getLogger(__name__)


def _canonical_https_origin() -> str:
    """Resolve the canonical HTTPS origin for 308 redirects.

    Defaults to ``https://10.42.0.1`` for the v1.0 appliance. Honors
    ``SCRIBE_CANONICAL_HOST`` so dev deployments and tests can point
    elsewhere without rewriting the binary.
    """
    host = os.environ.get("SCRIBE_CANONICAL_HOST", "").strip() or "10.42.0.1"
    return f"https://{host}"


def _mdns_https_origin() -> str:
    """Resolve the HTTPS origin used for in-app redirects from captive.

    Returns ``https://10.42.0.1`` by default. The IP is in the cert
    SAN list so the hostname matches; only the trust chain is missing
    (self-signed) which is an unavoidable one-time warning on iOS for
    any private appliance.

    Why not ``https://meeting-<pin>.local``? iOS treats ``.local``
    names as mDNS-only (RFC 6762 strictness) and skips unicast DNS
    for them. mDNS multicast over WiFi is unreliable on consumer
    hardware - when it fails Safari hangs on the redirect with no
    feedback, which trapped the user during the GB10 phone test
    2026-05-13. Using the IP origin always resolves and matches the
    cert SAN.
    """
    return _canonical_https_origin()


def build_captive_http_app() -> FastAPI:
    """Construct the strict HTTP sub-app - call once at server startup.

    Returns a fresh FastAPI app distinct from the main TLS app. Wire it
    onto the port-80 listener via uvicorn; the main app stays on the
    port-443 listener.
    """
    app = FastAPI(title="meeting-scribe captive (HTTP)")

    # Re-register the captive-portal probe handlers - they own the
    # captive-ack state machine and must stay the single source of
    # truth across both the HTTP sub-app and any future variant.
    app.add_api_route(
        "/hotspot-detect.html",
        captive_apple,
        methods=["GET", "HEAD"],
        response_model=None,
    )
    for path in ("/generate_204", "/gen_204", "/canonical.html", "/redirect"):
        app.add_api_route(path, captive_204, methods=["GET", "HEAD"], response_model=None)
    app.add_api_route(
        "/connecttest.txt",
        captive_windows,
        methods=["GET", "HEAD"],
        response_model=None,
    )
    app.add_api_route("/ncsi.txt", captive_ncsi, methods=["GET", "HEAD"], response_model=None)
    app.add_api_route(
        "/success.txt",
        captive_firefox,
        methods=["GET", "HEAD"],
        response_model=None,
    )
    app.add_api_route(
        "/api/captive",
        captive_rfc8910,
        methods=["GET", "HEAD"],
        response_model=None,
    )

    @app.get("/", response_model=None)
    @app.head("/", response_model=None)
    async def root_signin(request: fastapi.Request) -> Response:
        """Captive sign-in landing on port 80.

        Behavior by caller identity:

        * **Unauthorized** (IP not in either ipset): render the
          sign-in page with the guest PIN form + admin sign-in link.
          Calls ``_captive_ack(request)`` so iOS' next captive probe
          gets the Success body and the **Done button appears in the
          CNA** (per legacy learning, commit 91920dc 2026-05-05).
          The Done button does NOT auto-dismiss the CNA - the user
          can still interact with the PIN form. It just lets them
          finish the captive flow once they've signed in, instead of
          iOS trapping them in a re-probe loop.
        * **Authorized guest** (IP in ``ms-allowed-guests``): 302 to
          the meeting view at ``https://10.42.0.1/`` so any HTTP URL
          a guest types (``http://apple.com``, ``http://example.com``,
          …) funnels onto the meeting hub after the one-time cert
          click-through. HTTPS hostname typing still hits the FORWARD
          REJECT (Connection Refused fast) - that's by design.
        * **Authorized admin** (IP in ``ms-allowed-admins``): pass
          through to the sign-in surface; admins don't go through the
          captive REDIRECT in the first place (admin ipset excludes
          them) so they shouldn't reach here unless they typed our
          IP directly.
        """
        # Lazy import - avoids hard dependency for unit tests that
        # don't exercise the ipset path.
        try:
            from meeting_scribe.server_support import firewall_allowlist

            client = getattr(request, "client", None)
            ip = client.host if client is not None else ""
            if ip and firewall_allowlist.is_guest(ip):
                return Response(
                    status_code=302,
                    headers={
                        "Location": f"{_mdns_https_origin()}/",
                        "Cache-Control": "no-store, max-age=0",
                    },
                )
        except Exception:
            logger.exception("captive: authed-guest redirect lookup failed")

        # Unauthorized: ack so iOS enables the Done button (legacy
        # pattern from 91920dc - without this the CNA re-probe loop
        # never breaks). Doesn't auto-dismiss; user still sees the
        # sign-in form and interacts with it normally.
        from meeting_scribe.server_support.captive_ack import _captive_ack

        _captive_ack(request)
        canonical = _canonical_https_origin()
        body = _CAPTIVE_SIGNIN_HTML.replace("{{CANONICAL}}", canonical)
        return Response(
            content=body,
            status_code=200,
            headers={
                "Content-Type": "text/html; charset=utf-8",
                "Cache-Control": "no-store, max-age=0",
            },
        )

    @app.post("/captive/guest-pin", response_model=None)
    async def post_captive_guest_pin(request: fastapi.Request) -> Response:
        """Validate the 4-digit guest PIN inside the captive sub-app.

        Mirrors the canonical ``POST /api/auth/guest-pin`` verifier
        (same HMAC, same ``setup_state.verify_guest_pin``) but adapted
        for the port-80 captive sheet context:

        * No cookie is set - iOS/Android CNAs isolate cookies from the
          real browser, so a cookie set here cannot carry over. The
          ``ms-allowed-guests`` ipset entry is the durable artifact.
        * Failure re-renders the sign-in page with an inline error.
        * Success renders an inline "you're online" page that probes
          ``/hotspot-detect.html`` after a short delay so the CNA
          dismisses with the platform success indicator.
        """
        from meeting_scribe import setup_state
        from meeting_scribe.routes.guest_auth import _admin_secret_store
        from meeting_scribe.server_support import firewall_allowlist

        form = await request.form()
        candidate_raw = form.get("pin") or ""
        candidate = candidate_raw.strip() if isinstance(candidate_raw, str) else ""
        canonical = _canonical_https_origin()
        secret = _admin_secret_store().secret
        if not setup_state.verify_guest_pin(candidate, admin_secret=secret):
            body = _CAPTIVE_SIGNIN_HTML.replace("{{CANONICAL}}", canonical).replace(
                "<!--GUEST_ERR_SLOT-->",
                '<p class="error" role="alert">Incorrect PIN - try again.</p>',
            )
            return Response(
                content=body,
                status_code=401,
                headers={
                    "Content-Type": "text/html; charset=utf-8",
                    "Cache-Control": "no-store, max-age=0",
                },
            )

        client = getattr(request, "client", None)
        ip = client.host if client is not None else ""
        if ip:
            try:
                await firewall_allowlist.add_guest(ip)
            except Exception:
                logger.exception("captive: add_guest hook failed for %s", ip)

        # Send the guest straight into the live meeting view by
        # redirecting to the cert-matching mDNS origin. The HTTPS
        # ``hotspot_guard`` will see the IP in ``ms-allowed-guests`` and
        # mint a fresh guest cookie inline (Phase H captive-gateway,
        # 2026-05-13) instead of bouncing the user back to ``/auth``.
        mdns_origin = _mdns_https_origin()
        body = _CAPTIVE_GUEST_SUCCESS_HTML.replace("{{CANONICAL}}", canonical).replace(
            "{{MDNS_ORIGIN}}", mdns_origin
        )
        return Response(
            content=body,
            status_code=200,
            headers={
                "Content-Type": "text/html; charset=utf-8",
                "Cache-Control": "no-store, max-age=0",
            },
        )

    @app.get("/{path:path}", response_model=None)
    @app.head("/{path:path}", response_model=None)
    async def catch_all(path: str, request: fastapi.Request) -> Response:
        """Funnel arbitrary AP-client HTTP traffic into the meeting view.

        Two regimes:

        * **Authorized guest/admin** (IP in either ipset): 302 to the
          meeting root (``https://10.42.0.1/``). When a guest types
          ``http://apple.com/news`` the PREROUTING REDIRECT rewrites
          the destination to us with path ``/news`` and Host
          ``apple.com``; we don't carry that path forward (it would
          404 on the canonical app), we just deposit the user at the
          meeting hub.
        * **Unauthorized**: 308 to the canonical HTTPS origin with
          the original path. Operator-typed
          ``http://10.42.0.1/whatever`` still works for admins who
          know the canonical surface.
        """
        try:
            from meeting_scribe.server_support import firewall_allowlist

            client = getattr(request, "client", None)
            ip = client.host if client is not None else ""
            if ip and (firewall_allowlist.is_guest(ip) or firewall_allowlist.is_admin(ip)):
                return Response(
                    status_code=302,
                    headers={
                        "Location": f"{_mdns_https_origin()}/",
                        "Cache-Control": "no-store, max-age=0",
                    },
                )
        except Exception:
            logger.exception("captive: authed catch-all redirect lookup failed")

        canonical = _canonical_https_origin()
        target_path = "/" + path if not path.startswith("/") else path
        if path == "":
            target_path = "/"
        query = request.url.query
        suffix = f"?{query}" if query else ""
        return Response(
            status_code=308,
            headers={"Location": f"{canonical}{target_path}{suffix}"},
        )

    return app


_CAPTIVE_BASE_CSS = """\
/* Captive sign-in styling - kept inline because the port-80 sub-app
 * doesn't mount /static. Mirrors the design tokens used by the rest of
 * the app (see static/css/src/lib/tokens.css + components/_setup.css)
 * so the captive sheet and the HTTPS /auth gate read as the same page.
 * Edit both surfaces together. */
:root {
  --color-bg-deep: #f8f7f4;
  --color-bg-surface: #ffffff;
  --color-bg-raised: #f2f1ee;
  --color-border: #d8d6d0;
  --color-border-dim: #e8e6e2;
  --color-text-primary: #1a1a1e;
  --color-text-secondary: #4a4a52;
  --color-text-muted: #8a8a94;
  --color-text-accent: #8b6914;
  --color-recording: #dc2626;
}
*, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
html, body { min-height: 100dvh; }
html { -webkit-text-size-adjust: 100%; }
body {
  background: var(--color-bg-deep);
  color: var(--color-text-primary);
  font-family: ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont,
               'Segoe UI', Roboto, 'Helvetica Neue', Arial, sans-serif;
  -webkit-font-smoothing: antialiased;
  display: flex; flex-direction: column; align-items: center;
  padding: 3rem 1rem;
  padding-top: calc(3rem + env(safe-area-inset-top, 0));
  padding-bottom: calc(3rem + env(safe-area-inset-bottom, 0));
}
main {
  width: 100%; max-width: 36rem;
  background: var(--color-bg-surface);
  border: 1px solid var(--color-border-dim);
  border-radius: 1rem;
  padding: 2rem;
  box-shadow: 0 1px 2px rgba(26, 26, 30, 0.03),
              0 24px 60px -36px rgba(26, 26, 30, 0.18);
}
@media (max-width: 480px) {
  main { padding: 1.5rem 1.25rem 1.75rem; border-radius: 0.75rem; }
}
.step-indicator {
  display: flex; align-items: center; justify-content: space-between;
  font-size: 0.72rem; font-weight: 600;
  letter-spacing: 0.08em; text-transform: uppercase;
  color: var(--color-text-muted); margin-bottom: 1.5rem;
}
.step-indicator .product { color: var(--color-text-primary); font-weight: 600; }
h1 {
  font-size: 1.75rem; font-weight: 700;
  letter-spacing: -0.02em; line-height: 1.15;
  color: var(--color-text-primary);
  margin-bottom: 0.75rem;
}
.lede {
  font-size: 0.95rem; line-height: 1.55;
  color: var(--color-text-secondary);
  margin-bottom: 1.5rem;
}
section.section + section.section {
  margin-top: 1.5rem; padding-top: 1.5rem;
  border-top: 1px solid var(--color-border-dim);
}
h2 {
  font-size: 1rem; font-weight: 600;
  color: var(--color-text-primary);
  letter-spacing: -0.01em;
  margin-top: 0.25rem; margin-bottom: 0.5rem;
}
p {
  font-size: 0.875rem; line-height: 1.55;
  color: var(--color-text-secondary);
  margin-bottom: 0.85rem;
}
p strong { color: var(--color-text-primary); font-weight: 600; }
form { display: flex; flex-direction: column; gap: 0.75rem; }
form label {
  display: flex; flex-direction: column; gap: 0.375rem;
  font-size: 0.72rem; font-weight: 600;
  letter-spacing: 0.08em; text-transform: uppercase;
  color: var(--color-text-muted);
}
input[type="text"] {
  width: 100%; font-size: 1.5rem; letter-spacing: 0.5rem;
  text-align: center;
  font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace;
  font-weight: 500;
  padding: 0.75rem 0.5rem;
  background: var(--color-bg-surface);
  color: var(--color-text-primary);
  border: 1px solid var(--color-border);
  border-radius: 0.625rem;
  transition: border-color 150ms, box-shadow 150ms;
}
input[type="text"]::placeholder { color: var(--color-text-muted); }
input[type="text"]:focus {
  outline: none;
  border-color: var(--color-text-accent);
  box-shadow: 0 0 0 3px color-mix(in srgb, var(--color-text-accent) 16%, transparent);
}
button.primary, a.button {
  display: inline-flex; align-items: center; justify-content: center;
  gap: 0.5rem; width: 100%;
  background: var(--color-text-primary);
  color: var(--color-bg-surface);
  border: 1px solid transparent;
  border-radius: 0.75rem;
  padding: 0.875rem 1.25rem;
  font-weight: 600; font-size: 1rem;
  text-decoration: none; cursor: pointer;
  transition: opacity 150ms;
}
button.primary:hover, a.button:hover { opacity: 0.92; }
button.primary:active, a.button:active { opacity: 0.8; }
.error {
  font-size: 0.875rem;
  color: var(--color-recording);
  margin-bottom: 0.5rem;
}
.hint {
  font-size: 0.85rem; line-height: 1.55;
  color: var(--color-text-secondary);
  background: var(--color-bg-raised);
  border: 1px solid var(--color-border-dim);
  border-radius: 0.625rem;
  padding: 0.75rem 0.875rem;
  margin-top: 0.75rem;
}
.hint code {
  font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace;
  font-size: 0.85em;
  background: var(--color-bg-surface);
  color: var(--color-text-primary);
  padding: 1px 5px; border-radius: 4px;
  border: 1px solid var(--color-border-dim);
}
"""


_CAPTIVE_SIGNIN_HTML = (
    """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#f5f1e8">
<title>Meeting Scribe - Sign in</title>
<style>
"""
    + _CAPTIVE_BASE_CSS
    + """\
</style>
</head>
<body>
<main>
  <header class="step-indicator">
    <span class="product">Meeting Scribe</span>
    <span>Sign in</span>
  </header>
  <h1>Join the meeting</h1>
  <p class="lede">
    Enter the 4-digit PIN the meeting host shared with you. The PIN
    is shown on the host's screen in the admin panel.
  </p>

  <section class="section">
    <h2>Guest PIN</h2>
    <!--GUEST_ERR_SLOT-->
    <form method="POST" action="/captive/guest-pin" autocomplete="off">
      <label for="pin">
        4-digit PIN
        <input id="pin" name="pin" type="text"
               inputmode="numeric" pattern="[0-9]{4}"
               maxlength="4" minlength="4" required
               placeholder="0000" autocomplete="off">
      </label>
      <button type="submit" class="primary">Join as guest</button>
    </form>
  </section>

  <section class="section">
    <h2>Running this meeting?</h2>
    <p>If you're the host, open the admin sign-in page in your phone's
    real browser. You'll see a <strong>"Not Secure"</strong> warning
    the first time, since the appliance uses a self-signed certificate
    on the local network &mdash; choose to continue to the site.</p>
    <a class="button" href="{{CANONICAL}}/auth"
       target="_blank" rel="noopener noreferrer">
      Open admin sign-in
    </a>
  </section>
</main>
</body>
</html>
"""
)


_CAPTIVE_GUEST_SUCCESS_HTML = (
    """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#f5f1e8">
<title>Success</title>
<style>
"""
    + _CAPTIVE_BASE_CSS
    + """\
.success-badge {
  width: 56px; height: 56px;
  margin: 0 auto 1.25rem;
  border-radius: 999px;
  background: color-mix(in srgb, #16a34a 14%, transparent);
  display: flex; align-items: center; justify-content: center;
  color: #16a34a;
}
.success-badge svg { width: 28px; height: 28px; stroke-width: 2.5; }
.next-steps {
  list-style: none;
  margin: 1.25rem 0 0;
  padding: 0;
  background: var(--color-bg-raised);
  border: 1px solid var(--color-border-dim);
  border-radius: 0.75rem;
  overflow: hidden;
}
.next-steps li {
  padding: 0.85rem 1rem;
  font-size: 0.9rem; line-height: 1.5;
  color: var(--color-text-secondary);
  border-top: 1px solid var(--color-border-dim);
}
.next-steps li:first-child { border-top: 0; }
.next-steps strong { color: var(--color-text-primary); font-weight: 600; }
.next-steps code {
  font-family: ui-monospace, 'SF Mono', Menlo, Consolas, monospace;
  font-size: 0.85em;
  background: var(--color-bg-surface);
  color: var(--color-text-primary);
  padding: 1px 5px; border-radius: 4px;
  border: 1px solid var(--color-border-dim);
}
</style>
</head>
<body>
<main>
  <header class="step-indicator">
    <span class="product">Meeting Scribe</span>
    <span>Connected</span>
  </header>
  <div class="success-badge" aria-hidden="true">
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor"
         stroke-linecap="round" stroke-linejoin="round">
      <path d="M5 12.5l4.5 4.5 9.5-10"/>
    </svg>
  </div>
  <h1>You're signed in</h1>
  <p class="lede">
    Tap the button below to open the live meeting in your browser. The
    sign-in screen can stay open in the background.
  </p>
  <a class="button" href="{{MDNS_ORIGIN}}/"
     target="_blank" rel="noopener noreferrer">
    Open meeting
  </a>
  <ol class="next-steps">
    <li><strong>Tap Done</strong> at the top right of this sign-in
      sheet when you're ready to close it.</li>
    <li>If the button doesn't open your browser, paste
      <code>{{MDNS_ORIGIN}}/</code> into your browser's address bar. You
      may see a one-time <strong>"Not Secure"</strong> warning - choose
      to continue to the site.</li>
  </ol>
</main>
<!--
iOS Captive Network Assistant accepts ``<title>Success</title>`` as
a captive-complete signal, so the Done button (blue tick) appears in
the top-right as soon as this page renders. No JS-driven navigation
needed - keeping the user on this page lets them tap the meeting
link with target="_blank" to launch Safari, which can click through
the self-signed cert (the CNA WebView itself cannot).
-->
</body>
</html>
"""
)
