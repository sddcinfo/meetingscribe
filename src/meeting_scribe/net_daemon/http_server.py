"""HTTP listener wiring for the network daemon.

Two listeners on the AP IP:

  - ``10.42.0.1:80`` - captive HTTP sub-app (existing
    ``hotspot.captive_http_app.build_captive_http_app()``). Always
    serves the OS captive probes + the guest-PIN form so phones get a
    proper sign-in page even while ``meeting-scribe.service`` is still
    blocked on k3s.

  - ``10.42.0.1:8443`` - HTTPS admin shell (``net_daemon.admin_app``)
    + the WAN/WARP REST surface. Uses the same self-signed cert as
    the main service (the cert SAN already covers ``10.42.0.1``;
    port doesn't matter for TLS validation).

Both sockets are created with ``IP_FREEBIND`` (mirrors the main
service's pattern) so the bind succeeds even in the tiny window
between ``_bring_up_ap`` returning and NM publishing the address
on the iface. Plus a 3x retry with 1 s backoff on
``EADDRNOTAVAIL`` as belt-and-braces - the daemon's
``boot_reconcile()`` is supposed to make this window empty, but
hardware racing is a thing.
"""

from __future__ import annotations

import asyncio
import errno
import logging
import socket
from pathlib import Path

import uvicorn

from meeting_scribe.runtime.net import _make_tcp_socket, _NoSignalServer

logger = logging.getLogger(__name__)

# AP IP - pulled from wifi.py so a future regdomain/IP change updates
# in one place. Lazy import to avoid the heavy wifi module at this
# layer; it's a constant.
_AP_IP = "10.42.0.1"
_HTTP_PORT = 80
# 4443 (alt-HTTPS) instead of 8443 because ``autosre.dropbox.proxy``
# already binds ``0.0.0.0:8443`` on this appliance - a 10.42.0.1:8443
# bind would fail with EADDRINUSE. 4443 is the common alt-HTTPS port
# (Plex / Cisco / etc.) and is verified free.
_HTTPS_PORT = 4443

# Loopback-only WAN ops listener (the :4443 cutover keeps WAN here; the
# standalone admin console reverse-proxies to it). Bound to 127.0.0.1 with no
# TLS: the loopback bind is the trust boundary on a single-tenant box. Enabled
# by SCRIBE_NET_WAN_OPS=1; the port is fixed so the console can target it without
# a second env var to keep in sync.
_WAN_OPS_HOST = "127.0.0.1"
_WAN_OPS_PORT = 4480

_PROJECT_ROOT = Path(__file__).resolve().parents[3]
_TLS_KEY = _PROJECT_ROOT / "certs" / "key.pem"
_TLS_CERT = _PROJECT_ROOT / "certs" / "cert.pem"

# The two TRANSIENT bind races worth retrying rather than bouncing the daemon:
#   EADDRNOTAVAIL - the AP IP (10.42.0.1) is not on the iface yet (boot / NM flap).
#   EADDRINUSE    - the captive :80 is still being released across a splat <-> scribe
#                   handoff (e.g. splatfarm-captive's socket lingering as the net
#                   daemon comes back). Without this, a single transient squatter
#                   made the net daemon fail fast and trip its systemd start-limit,
#                   killing the captive for the whole boot (see splatfarm-captive
#                   boot-race fix). Anything else (permission denied, etc.) is not
#                   race-fixable and re-raises immediately.
_RETRYABLE_BIND_ERRNOS = {errno.EADDRNOTAVAIL, errno.EADDRINUSE}


def _bind_with_retry(
    host: str,
    port: int,
    *,
    attempts: int = 3,
    backoff_s: float = 1.0,
) -> socket.socket:
    """Create a FREEBIND-enabled listening socket; retry the transient bind races.

    ``IP_FREEBIND`` should make the EADDRNOTAVAIL case unconditional, but kernels
    disagree on edge cases (network namespace transitions, NM iface flapping
    during boot), and a captive handoff can leave :80 briefly EADDRINUSE. Three
    attempts at 1 s apart cover the realistic races without bouncing the whole
    daemon; a genuinely persistent conflict still fails after the budget.
    """
    last_exc: OSError | None = None
    for i in range(attempts):
        try:
            return _make_tcp_socket(host, port, freebind=True)
        except OSError as exc:
            last_exc = exc
            # Only the transient races (see _RETRYABLE_BIND_ERRNOS) are worth
            # retrying; everything else re-raises rather than waste the budget.
            if exc.errno not in _RETRYABLE_BIND_ERRNOS:
                raise
            logger.warning(
                "bind %s:%d attempt %d/%d failed (errno=%d, %s) - retrying in %.1fs",
                host,
                port,
                i + 1,
                attempts,
                exc.errno,
                exc.strerror,
                backoff_s,
            )
            # Sync sleep - http_server.start() is called from the
            # daemon's event loop init, but only after boot_reconcile
            # returns, so a brief sync sleep here is fine.
            import time

            time.sleep(backoff_s)
    assert last_exc is not None
    raise last_exc


def build_listeners() -> tuple[list[socket.socket], list[socket.socket]]:
    """Open the two listening sockets. Returns (captive_sockets, admin_sockets).

    Asymmetric binding (matches the main service's pattern):

      - **Captive HTTP** binds the AP IP only (``10.42.0.1:80``). The
        captive-portal flow is meaningful only for phones connected
        to the AP; LAN users have no reason to hit this surface, and
        widening it would invite cross-iface conflicts on a busy box.

      - **Admin HTTPS** binds ``0.0.0.0:4443`` so the operator can
        reach the daemon from EITHER the AP (``https://10.42.0.1:4443``)
        OR a LAN host (``https://<lan-ip>:4443``). Mirrors the main
        service's ``0.0.0.0:443`` policy - cookie HMAC is the gate,
        not the source IP (see ``server_support.admin_guard``
        docstring).

    Both sockets use ``IP_FREEBIND``: for the AP-IP captive listener,
    so a transient "10.42.0.1 not on iface yet" race during boot
    doesn't fail the bind; for the 0.0.0.0 admin listener, it's a
    no-op (FREEBIND only matters when binding a non-wildcard host
    that isn't yet assigned) but the seam stays.

    Done before either uvicorn server is constructed so we can fail
    fast if a bind genuinely can't succeed - by the time this is
    called, ``boot_reconcile()`` has already brought the AP up, so
    EADDRNOTAVAIL is rare.
    """
    # Radio mutual-exclusivity: if splatfarm has claimed the shared MT7925 radio
    # it owns the AP + captive :80, so do NOT bind it (defense in depth; the
    # ExecCondition normally keeps the daemon from starting at all in that case).
    from meeting_scribe import radio_claim

    if radio_claim.splat_owns_radio():
        logger.info(
            "net daemon: captive :80 ceded to splatfarm (radio-claimed); not binding %s:%d",
            _AP_IP,
            _HTTP_PORT,
        )
        captive_sockets: list[socket.socket] = []
    else:
        captive_sockets = [_bind_with_retry(_AP_IP, _HTTP_PORT)]
    if _admin_disabled():
        # Cutover: the standalone GB10 admin console (sddc gb10 admin) owns
        # :4443 instead. The net daemon keeps the AP + captive :80 + reconcile;
        # it just does not bind the admin port. See SCRIBE_NET_DISABLE_ADMIN.
        logger.info("net daemon: admin :4443 listener disabled (SCRIBE_NET_DISABLE_ADMIN=1)")
        return captive_sockets, []
    admin_sockets = [_bind_with_retry("0.0.0.0", _HTTPS_PORT)]  # noqa: S104
    return captive_sockets, admin_sockets


def _admin_disabled() -> bool:
    """True when the net daemon must NOT bind the :4443 admin listener.

    Set during the :4443 cutover so the standalone GB10 admin console can own
    :4443. The AP, captive :80, and the reconcile loop are unaffected.
    """
    import os

    return os.environ.get("SCRIBE_NET_DISABLE_ADMIN") == "1"


def _wan_ops_enabled() -> bool:
    """True when the daemon should serve the loopback-only WAN ops listener.

    Enabled (with SCRIBE_NET_DISABLE_ADMIN) during the :4443 cutover so the
    standalone admin console can reverse-proxy WAN ops to the net daemon, which
    keeps the live STA/AP/portal state.
    """
    import os

    return os.environ.get("SCRIBE_NET_WAN_OPS") == "1"


def build_wan_ops_listener() -> list[socket.socket]:
    """Open the loopback WAN ops socket, or return [] when disabled."""
    if not _wan_ops_enabled():
        return []
    sock = _bind_with_retry(_WAN_OPS_HOST, _WAN_OPS_PORT)
    logger.info("net daemon: WAN ops listener on http://%s:%d", _WAN_OPS_HOST, _WAN_OPS_PORT)
    return [sock]


def assert_tls_certs_present() -> None:
    """Fail fast if the cert pair is missing.

    Same cert as ``server.py`` uses on :443 - the SAN covers
    ``10.42.0.1`` so port 8443 is fine. If the cert isn't there,
    ``meeting-scribe setup`` hasn't been run yet (or the cert path
    was relocated); raise a clear message rather than letting uvicorn
    fail with a cryptic SSL error.
    """
    if not (_TLS_KEY.exists() and _TLS_CERT.exists()):
        raise RuntimeError(
            f"net daemon: TLS certs missing - expected {_TLS_KEY} and {_TLS_CERT}. "
            "Run `meeting-scribe setup` from the main service to generate them."
        )


async def serve_listeners(
    captive_sockets, admin_sockets, *, wan_ops_sockets=None, on_ready=None, stop=None
) -> None:
    """Run the uvicorn instances concurrently until ``stop`` fires.

    ``stop`` is the daemon's shutdown ``asyncio.Event`` (set by the
    SIGTERM/SIGINT handler daemon.py installs). When it fires we flip
    ``should_exit`` on every server and let the shutdown drain
    naturally. Without this wiring nothing ever told uvicorn to exit:
    ``systemctl stop`` hung the full TimeoutStopSec and got SIGKILLed.
    ``stop=None`` (tests / legacy callers) preserves the old
    run-until-a-listener-dies behavior.

    ``on_ready`` is a callable invoked once BOTH servers report
    ``.started`` - that's when systemd should get ``READY=1``.
    """
    # The captive :80 listener is optional: when splatfarm owns the shared radio
    # build_listeners() cedes :80 and captive_sockets is empty, so we skip it
    # (mirrors the optional admin/wan-ops listeners below).
    captive_server = None
    captive_task = None
    if captive_sockets:
        from meeting_scribe.hotspot.captive_http_app import build_captive_http_app

        captive_config = uvicorn.Config(
            build_captive_http_app(),
            log_level="info",
            lifespan="off",
        )
        captive_server = _NoSignalServer(captive_config)
        captive_task = asyncio.create_task(
            captive_server.serve(sockets=captive_sockets),
            name="net-daemon-captive",
        )

    # The admin :4443 listener is optional: during the cutover the standalone
    # GB10 admin console owns :4443 and admin_sockets is empty here.
    admin_server = None
    admin_task = None
    if admin_sockets:
        from meeting_scribe.net_daemon.admin_app import build_admin_app

        admin_config = uvicorn.Config(
            build_admin_app(),
            log_level="info",
            ssl_keyfile=str(_TLS_KEY),
            ssl_certfile=str(_TLS_CERT),
            lifespan="off",
            ws_ping_interval=20,
            ws_ping_timeout=45,
        )
        admin_server = _NoSignalServer(admin_config)
        admin_task = asyncio.create_task(
            admin_server.serve(sockets=admin_sockets),
            name="net-daemon-admin",
        )

    # The loopback WAN ops listener (no TLS) is served only during the cutover,
    # so the standalone console can reverse-proxy /api/admin/wan/* to it.
    wan_ops_server = None
    wan_ops_task = None
    if wan_ops_sockets:
        from meeting_scribe.net_daemon.admin_app import build_wan_ops_app

        wan_ops_config = uvicorn.Config(build_wan_ops_app(), log_level="info", lifespan="off")
        wan_ops_server = _NoSignalServer(wan_ops_config)
        wan_ops_task = asyncio.create_task(
            wan_ops_server.serve(sockets=wan_ops_sockets),
            name="net-daemon-wan-ops",
        )

    tasks = [t for t in (captive_task, admin_task, wan_ops_task) if t is not None]
    servers = [s for s in (captive_server, admin_server, wan_ops_server) if s is not None]

    # Wait for every active server's .started to flip before signalling READY.
    while not all(s.started for s in servers):
        if any(t.done() for t in tasks):
            for s in servers:
                s.should_exit = True
            await asyncio.gather(*tasks, return_exceptions=True)
            raise RuntimeError("net daemon: a listener died during startup")
        await asyncio.sleep(0.05)

    logger.info(
        "net daemon listeners ready: captive=http://%s:%d admin=%s",
        _AP_IP,
        _HTTP_PORT,
        f"https://0.0.0.0:{_HTTPS_PORT}" if admin_task is not None else "disabled",
    )
    if on_ready is not None:
        try:
            on_ready()
        except Exception:
            logger.exception("on_ready callback raised")

    # Hold here until the stop event (SIGTERM/SIGINT) or until a uvicorn
    # exits on its own - either implies the whole daemon should come down.
    try:
        stop_task = (
            asyncio.create_task(stop.wait(), name="net-daemon-stop-watch")
            if stop is not None
            else None
        )
        waiters = [*tasks, stop_task] if stop_task is not None else list(tasks)
        if not waiters:
            # Every listener disabled and no stop event - nothing to serve.
            return
        done, _pending = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        if stop_task is not None:
            if stop_task in done:
                logger.info("net daemon: stop event set - draining HTTP listeners")
            else:
                stop_task.cancel()
        # Graceful drain: flip should_exit, then let every serve() return.
        for s in servers:
            s.should_exit = True
        await asyncio.gather(*tasks)
    finally:
        for s in servers:
            s.should_exit = True
