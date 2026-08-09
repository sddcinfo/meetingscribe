"""Loopback admin client the display sidecar uses to apply GO3 button actions.

The sidecar runs on the appliance itself and, in response to a physical button
press, drives state-changing admin endpoints (display-mode cycle, TTS toggle,
brightness/volume by delta). It reuses the CLI's admin-auth pattern: one
long-lived cookie jar + urllib opener against the canonical AP-IP HTTPS
listener, with a permissive TLS context (the leaf is self-signed, pinned by SAN
not CA).

Production fails closed on CSRF: every state-changing ``/api/admin/*`` request,
including ``/authorize``, is rejected without an allow-listed ``Origin`` header,
and urllib sends none, so this client sets the exact canonical Origin on
authorize AND every POST. The canonical origin is the AP-IP HTTPS base, which is
one of the two entries production configures in ``SCRIBE_CANONICAL_ORIGINS``.

Everything here is best-effort: a network, auth, or status failure is logged and
swallowed (``post_json`` returns None), never raised into the sidecar's
supervised worker.
"""

from __future__ import annotations

import asyncio
import http.cookiejar
import json
import logging
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request

from meeting_scribe.cli._common import AP_IP, DEFAULT_PORT

logger = logging.getLogger(__name__)

# Sentinel: the POST came back 401/403, so the caller reauthorizes once + retries.
_REAUTH = object()

# HTTP statuses an admin mutation may legitimately answer with.
_OK_STATUSES = frozenset({200, 201, 202, 204})


class ServerControlClient:
    """One long-lived admin cookie session for the sidecar's gesture actions."""

    def __init__(
        self, *, host: str = AP_IP, port: int = DEFAULT_PORT, timeout_s: float = 5.0
    ) -> None:
        self._base = f"https://{host}:{port}"
        # The canonical Origin the middleware allow-lists for state-changing
        # admin requests (urllib never adds an Origin, so we set it ourselves).
        # A browser on the default HTTPS port sends the port-less origin, and
        # that is the value an allowlist MUST contain for the real admin UI to
        # work, so it is the robust choice if enforcement is ever enabled. Only a
        # non-default port (e.g. a dev :8080) carries an explicit port.
        self._origin = f"https://{host}" if port == 443 else f"https://{host}:{port}"
        self._timeout_s = timeout_s
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        self._jar = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=ctx),
            urllib.request.HTTPCookieProcessor(self._jar),
        )

    async def post_json(self, path: str, body: dict) -> dict | None:
        """POST a JSON body to an admin endpoint; return parsed JSON, best-effort.

        Runs the blocking urllib call off the event loop. Reauthorizes ONCE on a
        401/403 then retries, validates the HTTP status, and never raises: on any
        failure it logs and returns None.
        """
        try:
            return await asyncio.to_thread(self._post_json_blocking, path, body)
        except Exception:
            logger.exception("server control POST %s failed", path)
            return None

    async def get_json(self, path: str) -> dict | None:
        """GET an admin endpoint; return parsed JSON, best-effort.

        The read mirror of :meth:`post_json`, for admin-only reads (the sidecar
        pulls the slide notes this way, since that route is now admin-gated and
        the loopback view WS cannot). Same cookie jar + canonical Origin +
        reauthorize-once-on-401/403 shape, run off the event loop, and it never
        raises: on any failure it logs and returns None.
        """
        try:
            return await asyncio.to_thread(self._get_json_blocking, path)
        except Exception:
            logger.exception("server control GET %s failed", path)
            return None

    def _post_json_blocking(self, path: str, body: dict) -> dict | None:
        result = self._try_post(path, body)
        if result is _REAUTH:
            if self._authorize():
                result = self._try_post(path, body)
            if result is _REAUTH:
                logger.warning("server control POST %s: unauthorized after reauth", path)
                return None
        return result if isinstance(result, dict) else None

    def _get_json_blocking(self, path: str) -> dict | None:
        result = self._try_get(path)
        if result is _REAUTH:
            if self._authorize():
                result = self._try_get(path)
            if result is _REAUTH:
                logger.warning("server control GET %s: unauthorized after reauth", path)
                return None
        return result if isinstance(result, dict) else None

    def _try_get(self, path: str):
        req = urllib.request.Request(  # noqa: S310 - fixed loopback https base
            self._base + path,
            method="GET",
            headers={"Origin": self._origin},
        )
        try:
            with self._opener.open(req, timeout=self._timeout_s) as resp:
                status = getattr(resp, "status", None)
                if status not in _OK_STATUSES:
                    logger.warning("server control GET %s: status %s", path, status)
                    return None
                raw = resp.read()
                if not raw:
                    return {}
                if "json" not in resp.headers.get("content-type", ""):
                    return {}
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                return _REAUTH
            logger.warning("server control GET %s: HTTP %s", path, exc.code)
            return None

    def _try_post(self, path: str, body: dict):
        data = json.dumps(body).encode()
        req = urllib.request.Request(  # noqa: S310 - fixed loopback https base
            self._base + path,
            data=data,
            method="POST",
            headers={"Content-Type": "application/json", "Origin": self._origin},
        )
        try:
            with self._opener.open(req, timeout=self._timeout_s) as resp:
                status = getattr(resp, "status", None)
                if status not in _OK_STATUSES:
                    logger.warning("server control POST %s: status %s", path, status)
                    return None
                raw = resp.read()
                if not raw:
                    return {}
                if "json" not in resp.headers.get("content-type", ""):
                    return {}
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                return _REAUTH
            logger.warning("server control POST %s: HTTP %s", path, exc.code)
            return None

    def _authorize(self) -> bool:
        """POST the admin password to /authorize with the canonical Origin.

        The mint function (``_effective_admin_password``) is the same source the
        CLI's auto-auth uses, so a custom operator password or the deterministic
        default both work. An explicit ``SCRIBE_ADMIN_PASSWORD`` overrides it (and
        lets a test avoid the on-box password lookup entirely).
        """
        password = os.environ.get("SCRIBE_ADMIN_PASSWORD")
        if not password:
            from meeting_scribe.setup_state import _effective_admin_password

            password = _effective_admin_password()
        body = urllib.parse.urlencode({"password": password}).encode()
        req = urllib.request.Request(  # noqa: S310 - fixed loopback https base
            self._base + "/api/admin/authorize",
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": self._origin,
            },
        )
        try:
            with self._opener.open(req, timeout=self._timeout_s) as resp:
                return getattr(resp, "status", None) in (200, 303)
        except urllib.error.HTTPError as exc:
            logger.warning("server control authorize failed: HTTP %s", exc.code)
            return False
        except Exception:
            logger.exception("server control authorize error")
            return False
