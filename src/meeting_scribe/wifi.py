"""WiFi hotspot state machine for meeting-scribe.

Single owner of all WiFi AP lifecycle: bring-up, teardown, mode switching,
captive portal, firewall, regdomain, and credentials. ``server.py`` imports
from here - never the reverse.

Locking discipline
------------------
``_wifi_lock`` is an ``asyncio.Lock`` acquired ONLY by the three public
async entry points: ``wifi_up``, ``wifi_down``, ``wifi_switch``. Internal
helpers (``_bring_up_ap``, ``_teardown_ap``, …) never acquire the lock
themselves so they can be freely composed without deadlock risk.

State-file invariant
--------------------
``/tmp/meeting-hotspot.json`` is a *derived cache* of what nmcli reports
is actually broadcasting. It is ALWAYS written by reading back from
``nmcli --show-secrets`` - never from in-memory generated credentials.
This makes it impossible for the displayed QR code to encode SSID/psk
that don't match the radio.
"""

from __future__ import annotations

import asyncio
import copy
import logging
import os
import re
import subprocess
import time  # noqa: F401  # patch surface: tests patch ``wifi.time.sleep`` (_wait_for_ap_active)
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Regdomain + settings helpers are imported here for use by the AP
# bring-up path, AND re-exported as ``wifi.X`` for back-compat with
# test_wifi.py's source-grep assertions (e.g. ``wifi._regdomain_modprobe_path``).
from meeting_scribe.server_support.regdomain import (  # noqa: F401
    _current_regdomain,
    _ensure_regdomain,
    _ensure_regdomain_persistent,
)
from meeting_scribe.server_support.settings_store import (  # noqa: F401
    _DEFAULT_REGDOMAIN,
    SETTINGS_OVERRIDE_FILE,
    _effective_regdomain,
    _load_settings_override,
    _regdomain_modprobe_path,
    _save_settings_override,
)
from meeting_scribe.util.atomic_io import atomic_write_json
from meeting_scribe.wifi_channels import NON_DFS_5GHZ_CHANNELS, is_allowed_ap_channel

logger = logging.getLogger(__name__)

# ── Constants ───────────────────────────────────────────────────────────

AP_CON_NAME = "DellDemo-AP"
AP_IP = "10.42.0.1"
import tempfile as _tempfile

# PR2: TMPDIR-honoring so a dev sidecar with its own ``TMPDIR`` keeps
# its hotspot-state cache isolated from production main. Pre-PR2 this
# was hardcoded to ``/tmp/meeting-hotspot.json`` and both instances
# clobbered each other's nmcli-derived view.
HOTSPOT_STATE_FILE = Path(_tempfile.gettempdir()) / "meeting-hotspot.json"
HOTSPOT_SUBNET = "10.42.0."
HOTSPOT_SUBNET_CIDR = os.environ.get("SCRIBE_HOTSPOT_SUBNET_CIDR", "10.42.0.0/24")
HOTSPOT_IPTABLES_COMMENT = "meeting-scribe-hotspot"
WIFI_IFACE = "wlP9s9"  # MT7925 on GB10

DEFAULT_BAND = "a"  # 5 GHz
DEFAULT_CHANNEL = 36
MEETING_PORT = 8080
# Plan 1 §A unified-hotspot v1.0: a single fixed SSID serves both admin
# and guest traffic - discriminated only by the `scribe_admin` cookie at
# the HTTPS layer. The pre-cutover rotating-per-meeting "Dell Demo XXXX"
# pattern was retired 2026-05-26 alongside the entire ``meeting`` wifi
# mode; the only runtime hotspot is ``admin`` (fixed SSID + captive
# portal) plus the one-shot ``setup`` AP for first-touch.
DEFAULT_ADMIN_SSID = "Dell Meeting"
DEFAULT_UNIFIED_SSID = "Dell Meeting"

# Cloudflare WARP tunnel interface, treated as WAN egress so the AP subnet is
# MASQUERADE'd out the tunnel when WARP is up and has captured the default
# route. wgcf is the one WARP egress model: kernel WireGuard, so it actually
# routes forwarded AP-client traffic (the userspace Zero Trust warp-cli client,
# which created a ``CloudflareWARP`` iface, never did and has been removed).
# Rules for an absent iface are inert.
WARP_IFACE = "wgcf-profile"
WARP_IFACES = (WARP_IFACE,)


def _admin_ssid() -> str:
    """The authoritative admin-mode SSID - the single source of truth.

    Fixed by convention and NOT operator-editable: ``Dell Meeting <pin>``
    where ``<pin>`` is the 4-digit appliance PIN (same number attendees
    type as the guest PIN). Used everywhere the live SSID is computed
    (``build_config``) or displayed (settings payload, public
    appliance-info, ``wifi status``). Any legacy persisted ``admin_ssid``
    override is ignored.
    """
    from meeting_scribe.cli._common import appliance_pin

    try:
        return f"{DEFAULT_ADMIN_SSID} {appliance_pin()}"
    except Exception:
        return DEFAULT_ADMIN_SSID


# Captive portal paths
DNSMASQ_CONF_DIR = Path("/etc/NetworkManager/dnsmasq-shared.d")
DNSMASQ_CAPTIVE_CONF = DNSMASQ_CONF_DIR / "captive-portal.conf"

# PID files - meeting-scribe's own (ports 80 and 443) plus sddc-cli's
# PR2: TMPDIR-honoring (was hardcoded to /tmp/...).
PORTAL_PID_FILE = Path(_tempfile.gettempdir()) / "meeting-captive-portal.pid"
MEETING_SCRIBE_PORTAL_PID_FILES = (
    Path(_tempfile.gettempdir()) / "meeting-captive-80.pid",
    Path(_tempfile.gettempdir()) / "meeting-captive-443.pid",
)

# Activation polling. One fixed ceiling: the AP only ever beacons on
# non-DFS channels (``build_config`` rejects anything else), so no
# radar-CAC deadline extension exists anymore - a stuck AP fails fast.
_AP_ACTIVATION_WAIT_SECONDS = 45
_AP_ACTIVATION_POLL_INTERVAL = 1.0


# Driver-settle gap between a ``con down`` and the subsequent
# ``con up`` on the same SSID. Pulled out as a module-level
# constant so the unit test suite can monkeypatch it to 0
# (otherwise every rotation/bounce test pays this on the wall
# clock - 4-10 s of dead time across the suite). Production
# default is 1 s; ``ap_control`` rebinds this to its own
# ``_AP_BOUNCE_DRIVER_SETTLE_S`` for the rotation path.
_AP_BOUNCE_DRIVER_SETTLE_S: float = 1.0

# nmcli timeouts
_NMCLI_CON_UP_TIMEOUT = 60
_NMCLI_CON_DOWN_TIMEOUT = 15
_NMCLI_CON_MODIFY_TIMEOUT = 5
_NMCLI_CON_SHOW_TIMEOUT = 5

# ── Dataclasses ─────────────────────────────────────────────────────────


@dataclass(frozen=True)
class WifiConfig:
    """Immutable WiFi AP configuration.

    ``security``:
      * ``"open"`` - OWE (Opportunistic Wireless Encryption,
        RFC 8110). v1.0 first-touch + ongoing operation. Looks
        like an open AP to phones, link is DH-encrypted, proper
        4-way handshake authorizes the station.
      * ``"sae"`` - WPA3-only (PMF required). Vestigial: the admin
        AP runs OWE; ``sae`` is retained only for callers that
        construct a WifiConfig with a custom SSID/PSK directly.
    """

    mode: str  # "off" or "admin"
    ssid: str
    password: str
    band: str = DEFAULT_BAND
    channel: int = DEFAULT_CHANNEL
    regdomain: str = _DEFAULT_REGDOMAIN
    ap_ip: str = AP_IP
    security: str = "sae"


@dataclass(frozen=True)
class RollbackSnapshot:
    """Captured state for wifi_switch rollback."""

    config: WifiConfig | None
    settings: dict = field(default_factory=dict)


# ── Lock ────────────────────────────────────────────────────────────────

_wifi_lock = asyncio.Lock()

# ── Settings I/O ────────────────────────────────────────────────────────
#
# Settings load/save lives in ``meeting_scribe.server_support.settings_store``;
# rollback uses ``atomic_write_json`` directly so the cache invariants of
# ``_save_settings_override`` aren't violated when restoring an arbitrary
# snapshot.


def _restore_settings(snapshot: dict) -> None:
    """Overwrite the persisted settings file with *snapshot* contents."""
    atomic_write_json(SETTINGS_OVERRIDE_FILE, snapshot)


def _deep_copy_settings() -> dict:
    """Return an independent deep copy of the current settings."""
    return copy.deepcopy(_load_settings_override())


# ── nmcli helpers ───────────────────────────────────────────────────────


def _scrub_netplan_ap_yaml() -> None:
    """Remove any ``/etc/netplan/90-NM-*.yaml`` files that reference
    our AP SSID or connection name.

    NetworkManager mirrors every connection it manages into a
    netplan YAML so netplan can render them at next boot. After
    a delete-and-readd of ``DellDemo-AP`` (which we do on every
    security-mode rotation - open ↔ sae) the OLD YAML survives.
    NM loads both on the next start and chokes on the now-invalid
    combinations (e.g. ``pmf=required`` from a prior SAE config
    paired with ``key-mgmt=owe`` from the new one), with the
    failure surfacing as ``supplicant-timeout``.

    Idempotent + best-effort; failures here are non-fatal because
    the netplan path is purely a next-boot concern.
    """
    import glob

    from meeting_scribe.server_support.privileged_read import read_text_privileged

    candidates = glob.glob("/etc/netplan/90-NM-*.yaml")
    removed: list[str] = []
    for path in candidates:
        # The netplan mirrors are 0600 root; the operator-run server needs the
        # sudo-cat fallback to read them, else this scrub silently no-ops and the
        # stale SAE/OWE YAML survives into the next boot (supplicant-timeout).
        body = read_text_privileged(path)
        if body is None:
            continue
        if AP_CON_NAME in body or "Dell Meeting" in body:
            try:
                subprocess.run(  # noqa: S603
                    ["sudo", "rm", "-f", path],  # noqa: S607
                    capture_output=True,
                    timeout=5,
                    check=False,
                )
                removed.append(path)
            except FileNotFoundError, subprocess.TimeoutExpired, OSError:
                pass
    if removed:
        try:
            subprocess.run(
                ["sudo", "netplan", "generate"],  # noqa: S607
                capture_output=True,
                timeout=10,
                check=False,
            )
        except FileNotFoundError, subprocess.TimeoutExpired, OSError:
            pass
        logger.info("scrubbed %d stale netplan AP yaml files", len(removed))


# ── Reconciliation entry point ────────────────────────────────


async def reconcile_network_state() -> None:
    """Single authoritative trigger that re-applies the firewall + sysctl
    for the current interface state (one captive posture).

    Called from every CLI/REST/boot transition (``wifi_up``, ``wifi_down``,
    ``wan_up``, ``wan_down``, boot lifespan) and the periodic self-heal.
    Pure function of:

      * AP iface name (constant ``WIFI_IFACE``)
      * Wired iface name + presence (we always claim ``enP7s7``)
      * STA iface presence (``/sys/class/net/wlan_sta``)

    The posture is ipset-gated, so the ``ms-allowed-admins`` /
    ``ms-allowed-guests`` sets are ensured FIRST; if that fails we abort
    rather than install set-referencing rules that would silently fail
    (and lock admins out of WAN/SSH).

    Idempotent - repeated calls produce identical ``iptables-save``
    output. Removes all ``ms-fw``-tagged rules before re-applying so
    there is no rule drift across calls.
    """
    from meeting_scribe.server_support import firewall_allowlist
    from meeting_scribe.wifi_sta import STA_IFACE, sta_iface_present

    # The captive posture references the admin/guest ipsets; they must
    # exist before we install set-matching rules (review P1-3). Bail out
    # loudly rather than apply rules that can't match.
    try:
        sets_ok = await firewall_allowlist.ensure_sets()
    except Exception:
        logger.exception("reconcile: ensure_sets raised")
        sets_ok = False
    if not sets_ok:
        logger.error(
            "reconcile: required ipsets (%s/%s) unavailable - skipping firewall "
            "apply so we don't install silently-failing set rules",
            firewall_allowlist.ADMIN_SET,
            firewall_allowlist.GUEST_SET,
        )
        return

    wan_ifaces: list[str] = []
    wan_admin_allowed: list[str] = []

    # The wired iface is always treated as WAN - and as admin-allowed,
    # so the emergency wired admin path is never closed.
    wired_iface = "enP7s7"
    if Path(f"/sys/class/net/{wired_iface}").exists():
        wan_ifaces.append(wired_iface)
        wan_admin_allowed.append(wired_iface)

    if sta_iface_present():
        wan_ifaces.append(STA_IFACE)
        # wlan_sta is NOT admin-allowed - explicit INPUT deny enforced.

    # WARP egress (wgcf-profile, the one WARP model).
    # When WARP is up it installs policy routing that pulls the default route
    # into the tunnel, so forwarded admin AP traffic actually leaves via the
    # WARP iface - not the physical uplink. Without a MASQUERADE + FORWARD
    # ACCEPT on that iface the traffic blackholes (admins authenticate but get
    # no internet; observed 2026-05-28 with wgcf, again 2026-06-11 when the ZT
    # cutover renamed the iface). Always include both as WAN egress (NOT
    # admin-allowed): rules for an absent iface are inert and become active the
    # moment WARP comes up, no reconcile needed on warp up/down.
    wan_ifaces.extend(WARP_IFACES)

    loop = asyncio.get_running_loop()
    await loop.run_in_executor(
        None,
        lambda: _apply_simple_firewall(
            WIFI_IFACE,
            wan_ifaces=tuple(wan_ifaces),
            wan_admin_allowed=tuple(wan_admin_allowed),
        ),
    )


# ── Internal AP lifecycle (unlocked) ───────────────────────────────────


async def _teardown_ap() -> None:
    """Tear down the WiFi AP. NOT locked - caller holds lock.

    Steps:
      1. Remove firewall rules
      2. Teardown captive portal
      3. nmcli con down + delete
      4. Clear state file
    """
    loop = asyncio.get_event_loop()

    # Step 1: firewall. The live rules are the ``ms-fw``-tagged ones that
    # _apply_simple_firewall / reconcile_network_state install (v4 + v6);
    # ``_remove_firewall`` only clears the legacy ``meeting-scribe-hotspot``
    # tag nothing emits anymore. Drop all three (same trio as
    # ap_control._remove_hotspot_firewall) so leftover rules can't keep the
    # admin/guest ipsets referenced and make destroy_sets fail silently.
    def _drop_all_firewall() -> None:
        _ms_fw_remove("iptables")
        _ms_fw_remove("ip6tables")
        _remove_firewall()

    await loop.run_in_executor(None, _drop_all_firewall)

    # Step 2: captive portal
    await loop.run_in_executor(None, _teardown_captive_portal)

    # Step 3: nmcli
    if await loop.run_in_executor(None, _nmcli_ap_is_active):
        await loop.run_in_executor(
            None,
            lambda: _run_nmcli_sync(["con", "down", AP_CON_NAME], timeout=_NMCLI_CON_DOWN_TIMEOUT),
        )
    if await loop.run_in_executor(None, _nmcli_connection_exists):
        await loop.run_in_executor(
            None,
            lambda: _run_nmcli_sync(
                ["con", "delete", AP_CON_NAME], timeout=_NMCLI_CON_DOWN_TIMEOUT
            ),
        )

    # Step 4: state file
    _clear_hotspot_state()

    # Step 5: captive-gateway ipsets - drop both sets so a future AP
    # bring-up re-creates them clean. Best-effort: failure here is
    # logged but never fails the teardown.
    try:
        from meeting_scribe.server_support import firewall_allowlist

        await firewall_allowlist.destroy_sets()
    except Exception:
        logger.exception("captive: destroy_sets failed (non-fatal)")
    logger.info("AP torn down and state cleared")


def _build_live_config() -> WifiConfig | None:
    """Build a WifiConfig from the live AP state (nmcli). Returns None if no AP."""
    if not _nmcli_ap_is_active():
        return None
    creds = _nmcli_read_live_ap_credentials()
    if creds is None:
        return None
    ssid, psk = creds

    proc = _run_nmcli_sync(
        [
            "-t",
            "-f",
            "802-11-wireless.band,802-11-wireless.channel",
            "con",
            "show",
            AP_CON_NAME,
        ],
        timeout=_NMCLI_CON_SHOW_TIMEOUT,
    )
    fields = _parse_nmcli_fields(proc.stdout) if proc.returncode == 0 else {}
    band = fields.get("802-11-wireless.band", DEFAULT_BAND) or DEFAULT_BAND
    channel_str = fields.get("802-11-wireless.channel", str(DEFAULT_CHANNEL))
    try:
        channel = int(channel_str)
    except ValueError, TypeError:
        channel = DEFAULT_CHANNEL

    state = _load_hotspot_state()
    mode = (state or {}).get("mode", "admin")

    return WifiConfig(
        mode=mode,
        ssid=ssid,
        password=psk,
        band=band,
        channel=channel,
        regdomain=_effective_regdomain(),
        ap_ip=AP_IP,
    )


# ── Public API ──────────────────────────────────────────────────────────


def build_config(
    mode: str,
    ssid: str | None = None,
    password: str | None = None,
    band: str = DEFAULT_BAND,
    channel: int = DEFAULT_CHANNEL,
) -> WifiConfig:
    """Build a WifiConfig for the requested mode.

    For ``admin``: reads ``admin_ssid`` from settings (default
    ``DEFAULT_ADMIN_SSID``); password is intentionally blank because the
    AP runs OWE - the application-layer captive-gateway is the auth gate.

    For ``off``: returns a placeholder config; caller is responsible for
    not actually bringing an AP up with it.

    Channel policy: non-DFS only, rejected here at config-build time.
    A DFS AP channel would trap the radio in a 60 s+ CAC blackout
    (radar silent-listen) before it could beacon; the STA side never
    selects DFS either, so no caller has a legitimate DFS input.
    """
    if mode not in ("off", "admin"):
        raise ValueError(f"Invalid wifi mode: {mode!r}")
    if mode == "admin" and not is_allowed_ap_channel(channel, band):
        raise ValueError(
            f"Invalid AP channel {channel} for band {band!r}: the AP uses "
            f"non-DFS channels only (2.4 GHz 1-13, 5 GHz "
            f"{sorted(NON_DFS_5GHZ_CHANNELS)})"
        )

    regdomain = _effective_regdomain()

    if mode == "admin":
        # SSID is fixed by convention (not operator-editable); always
        # derive it from the single source of truth.
        ssid = _admin_ssid()
        # Admin mode runs OWE (Opportunistic Wireless Encryption) - no
        # WPA password prompt on the join screen. The actual auth gate
        # is the captive-gateway Phase H ipset, populated only after
        # the user signs in via /auth with ``DellMeetingAdmin<pin>``.
        # The legacy random ``admin_password`` in settings.json was the
        # AP-layer WPA-PSK; with captive gateway it's redundant and is
        # ignored from now on (kept in the file for downgrade safety).
        password = ""
    else:
        # mode == "off" - placeholder config
        ssid = ssid or ""
        password = password or ""

    return WifiConfig(
        mode=mode,
        ssid=ssid,
        password=password,
        band=band,
        channel=channel,
        regdomain=regdomain,
        ap_ip=AP_IP,
        # Admin mode runs OWE - no WPA prompt; the Phase H captive
        # gateway is the application-layer gate.
        security="open" if mode == "admin" else "sae",
    )


async def wifi_up(cfg: WifiConfig) -> None:
    """Bring up the WiFi AP in the requested mode. Thread-safe."""
    async with _wifi_lock:
        updates: dict[str, Any] = {"wifi_mode": cfg.mode}
        if cfg.mode == "admin":
            # SSID is fixed by convention (``_admin_ssid``) and no longer
            # persisted/editable. Drop any legacy ``admin_ssid`` /
            # ``admin_password`` overrides so the settings blob matches
            # the read-only UI and the OWE (no-PSK) reality.
            updates["admin_ssid"] = None
            updates["admin_password"] = None
        _save_settings_override(updates)
        # Ensure the captive ipsets exist before the firewall apply so
        # the set-matching FORWARD/INPUT rules have something to match.
        # (reconcile_network_state also ensures + aborts on failure; this
        # is the early belt-and-suspenders on the bring-up path.)
        try:
            from meeting_scribe.server_support import firewall_allowlist

            await firewall_allowlist.ensure_sets()
        except Exception:
            logger.exception("captive: ensure_sets failed (non-fatal)")
        await _bring_up_ap(cfg)


async def wifi_down() -> None:
    """Tear down the WiFi AP. Thread-safe."""
    async with _wifi_lock:
        _save_settings_override({"wifi_mode": "off"})
        await _teardown_ap()


async def wifi_switch(new_cfg: WifiConfig) -> None:
    """Switch WiFi mode with rollback on failure. Thread-safe.

    Called by the settings API background task when the admin changes
    wifi_mode via the UI. On failure, attempts to restore the previous
    AP config; if THAT also fails, runs a **deep-recovery** pass with
    a safe non-DFS default so the AP never gets stranded.

    Recovery order:

      1. Apply ``new_cfg``.
      2. If (1) fails, rollback to the previously-live config.
      3. If (2) fails, run deep-recovery: build a new cfg with the
         same SSID/password as ``new_cfg`` but a known-safe non-DFS
         channel (``DEFAULT_CHANNEL`` - 36 - in admin mode). DFS-CAC
         failure, regdomain divergence, single-radio busy: all these
         are channel-specific; a vanilla non-DFS retry usually works
         even when the operator's chosen channel doesn't.
      4. Only if (3) ALSO fails do we surrender and persist
         ``wifi_mode=off``. The operator gets a loud log line.
    """
    async with _wifi_lock:
        old_settings = _deep_copy_settings()
        # _build_live_config shells a sync `nmcli con show`; keep it off the
        # event loop (this coroutine runs inside the serving daemon).
        old_config = await asyncio.get_event_loop().run_in_executor(None, _build_live_config)
        rollback = RollbackSnapshot(config=old_config, settings=old_settings)

        updates: dict[str, Any] = {"wifi_mode": new_cfg.mode}
        if new_cfg.mode == "admin":
            updates["admin_ssid"] = new_cfg.ssid
            updates["admin_password"] = new_cfg.password
        _save_settings_override(updates)

        await _teardown_ap()
        try:
            await _bring_up_ap(new_cfg)
            return
        except Exception as exc:
            logger.error("wifi_switch bring-up failed: %s - attempting rollback", exc)
        _restore_settings(rollback.settings)
        if rollback.config is not None:
            try:
                await _bring_up_ap(rollback.config)
                return
            except Exception as rollback_exc:
                logger.error(
                    "wifi_switch rollback also failed: %s - attempting deep-recovery "
                    "with safe non-DFS defaults",
                    rollback_exc,
                )
        # Deep-recovery: stash the operator's mode/ssid intent but
        # force a known-safe channel. This is the last line of defense
        # before persisting ``wifi_mode=off`` and leaving the radio
        # dark - without it, a single bad retune can permanently strand
        # the AP between sessions.
        safe_cfg = WifiConfig(
            mode="admin",
            ssid=new_cfg.ssid,
            password=new_cfg.password,
            band=DEFAULT_BAND,
            channel=DEFAULT_CHANNEL,
            regdomain=_effective_regdomain(),
            ap_ip=AP_IP,
            security=new_cfg.security,
        )
        try:
            await _teardown_ap()
            await _bring_up_ap(safe_cfg)
            logger.warning(
                "wifi_switch deep-recovery succeeded on ch %d (band %s) - operator's "
                "requested ch %d band %s was rejected by the radio/regdomain. The AP "
                "is up but NOT on the channel the operator asked for.",
                safe_cfg.channel,
                safe_cfg.band,
                new_cfg.channel,
                new_cfg.band,
            )
            return
        except Exception as deep_exc:
            logger.error(
                "wifi_switch deep-recovery ALSO failed: %s - persisting wifi_mode=off "
                "and leaving the AP down. Manual recovery: ``meeting-scribe wifi up``.",
                deep_exc,
            )
        _save_settings_override({"wifi_mode": "off"})


# ── Runtime AP state (channel + station count) ────────────────────
#
# The single-radio MT7925 constraint means AP and STA must share a
# channel. ``wifi_wan.wan_up`` consults these helpers before any
# association so the AP/STA pair stays in lockstep.
#
# Both helpers prefer the kernel's view (``iw dev``) over NM's stored
# config because the operator can retune live without NM noticing
# until the next ``con show`` - runtime is the only authoritative
# source for "what channel is this radio currently beaconing on?".


async def runtime_ap_channel() -> int | None:
    """Return the AP's CURRENT channel from the kernel, not NM config.

    Primary source is ``iw dev wlP9s9 info`` because NM's stored
    ``802-11-wireless.channel`` lags behind in-place retunes and is
    blank when the AP is in transition. Falls back to the NM profile
    when the iface is down.

    Returns ``None`` only when both probes fail (radio missing).
    """
    proc = await asyncio.to_thread(
        subprocess.run,
        ["iw", "dev", WIFI_IFACE, "info"],
        capture_output=True,
        text=True,
        timeout=3,
        check=False,
    )
    if proc.returncode == 0:
        # Lines look like: ``\tchannel 44 (5220 MHz), width: 20 MHz, ...``
        m = re.search(r"^\s*channel\s+(\d+)", proc.stdout, re.MULTILINE)
        if m:
            return int(m.group(1))
    # AP down - fall back to the stored NM profile so callers still
    # get the intended channel for the next bring-up.
    fallback = await asyncio.to_thread(
        subprocess.run,
        ["nmcli", "-t", "-f", "802-11-wireless.channel", "con", "show", AP_CON_NAME],
        capture_output=True,
        text=True,
        timeout=3,
        check=False,
    )
    if fallback.returncode == 0:
        for line in fallback.stdout.splitlines():
            if line.startswith("802-11-wireless.channel:"):
                raw = line.split(":", 1)[1].strip()
                try:
                    return int(raw) if raw and raw != "--" else None
                except ValueError:
                    return None
    return None


async def runtime_ap_station_count() -> int:
    """Count clients ACTUALLY associated to the AP, not ARP/NDP entries.

    Uses ``iw dev wlP9s9 station dump`` - the authoritative supplicant
    view. ``ip neigh`` (the prior client count source in
    :func:`wifi_status`) is unreliable for quiet clients and can carry
    stale entries; the retune coordinator in
    :mod:`meeting_scribe.wifi_coord` consults THIS helper so the
    guest-warning gate doesn't fire on a quiet but-still-connected
    phone (or skip a bounce when the only client just left).

    Returns 0 on any failure - fail-open so the operator isn't blocked
    when the AP iface is briefly unavailable. Callers that must NOT disrupt
    the AP on uncertainty (the reconcile STA-chase gate, the non-forced
    retune guard) want :func:`runtime_ap_station_count_or_unknown` instead.
    """
    return (await runtime_ap_station_count_or_unknown()) or 0


async def runtime_ap_station_count_or_unknown() -> int | None:
    """Associated-client count, or ``None`` (unknown) on a probe failure.

    Same ``iw dev ... station dump`` source as :func:`runtime_ap_station_count`
    but fail-SAFE: a probe error returns ``None`` rather than fail-open 0, so a
    caller deciding whether it is safe to disrupt the AP (sweep the single radio
    for an STA scan, or bounce it on a retune) can treat unknown as "maybe
    clients present" and refuse.
    """
    proc = await asyncio.to_thread(
        subprocess.run,
        ["iw", "dev", WIFI_IFACE, "station", "dump"],
        capture_output=True,
        text=True,
        timeout=3,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return sum(1 for line in proc.stdout.splitlines() if line.startswith("Station "))


async def wifi_status() -> dict:
    """Read live WiFi state from nmcli/wpa_cli. Returns a status dict.

    Does NOT just read the state file - queries the actual radio and
    supplicant for authoritative state.
    """
    loop = asyncio.get_event_loop()

    # Desired mode from settings
    settings = _load_settings_override()
    desired_mode = settings.get("wifi_mode", "admin")

    # Live AP state. This function is the admin-panel + status-bar
    # backing store; it polls every few seconds while the panel is
    # open. Pass the long TTL (30 s) so we don't burn a sudo nmcli
    # round-trip per poll - the cache is still write-invalidated, so
    # any operator-triggered change shows up immediately on the next
    # tick.
    ap_active = await loop.run_in_executor(
        None,
        lambda: _nmcli_ap_is_active(ttl=_AP_STATE_STATUS_TTL_S),
    )

    result: dict[str, Any] = {
        "desired_mode": desired_mode,
        "live_mode": "off",
        "ssid": None,
        "password": None,
        "security": None,
        "regdomain": _effective_regdomain(),
        "regdomain_live": await loop.run_in_executor(None, _current_regdomain),
        "regdomain_drift": False,
        "captive_active": _captive_portal_active(),
        "client_count": 0,
        "ap_ip": AP_IP,
    }

    target_reg = _effective_regdomain()
    live_reg = result["regdomain_live"]
    result["regdomain_drift"] = live_reg is not None and live_reg != target_reg

    if not ap_active:
        return result

    # AP is active - read credentials (same TTL rationale as above).
    creds = await loop.run_in_executor(
        None,
        lambda: _nmcli_read_live_ap_credentials(ttl=_AP_STATE_STATUS_TTL_S),
    )
    if creds:
        result["ssid"] = creds[0]
        result["password"] = creds[1]

    state = _load_hotspot_state()
    result["live_mode"] = (state or {}).get("mode", "admin")

    # Security from wpa_supplicant
    sec = await loop.run_in_executor(None, _wpa_supplicant_ap_security)
    if sec:
        km = sec.get("key_mgmt", "?")
        pw = sec.get("pairwise_cipher", "?")
        gw = sec.get("group_cipher", "?")
        result["security"] = {
            "key_mgmt": km,
            "pairwise_cipher": pw,
            "group_cipher": gw,
            "wpa_state": sec.get("wpa_state", "?"),
        }

    # Client count from ip neigh
    try:
        neigh_proc = await loop.run_in_executor(
            None,
            lambda: subprocess.run(  # noqa: S603
                ["ip", "neigh", "show", "dev", WIFI_IFACE],  # noqa: S607
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            ),
        )
        if neigh_proc.returncode == 0:
            count = sum(
                1
                for line in neigh_proc.stdout.splitlines()
                if line.strip() and "FAILED" not in line
            )
            result["client_count"] = count
    except FileNotFoundError, subprocess.TimeoutExpired, OSError:
        pass

    return result


def wifi_status_sync() -> dict:
    """Synchronous version of wifi_status for non-async callers."""
    # Desired mode from settings
    settings = _load_settings_override()
    desired_mode = settings.get("wifi_mode", "admin")

    ap_active = _nmcli_ap_is_active()

    result: dict[str, Any] = {
        "desired_mode": desired_mode,
        "live_mode": "off",
        "ssid": None,
        "password": None,
        "security": None,
        "regdomain": _effective_regdomain(),
        "regdomain_live": _current_regdomain(),
        "regdomain_drift": False,
        "captive_active": _captive_portal_active(),
        "client_count": 0,
        "ap_ip": AP_IP,
    }

    target_reg = _effective_regdomain()
    live_reg = result["regdomain_live"]
    result["regdomain_drift"] = live_reg is not None and live_reg != target_reg

    if not ap_active:
        return result

    creds = _nmcli_read_live_ap_credentials()
    if creds:
        result["ssid"] = creds[0]
        result["password"] = creds[1]

    state = _load_hotspot_state()
    result["live_mode"] = (state or {}).get("mode", "admin")

    sec = _wpa_supplicant_ap_security()
    if sec:
        km = sec.get("key_mgmt", "?")
        pw = sec.get("pairwise_cipher", "?")
        gw = sec.get("group_cipher", "?")
        result["security"] = {
            "key_mgmt": km,
            "pairwise_cipher": pw,
            "group_cipher": gw,
            "wpa_state": sec.get("wpa_state", "?"),
        }

    try:
        neigh_proc = subprocess.run(  # noqa: S603
            ["ip", "neigh", "show", "dev", WIFI_IFACE],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if neigh_proc.returncode == 0:
            count = sum(
                1
                for line in neigh_proc.stdout.splitlines()
                if line.strip() and "FAILED" not in line
            )
            result["client_count"] = count
    except FileNotFoundError, subprocess.TimeoutExpired, OSError:
        pass

    return result


# ── Sub-module re-exports (extracted subsystems) ────────────────────────
# The firewall, captive-portal, and nmcli AP-state subsystems were lifted
# into sibling modules to keep this file under the size ceiling. They are
# re-exported here so every existing ``meeting_scribe.wifi.X`` import path
# and test_wifi.py source-grep/patch surface (e.g. ``wifi._apply_simple_firewall``,
# ``wifi._nmcli_ap_is_active``) keeps working. The imports sit at the BOTTOM,
# after this module's constants/classes are defined, to break the cycle:
# each sub-module imports constants back from here at its top and reaches
# the patchable primitives / monkeypatched paths through ``import
# meeting_scribe.wifi as _w``.
from meeting_scribe.wifi_ap_state import (  # noqa: F401
    _AP_STATE_STATUS_TTL_S,
    _AP_STATE_TTL_S,
    _ap_state_cache,
    _ap_state_cache_stats,
    _ApStateCache,
    _clear_hotspot_state,
    _invalidate_ap_state_cache,
    _load_hotspot_state,
    _nmcli_ap_is_active,
    _nmcli_connection_exists,
    _nmcli_read_live_ap_credentials,
    _parse_nmcli_fields,
    _recreate_ap_profile_with_sae,
    _run_nmcli_sync,
    _sweep_foreign_profiles_on_ap_iface,
    _wait_for_ap_active,
    _wpa_supplicant_ap_security,
    _write_hotspot_state_sync,
)
from meeting_scribe.wifi_captive import (  # noqa: F401
    _captive_portal_active,
    _setup_captive_portal,
    _stop_portal_redirector,
    _teardown_captive_portal,
    _teardown_iptables,
)
from meeting_scribe.wifi_firewall import (  # noqa: F401
    _MS_FW_COMMENT,
    _SYSCTL_GATEWAY_CONF,
    ADMIN_K3S_HOSTPORTS,
    _apply_simple_firewall,
    _enforce_ip6tables_forward_drop,
    _ms_fw_present,
    _ms_fw_remove,
    _ms_fw_rules,
    _remove_firewall,
    _run_fw_rule,
    _write_sysctl_conf,
)

# ── AP bring-up orchestration (extracted to wifi_lifecycle.py) ───────────
# Re-exported so wifi_up / wifi_switch keep calling ``_bring_up_ap``.
# Bottom import (after the sub-module re-exports above) so wifi_lifecycle's
# by-value imports of the nmcli/firewall/captive helpers resolve.
from meeting_scribe.wifi_lifecycle import _bring_up_ap
