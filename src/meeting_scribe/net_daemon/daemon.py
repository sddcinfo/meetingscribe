"""Network daemon entry point.

Boot sequence (strictly ordered):

  1. Initialise admin cookie signer (shared with the main service via
     persistent files under ``~/.config/meeting-scribe/``).
  2. Synchronous ``boot_reconcile()`` - sweep foreign profiles, bring
     the AP up. Returns only after ``10.42.0.1`` is live on
     ``wlP9s9``.
  3. Open the two listening sockets (FREEBIND + retry).
  4. Build the uvicorn instances + serve both apps.
  5. Once both servers are ``.started``, send ``READY=1`` to systemd.
  6. Spawn background tasks (reconcile loop + WGCF watchdog).

Shutdown (SIGTERM): cancel the reconcile loop, drain the uvicorn
servers within ``TimeoutStopSec=10``, exit cleanly. **Do NOT** call
``wan_down`` or ``wifi_down`` - the AP stays up across a daemon
restart so phones don't drop their association.
"""

from __future__ import annotations

import asyncio
import logging
import signal
import sys
from pathlib import Path

from meeting_scribe.net_daemon import http_server, reconciler
from meeting_scribe.runtime.net import _notify_systemd
from meeting_scribe.server_support.admin_auth_init import configure_admin_signer

logger = logging.getLogger(__name__)

_RECONCILE_INTERVAL_S = 30.0
_WARP_BOOT_TEARDOWN_RETRIES = 3


async def _reconcile_loop(stop: asyncio.Event) -> None:
    """Defensive 30s reconcile tick.

    Calls ``reconciler.reconcile_once()`` until ``stop`` is set. Each
    tick is best-effort - a transient failure (NM polkit hiccup, iw
    timeout) logs and continues; the next tick will retry. The AP
    bring-up's idempotent fast-path means a no-drift state is a no-op
    here.
    """
    while not stop.is_set():
        try:
            summary = await reconciler.reconcile_once()
            logger.debug("reconcile: %s", summary)
            # If actions were taken, surface them at info level so the
            # journal shows what the daemon corrected.
            if summary.get("actions"):
                logger.info("reconcile took actions: %s", summary["actions"])
            # If the boot teardown couldn't confirm WARP down, keep
            # re-attempting until the wired-LAN return path is clear.
            await _retry_warp_teardown_if_degraded()
        except Exception:
            logger.exception("reconcile_once raised - continuing")
        try:
            await asyncio.wait_for(stop.wait(), timeout=_RECONCILE_INTERVAL_S)
        except TimeoutError:
            continue


async def _wgcf_watchdog_task() -> None:
    """Single-shot WGCF autoconnect enforcement; same as lifespan's
    fire-and-forget but owned by the daemon."""
    await reconciler.wgcf_watchdog_once()


async def _retry_warp_teardown_if_degraded() -> None:
    """Reconcile-tick retry: if the boot teardown couldn't confirm WARP
    down, try again. No-op in the normal case (flag clear)."""
    from meeting_scribe import wifi_wan
    from meeting_scribe.runtime import state

    if not getattr(state, "warp_boot_teardown_degraded", False):
        return
    result = await wifi_wan.ensure_warp_down()
    if result.get("down"):
        state.warp_boot_teardown_degraded = False
        try:
            latch = _warp_teardown_latch()
            latch.parent.mkdir(parents=True, exist_ok=True)
            latch.write_text("1\n")
        except OSError:
            pass
        logger.info("net daemon: WARP teardown succeeded on reconcile retry")


def _boot_id() -> str:
    """The kernel boot_id - stable within a boot, fresh after reboot."""
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip() or "unknown"
    except OSError:
        return "unknown"


def _warp_teardown_latch() -> Path:
    """Per-boot sentinel under ``/run`` (tmpfs, cleared each boot - the
    boot_id suffix is belt-and-suspenders)."""
    return Path(f"/run/meeting-scribe/wgcf-boot-teardown.{_boot_id()}")


async def _warp_boot_teardown() -> None:
    """Once per BOOT, guarantee WARP is down so it cannot hijack the
    wired-LAN return path (the box's SYN-ACKs must not route into the
    tunnel). Latched by boot_id: if this boot already ran the teardown,
    skip it - an operator's intentional mid-session ``warp up`` must
    survive a daemon crash/restart within the same boot.

    Synchronous (runs before listeners bind / READY=1) and retried. On
    persistent failure it sets ``state.warp_boot_teardown_degraded`` and
    returns rather than crashing startup: the AP + admin surfaces must
    still come up so the operator can intervene. The reconcile loop
    re-attempts while the flag is set.
    """
    from meeting_scribe import wifi_wan
    from meeting_scribe.runtime import state

    latch = _warp_teardown_latch()
    if latch.exists():
        logger.info("net daemon: WARP boot-teardown already ran this boot - leaving WARP as-is")
        state.warp_boot_teardown_degraded = False
        return

    result: dict = {}
    for attempt in range(1, _WARP_BOOT_TEARDOWN_RETRIES + 1):
        result = await wifi_wan.ensure_warp_down()
        if result.get("down"):
            break
        logger.warning(
            "net daemon: WARP boot-teardown attempt %d/%d not yet confirmed down: %s",
            attempt,
            _WARP_BOOT_TEARDOWN_RETRIES,
            result,
        )
        await asyncio.sleep(0.5)

    if result.get("down"):
        state.warp_boot_teardown_degraded = False
        try:
            latch.parent.mkdir(parents=True, exist_ok=True)
            latch.write_text("1\n")
        except OSError as exc:
            logger.warning("net daemon: could not write WARP teardown latch: %s", exc)
        if result.get("residue_cleared"):
            logger.info("net daemon: WARP off at boot (cleared=%s)", result["residue_cleared"])
    else:
        state.warp_boot_teardown_degraded = True
        logger.error(
            "net daemon: WARP could NOT be confirmed down at boot - the wired LAN may be "
            "hijacked. Retrying on the reconcile tick; `sddc gb10 warp down` will also clear it."
        )


def _install_signal_handlers(loop: asyncio.AbstractEventLoop, stop: asyncio.Event) -> None:
    """SIGTERM / SIGINT → set ``stop`` so the reconcile loop exits.

    SIGHUP is intentionally NOT a config reload here - the daemon has
    no in-memory config to reload (everything lives in
    ``settings.json`` which is mtime-cache-invalidated).
    """

    def _handler() -> None:
        logger.info("net daemon: shutdown signal received")
        stop.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, _handler)


async def serve() -> int:
    """Daemon ``serve`` subcommand entry point.

    Returns the process exit code. ``0`` on clean SIGTERM, non-zero
    on hard failure during boot (caller - systemd - will then
    re-launch us via ``Restart=on-failure``).
    """
    # Step 1: admin auth - must happen BEFORE we build admin_app so
    # the bootstrap routes can read the signer from state. Then claim
    # the box headlessly (idempotent): write any missing
    # admin-password-hmac / guest-pin-hmac / setup-complete so :4443
    # sign-in works the instant the listener binds - no /setup wizard,
    # no dependency on the slow :443 main service.
    try:
        configure_admin_signer()
        from meeting_scribe import setup_state
        from meeting_scribe.runtime import state

        setup_state.ensure_claimed(admin_secret=state._terminal_admin_secret.secret)
    except Exception as exc:
        logger.error("net daemon: admin signer init / claim failed: %s", exc)
        return 1

    # Step 1.5: guarantee WARP is OFF at boot (once per boot, latched) so
    # it can't hijack the wired-LAN return path. Synchronous + retried,
    # BEFORE listeners/READY. Fail-open (sets a degraded flag, never
    # crashes startup) so the admin surfaces still come up.
    await _warp_boot_teardown()

    # Step 2: synchronous AP bring-up. The http listeners cannot bind
    # before 10.42.0.1 exists on the iface.
    try:
        await reconciler.boot_reconcile()
    except Exception as exc:
        logger.error("net daemon: boot_reconcile failed: %s", exc)
        return 1

    # Step 3: TLS cert sanity + open the listening sockets.
    try:
        http_server.assert_tls_certs_present()
        captive_sockets, admin_sockets = http_server.build_listeners()
        wan_ops_sockets = http_server.build_wan_ops_listener()
    except Exception as exc:
        logger.error("net daemon: listener startup failed: %s", exc)
        return 1

    # Step 4-6: serve. The on_ready callback below fires when BOTH
    # uvicorn instances report .started; that's when we tell systemd
    # we're healthy AND spawn the reconcile loop + WGCF watchdog.
    stop = asyncio.Event()
    _install_signal_handlers(asyncio.get_event_loop(), stop)

    background: list[asyncio.Task] = []

    def _on_ready() -> None:
        _notify_systemd("READY=1\n")
        background.append(asyncio.create_task(_reconcile_loop(stop), name="reconcile-loop"))
        background.append(asyncio.create_task(_wgcf_watchdog_task(), name="wgcf-watchdog"))
        logger.info("net daemon: READY (background tasks spawned)")

    try:
        await http_server.serve_listeners(
            captive_sockets,
            admin_sockets,
            wan_ops_sockets=wan_ops_sockets,
            on_ready=_on_ready,
            stop=stop,
        )
    finally:
        stop.set()
        for t in background:
            t.cancel()
        # Drain - give background tasks the same 10s budget as
        # uvicorn's shutdown. Don't propagate cancellation errors.
        if background:
            await asyncio.gather(*background, return_exceptions=True)
        for s in captive_sockets + admin_sockets + wan_ops_sockets:
            try:
                s.close()
            except OSError:
                pass

    return 0


def main(argv: list[str] | None = None) -> int:
    """``python -m meeting_scribe.net_daemon`` entry point.

    Single subcommand for now: ``serve``. Kept as a dispatch so
    future ops (``status``, ``reconcile-once``) can land without
    breaking the systemd ExecStart contract.
    """
    args = argv if argv is not None else sys.argv[1:]
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if not args or args[0] == "serve":
        return asyncio.run(serve())
    if args[0] in ("--help", "-h", "help"):
        print("Usage: python -m meeting_scribe.net_daemon serve")
        return 0
    print(f"unknown subcommand: {args[0]!r}", file=sys.stderr)
    return 2
