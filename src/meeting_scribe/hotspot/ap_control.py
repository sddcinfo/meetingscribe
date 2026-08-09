"""Captive-portal lifecycle + hotspot-firewall wrappers.

Post 2026-05-26 meeting-mode strip: the AP has a single fixed-SSID
``admin`` posture (set up at boot via ``runtime.lifespan``) and never
rotates per-meeting. The previous ``_start_wifi_ap`` /
``_stop_wifi_ap`` rotation orchestrator + its observability state
(``get_last_rotation_state``, ``_LAST_ROTATED_MEETING_ID``, etc.) is
gone - there is nothing meeting-scoped to rotate or measure.

What remains here:

* Captive-portal subprocess plumbing (``_start_captive_portal``,
  ``_stop_captive_portal``, ``_reap_orphan_captive_portals``,
  ``_write_hotspot_state``). Kept synchronous reaper for the cold
  boot path before the asyncio loop comes up.
* Firewall wrappers (``_apply_hotspot_firewall``,
  ``_remove_hotspot_firewall``) - thin async wrappers around the
  ``wifi.py`` rule emitter.

Primitives (``_wifi._run_nmcli_sync``, ``_wifi._nmcli_*``, etc.) live
in ``meeting_scribe.wifi`` and are imported here. ``wifi.py`` is the
canonical home per the wifi-port memory.
"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import tempfile as _tempfile
from pathlib import Path

from meeting_scribe import wifi as _wifi

# Re-export wifi.py constants used in this module's hot path. Functions
# stay accessed via ``_wifi.X`` so monkeypatch on ``meeting_scribe.wifi.X``
# affects both ap_control's calls and wifi's own internal calls.
AP_CON_NAME = _wifi.AP_CON_NAME
AP_IP = _wifi.AP_IP
HOTSPOT_STATE_FILE = _wifi.HOTSPOT_STATE_FILE

logger = logging.getLogger(__name__)


async def _write_hotspot_state() -> None:
    """Sync the hotspot state file from live nmcli.

    Async wrapper around ``_wifi._write_hotspot_state_sync`` for
    existing callers. New code can call the sync helper directly.
    """
    loop = asyncio.get_event_loop()
    if await loop.run_in_executor(None, _wifi._write_hotspot_state_sync):
        logger.info("Hotspot state synced from live nmcli")
    else:
        logger.debug("Hotspot state sync: no change or failure")


SCRIPTS_DIR = Path(__file__).resolve().parent.parent.parent / "scripts"
# PR2: TMPDIR-honoring (was hardcoded to /tmp/...).

CAPTIVE_PID_80 = Path(_tempfile.gettempdir()) / "meeting-captive-80.pid"
# Stale PID file from the deleted port-443 TLS redirector. Kept as a
# constant only so _stop_captive_portal() can reap it on upgrade; nothing
# writes to it anymore. Safe to delete once all live hosts have cycled.
CAPTIVE_PID_443 = Path(_tempfile.gettempdir()) / "meeting-captive-443.pid"
# sddc-cli's captive portal PID file (port 80 only). We clean it up on
# stop so sddc-cli's redirector can't shadow ours when both writers are
# invoked in the same session.
SDDC_CLI_PORTAL_PID = Path(_tempfile.gettempdir()) / "meeting-captive-portal.pid"


async def _start_captive_portal() -> None:
    """Captive-portal lifecycle hook.

    The guest portal is **HTTP-only on port 80**. The in-process guest
    uvicorn binds ``{127.0.0.1,10.42.0.1}:80`` and serves every captive-
    portal probe route (``/hotspot-detect.html``, ``/generate_204``,
    ``/api/captive``, etc.) directly via the FastAPI routes registered
    above.

    There is **no TLS handler on port 443** and nothing is spawned
    here. HTTPS captive-portal MITM is dead since HSTS preload:
    apple.com, google.com, github.com, etc. cannot be intercepted with
    a self-signed cert because browsers refuse the click-through for
    HSTS-preloaded domains. Modern OS captive-portal detection uses
    HTTP probes (captive.apple.com/hotspot-detect.html,
    connectivitycheck.gstatic.com/generate_204, etc.) which hit port 80
    via the NAT REDIRECT rule in ``_apply_hotspot_firewall`` and work
    regardless. The firewall sends TCP RST on 443 so HTTPS attempts
    fail instantly and the OS falls back to its HTTP captive-portal
    detection.

    This function is kept as an explicit lifecycle seam (called by the
    hotspot bring-up flow) so future work can slot in - but today it
    just guarantees no stale 443 subprocess / PID files survive.
    """
    await _stop_captive_portal()


def _reap_orphan_captive_portals() -> None:
    """Synchronous best-effort reaping of any captive-portal subprocesses
    left over from a prior server instance that died hard.

    Called from ``main()`` BEFORE the guest uvicorn tries to bind
    127.0.0.1:80 / 10.42.0.1:80.  If the previous server was SIGKILL'd
    (OOM, docker rm -f, systemd force stop after cleanup timeout,
    autosre unload during a benchmark window), its shutdown path - which
    includes the async ``_stop_captive_portal`` - never runs and the
    ``captive-portal-80.py`` subprocess can survive holding port 80.
    The next startup then fails with ``OSError: [Errno 98] Address
    already in use`` at ``_make_tcp_socket("127.0.0.1", 80)``.

    This reaper mirrors ``_stop_captive_portal()`` but stays synchronous
    so it runs cleanly before the asyncio event loop starts.
    """
    import signal as _signal

    for pid_file in (CAPTIVE_PID_80, CAPTIVE_PID_443, SDDC_CLI_PORTAL_PID):
        if pid_file.exists():
            try:
                pid = int(pid_file.read_text().strip())
                try:
                    os.kill(pid, _signal.SIGTERM)
                except ProcessLookupError:
                    pass
            except Exception:
                pass
            pid_file.unlink(missing_ok=True)

    # Any un-PID-filed orphans. Matches captive-portal-{80,443} and
    # sddc-cli's meeting-captive-portal.py. `check=False` so an empty
    # match (no matching processes → pkill exit 1) is not an error.
    for pattern in ("captive-portal-[48]", "meeting-captive-portal.py"):
        try:
            subprocess.run(  # noqa: S603
                ["pkill", "-f", pattern],  # noqa: S607
                capture_output=True,
                timeout=5,
                check=False,
            )
        except FileNotFoundError, subprocess.TimeoutExpired:
            pass


async def _stop_captive_portal() -> None:
    """Stop captive portal handlers.

    Cleans up BOTH meeting-scribe's own PID files (80 + 443) AND
    sddc-cli's PID file, because both writers bind port 80 and leaving
    the other writer's listener around would prevent us from rebinding.
    """
    import signal as _signal

    for pid_file in (CAPTIVE_PID_80, CAPTIVE_PID_443, SDDC_CLI_PORTAL_PID):
        if pid_file.exists():
            try:
                pid = int(pid_file.read_text().strip())
                try:
                    os.kill(pid, _signal.SIGTERM)
                except ProcessLookupError:
                    pass
            except Exception:
                pass
            pid_file.unlink(missing_ok=True)

    await asyncio.get_event_loop().run_in_executor(
        None,
        lambda: subprocess.run(
            ["pkill", "-f", "captive-portal-[48]"],  # noqa: S607
            capture_output=True,
            timeout=5,
            check=False,
        ),
    )
    # Also catch sddc-cli's script name (/tmp/meeting-captive-portal.py)
    await asyncio.get_event_loop().run_in_executor(
        None,
        lambda: subprocess.run(
            ["pkill", "-f", "meeting-captive-portal.py"],  # noqa: S607
            capture_output=True,
            timeout=5,
            check=False,
        ),
    )


async def _apply_hotspot_firewall() -> None:
    """Async wrapper around ``wifi._apply_simple_firewall``.

    Setup-mode and admin-mode share one AP-iface-scoped INPUT +
    FORWARD allowlist. ``state.config.port`` is not consulted -
    admin HTTPS binds at ``10.42.0.1:443`` only, there is no separate
    admin port.
    """
    await asyncio.get_event_loop().run_in_executor(None, _wifi._apply_simple_firewall)


async def _remove_hotspot_firewall() -> None:
    """Remove every ``--comment ms-fw`` rule on both v4 + v6.

    Legacy ``meeting-scribe-hotspot`` rules are also cleared via
    ``_wifi._remove_firewall`` so a stale install doesn't leave
    duplicate ACCEPT/REJECT pairs after upgrade.
    """

    def _drop_all() -> None:
        _wifi._ms_fw_remove("iptables")
        _wifi._ms_fw_remove("ip6tables")
        _wifi._remove_firewall()

    await asyncio.get_event_loop().run_in_executor(None, _drop_all)
