"""Captive-portal setup/teardown (dnsmasq hints + redirector + NAT cleanup).

Extracted from ``wifi.py`` to keep that module under the size ceiling.
Constants are imported from ``wifi.py`` at module top; ``wifi.py``
re-exports these functions at its bottom (cycle-safe bottom-re-export
pattern). Internal calls to ``_teardown_iptables`` / ``_stop_portal_redirector``
go through ``_w`` (the ``wifi`` module) so test patches on
``meeting_scribe.wifi._teardown_iptables`` etc. still intercept.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess

import meeting_scribe.wifi as _w

# Path constants (DNSMASQ_CONF_DIR / DNSMASQ_CAPTIVE_CONF / PORTAL_PID_FILE /
# MEETING_SCRIBE_PORTAL_PID_FILES) are read live as ``_w.<NAME>`` rather than
# imported by value, because tests monkeypatch them on ``meeting_scribe.wifi``
# (e.g. to redirect the pid/conf files into a tmp dir).

# Log under wifi's namespace (not this module's) - captive portal is part
# of the WiFi subsystem's operational surface.
logger = logging.getLogger("meeting_scribe.wifi")


def _setup_captive_portal(ap_ip: str) -> None:
    """Configure dnsmasq captive-portal hints + appliance mDNS resolution.

    Three layers:
      1. **DHCP option 114 (RFC 8910)** - advertise the portal URL at
         DHCP ACK. Modern iOS/Android pop the captive sheet from this
         alone, no probe required.
      2. **Appliance mDNS overrides** - ``meeting-<pin>.local`` and
         ``meeting-scribe-<pin>.local`` are mDNS-published by avahi,
         but the iOS CNA WebView (and many other captive clients)
         skip mDNS multicast and only ask the DHCP-supplied resolver
         (us). Without these overrides the post-PIN redirect to the
         cert-matching hostname hangs ~30 s on a stuck lookup
         (GB10 test 2026-05-13). Sourced from the cert SAN list so
         they stay in sync with what the leaf cert actually covers.
      3. **No DNS overrides for captive-probe hostnames** - the
         legacy guest flow used ``address=/#/<ap_ip>`` to pin every
         hostname (including ``captive.apple.com``) to the AP, which
         worked because legacy guests never browsed upstream. In the
         Phase H captive-gateway, pinning ``captive.apple.com`` to
         10.42.0.1 makes iOS try HTTPS to our server with the wrong
         cert (we serve ``meeting-<pin>.local``, not Apple's cert),
         triggering "Wi-Fi does not appear to be connected to the
         internet" (GB10 test 2026-05-13). Instead the captive probe
         is intercepted at the network layer: iptables PREROUTING
         REDIRECTs unauthorized tcp/80 to the local captive sub-app,
         and tcp/443 gets a TCP RST (REJECT --reject-with tcp-reset)
         so iOS sees Connection Refused - which Apple's CNA logic
         treats as "captive detected, follow DHCP-114".

    Port 80 is owned by meeting-scribe's in-process captive sub-app.
    """
    subprocess.run(  # noqa: S603
        ["sudo", "mkdir", "-p", str(_w.DNSMASQ_CONF_DIR)],  # noqa: S607
        capture_output=True,
        timeout=5,
        check=False,
    )

    portal_url = f"http://{ap_ip}/"
    try:
        from meeting_scribe.cli._common import _required_leaf_dns_sans

        appliance_mdns = sorted(_required_leaf_dns_sans())
    except Exception:
        appliance_mdns = []
    appliance_lines = "\n".join(f"address=/{h}/{ap_ip}" for h in appliance_mdns)
    conf_content = (
        "# Appliance mDNS hostnames - the iOS CNA WebView and many\n"
        "# clients ask the DHCP-supplied resolver (us) instead of\n"
        "# multicasting, so we serve these directly to avoid stuck\n"
        "# DNS lookups when post-auth redirects target the cert-\n"
        "# matching hostname. Captive-probe hosts (captive.apple.com\n"
        "# etc.) are deliberately NOT in this list - pinning them to\n"
        "# us makes iOS HTTPS-probe-fail on the wrong cert, which\n"
        "# trips the 'not connected to internet' warning. The HTTP\n"
        "# probe is caught at the iptables layer (PREROUTING REDIRECT\n"
        "# on tcp/80); HTTPS probe gets tcp-reset → iOS reads that as\n"
        "# captive + falls back to the DHCP-114 hint below.\n"
        f"{appliance_lines}\n"
        "# RFC 8910 captive-portal URL (DHCP option 114) so the\n"
        "# captive sheet pops at DHCP ACK on iOS 14+/Android 11+.\n"
        f"dhcp-option=114,{portal_url}\n"
    )
    try:
        subprocess.run(  # noqa: S603
            ["sudo", "tee", str(_w.DNSMASQ_CAPTIVE_CONF)],  # noqa: S607
            input=conf_content,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        logger.warning("could not write captive portal conf: %s", exc)

    _w._teardown_iptables()
    _w._stop_portal_redirector()


def _stop_portal_redirector() -> None:
    """Stop any stale captive-portal HTTP redirector processes.

    Cleans up BOTH meeting-scribe's PID files AND sddc-cli's PID file
    because both writers may bind port 80.
    """
    for pid_file in (_w.PORTAL_PID_FILE, *_w.MEETING_SCRIBE_PORTAL_PID_FILES):
        if pid_file.exists():
            try:
                pid_str = pid_file.read_text().strip()
                if pid_str:
                    pid = int(pid_str)
                    try:
                        os.kill(pid, signal.SIGTERM)
                    except ProcessLookupError, PermissionError:
                        pass
            except OSError, ValueError:
                pass
            pid_file.unlink(missing_ok=True)

    for pattern in ("captive-portal-[48]", "meeting-captive-portal.py"):
        try:
            subprocess.run(  # noqa: S603
                ["pkill", "-f", pattern],  # noqa: S607
                capture_output=True,
                timeout=5,
                check=False,
            )
        except FileNotFoundError, subprocess.TimeoutExpired, OSError:
            pass


def _teardown_captive_portal() -> None:
    """Remove captive portal: stop redirectors, remove dnsmasq conf, clean iptables."""
    _w._stop_portal_redirector()
    if _w.DNSMASQ_CAPTIVE_CONF.exists():
        try:
            subprocess.run(  # noqa: S603
                ["sudo", "rm", "-f", str(_w.DNSMASQ_CAPTIVE_CONF)],  # noqa: S607
                capture_output=True,
                timeout=5,
                check=False,
            )
        except FileNotFoundError, subprocess.TimeoutExpired, OSError:
            pass
    _w._teardown_iptables()


def _teardown_iptables() -> None:
    """Remove legacy captive-portal iptables NAT rules (sddc-cli comment tag)."""
    sddc_comment = "meeting-captive-portal"
    for _i in range(10):
        try:
            result = subprocess.run(
                [  # noqa: S607
                    "sudo",
                    "iptables",
                    "-t",
                    "nat",
                    "-L",
                    "PREROUTING",
                    "-n",
                    "--line-numbers",
                ],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except FileNotFoundError, subprocess.TimeoutExpired, OSError:
            break
        if result.returncode != 0:
            break
        line_num = None
        for line in result.stdout.splitlines():
            if sddc_comment in line:
                parts = line.split()
                if parts and parts[0].isdigit():
                    line_num = parts[0]
                    break
        if line_num is None:
            break
        subprocess.run(  # noqa: S603
            ["sudo", "iptables", "-t", "nat", "-D", "PREROUTING", line_num],  # noqa: S607
            capture_output=True,
            timeout=5,
            check=False,
        )


def _captive_portal_active() -> bool:
    """Return True if the dnsmasq captive portal conf file exists."""
    return _w.DNSMASQ_CAPTIVE_CONF.exists()
