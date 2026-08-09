"""nmcli AP-state subsystem: live read/probe, foreign-profile sweep,
SAE profile recreate, hotspot state-file I/O, wpa_supplicant security read.

Extracted from ``wifi.py`` to keep that module under the size ceiling.
The patchable primitives ``_run_nmcli_sync`` / ``_nmcli_ap_is_active`` /
``_nmcli_read_live_ap_credentials`` are DEFINED here, but their
intra-module callers reach them through ``_w`` (the ``wifi`` module) so
test patches on ``meeting_scribe.wifi.<name>`` still intercept. The
monkeypatched ``HOTSPOT_STATE_FILE`` path is read as
``_w.HOTSPOT_STATE_FILE`` for the same reason. ``wifi.py`` re-exports
everything here at its bottom (cycle-safe bottom-re-export pattern).
"""

from __future__ import annotations

import json
import logging
import subprocess
import time
from dataclasses import dataclass
from typing import Any

import meeting_scribe.wifi as _w
from meeting_scribe.util.atomic_io import atomic_write_json
from meeting_scribe.wifi import (
    _AP_ACTIVATION_POLL_INTERVAL,
    _AP_ACTIVATION_WAIT_SECONDS,
    _NMCLI_CON_DOWN_TIMEOUT,
    _NMCLI_CON_MODIFY_TIMEOUT,
    _NMCLI_CON_SHOW_TIMEOUT,
    AP_CON_NAME,
    AP_IP,
    WIFI_IFACE,
)

logger = logging.getLogger("meeting_scribe.wifi")

# ── Radio mutual-exclusivity with splatfarm ──────────────────────────────────
# The MT7925 is single-radio: meeting-scribe's AP (DellDemo-AP / wlP9s9) and
# splatfarm's field-capture AP (splatfarm-field, hostapd) share one wiphy and are
# mutually exclusive. splatfarm-field-ap.service sets the flag while it owns the
# radio; meeting-scribe MUST then stand down (no AP bring-up, no foreign-profile
# sweep) so it can't steal the radio mid-capture. The flag + check live in the
# dependency-free ``radio_claim`` leaf module (so preflight / net_daemon can use
# them without the wifi <-> wifi_ap_state import cycle); re-exported here under
# the historical private names for this module's existing callers.
from meeting_scribe.radio_claim import SPLAT_RADIO_FLAG as _SPLAT_RADIO_FLAG
from meeting_scribe.radio_claim import splat_owns_radio as _splat_owns_radio


def _run_nmcli_sync(args: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    """Run ``sudo nmcli <args>`` synchronously. Errors are returned, not raised.

    Any call here is potentially state-mutating (``con add``, ``con modify``,
    ``con up``, ``con down``), so we drop the read-side cache on entry -
    the next read after this returns will see fresh state.
    """
    _invalidate_ap_state_cache()
    return subprocess.run(  # noqa: S603
        ["sudo", "nmcli", *args],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


# ── nmcli read-state cache ──────────────────────────────────────────────
#
# /api/admin/settings polls _nmcli_ap_is_active() and (when active)
# _nmcli_read_live_ap_credentials() on every open of the admin panel.
# Each call shells out to ``sudo nmcli`` - even with passwordless sudo,
# the PAM session + NM D-Bus round-trip adds up. The AP state on a
# customer device only changes when *we* call ``_run_nmcli_sync`` for a
# write (con add/modify/up/down), so a tiny TTL cache saves the bulk of
# the overhead with no risk of stale reads. ``_run_nmcli_sync`` clears
# the cache so the very next read after a write sees the truth.

_AP_STATE_TTL_S = 5.0
# Longer-cached snapshot for high-volume read paths that don't need to
# observe transitions in real time (``/api/status``, admin-panel polls).
# The transition-sensitive bring-up path uses ``_AP_STATE_TTL_S`` so it
# can detect the AP coming up within its activation budget; raising the
# global TTL to 30 s would mask the transition. The cache is still
# write-invalidated on every nmcli mutation, so the slow-TTL surface
# never serves a value from before a write.
_AP_STATE_STATUS_TTL_S = 30.0


@dataclass
class _ApStateCache:
    is_active: bool | None = None
    credentials: tuple[str, str] | None = None
    is_active_at: float = 0.0
    credentials_at: float = 0.0


_ap_state_cache = _ApStateCache()


def _invalidate_ap_state_cache() -> None:
    """Drop cached AP state. Called automatically on every nmcli write."""
    _ap_state_cache.is_active = None
    _ap_state_cache.credentials = None
    _ap_state_cache.is_active_at = 0.0
    _ap_state_cache.credentials_at = 0.0


def _ap_state_cache_stats() -> dict[str, float]:
    """Test-only introspection helper."""
    return {
        "is_active_age_s": (
            (time.monotonic() - _ap_state_cache.is_active_at)
            if _ap_state_cache.is_active is not None
            else float("inf")
        ),
        "credentials_age_s": (
            (time.monotonic() - _ap_state_cache.credentials_at)
            if _ap_state_cache.credentials is not None
            else float("inf")
        ),
    }


def _parse_nmcli_fields(output: str) -> dict[str, str]:
    """Parse ``nmcli -t -f a,b,c con show NAME`` terse output into a dict.

    The ``-t`` (terse) + ``-f`` (fields) combo emits one ``key:value``
    per line. A field may contain additional ``:`` characters (common for
    SSIDs with punctuation), so we only split on the FIRST colon.
    """
    result: dict[str, str] = {}
    for line in output.splitlines():
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        result[key.strip()] = value
    return result


def _nmcli_read_live_ap_credentials(
    *, ttl: float | None = None, bypass_cache: bool = False
) -> tuple[str, str] | None:
    """Return ``(ssid, psk)`` for the active AP profile, or ``None``.

    Reads via ``nmcli --show-secrets`` so the psk is returned in plaintext.
    This is the authoritative source for what the radio is actually
    broadcasting - the state file is a derived cache of this.

    ``ttl`` (default ``_AP_STATE_TTL_S``) controls how long the cached
    value stays usable. Pass ``_AP_STATE_STATUS_TTL_S`` from the
    ``/api/status`` payload assembler to keep the journal quiet on
    high-volume polls. Pass ``bypass_cache=True`` for one-shot reads
    that follow a state-mutating call (e.g. the rotation post-condition
    check) where correctness matters more than noise reduction.
    """
    if ttl is None:
        ttl = _AP_STATE_TTL_S
    now = time.monotonic()
    if (
        not bypass_cache
        and _ap_state_cache.credentials is not None
        and now - _ap_state_cache.credentials_at < ttl
    ):
        # Sentinel ``("", "")`` distinguishes "cached: no creds" from
        # "not cached"; collapse it back to None for the caller.
        creds = _ap_state_cache.credentials
        return None if creds == ("", "") else creds

    # ``--show-secrets`` is a NM read; classify it as such so the
    # invalidate side-effect inside _run_nmcli_sync doesn't fire here.
    proc = subprocess.run(  # noqa: S603
        [  # noqa: S607
            "sudo",
            "nmcli",
            "--show-secrets",
            "-t",
            "-f",
            "802-11-wireless.ssid,802-11-wireless-security.psk",
            "con",
            "show",
            AP_CON_NAME,
        ],
        capture_output=True,
        text=True,
        timeout=_NMCLI_CON_SHOW_TIMEOUT,
        check=False,
    )
    if proc.returncode != 0:
        result: tuple[str, str] | None = None
    else:
        fields = _parse_nmcli_fields(proc.stdout)
        ssid = fields.get("802-11-wireless.ssid", "")
        psk = fields.get("802-11-wireless-security.psk", "")
        result = (ssid, psk) if ssid else None

    _ap_state_cache.credentials = result if result is not None else ("", "")
    _ap_state_cache.credentials_at = now
    return result


def _nmcli_ap_is_active(*, ttl: float | None = None, bypass_cache: bool = False) -> bool:
    """Return True if the AP profile is currently active on the radio.

    ``ttl`` defaults to ``_AP_STATE_TTL_S`` (5 s) so transition-sensitive
    callers (rotation activation polling) observe state changes in real
    time. Pass ``_AP_STATE_STATUS_TTL_S`` (30 s) from the high-volume
    read paths (``/api/status``, admin-panel polls) to amortize the
    sudo+nmcli cost. ``bypass_cache=True`` forces a fresh subprocess
    read regardless of TTL - useful for one-shot post-condition checks
    where staleness would mask the very failure we're inspecting.

    The cache is invalidated on every nmcli write - see
    ``_run_nmcli_sync``.
    """
    if ttl is None:
        ttl = _AP_STATE_TTL_S
    now = time.monotonic()
    if (
        not bypass_cache
        and _ap_state_cache.is_active is not None
        and now - _ap_state_cache.is_active_at < ttl
    ):
        return _ap_state_cache.is_active

    proc = subprocess.run(
        ["sudo", "nmcli", "-t", "-f", "NAME,DEVICE", "con", "show", "--active"],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=_NMCLI_CON_SHOW_TIMEOUT,
        check=False,
    )
    if proc.returncode != 0:
        result = False
    else:
        prefix = f"{AP_CON_NAME}:"
        result = any(line.startswith(prefix) for line in proc.stdout.splitlines())

    _ap_state_cache.is_active = result
    _ap_state_cache.is_active_at = now
    return result


def _nmcli_connection_exists() -> bool:
    """Return True if the AP profile exists in NM (active or not)."""
    proc = _w._run_nmcli_sync(
        ["-t", "-f", "NAME", "con", "show"],
        timeout=_NMCLI_CON_SHOW_TIMEOUT,
    )
    if proc.returncode != 0:
        return False
    return any(line.strip() == AP_CON_NAME for line in proc.stdout.splitlines())


def _sweep_foreign_profiles_on_ap_iface() -> list[str]:
    """Remove any NM connection (other than ``DellDemo-AP``) bound to ``WIFI_IFACE``.

    The MT7925 is single-radio: AP (``wlP9s9``) and STA (``wlan_sta``)
    share one wiphy. The ONLY NM connection that should ever own
    ``wlP9s9`` is ``DellDemo-AP`` (mode=infrastructure-AP). Anything
    else - typically a stray ``nmcli dev wifi connect SSID`` that NM
    auto-pinned to the AP iface, or a leftover from a prior failed
    attempt - flips ``wlP9s9`` into client/managed mode and silently
    blocks the AP from ever coming back up. Symptom: hostapd timeouts
    + ``wlP9s9 type managed`` even when ``DellDemo-AP`` is configured
    and active.

    The sweep is two-pronged because either path leaves the AP
    unable to claim the iface:

      A. **Active**: a foreign profile currently has ``DEVICE=wlP9s9``
         (caught via ``nmcli con show``). The wiphy is in client
         mode right now and our AP bring-up will time out.
      B. **Pinned-but-inactive**: a foreign profile has
         ``connection.interface-name=wlP9s9`` with ``autoconnect=yes``
         or simply waiting to be activated. At next boot or whenever
         our AP goes down, NM may auto-claim the iface with that
         profile, recreating the hijack silently.

    Both classes are deleted (these profiles never belong on the AP
    iface - operator-intent for an upstream STA goes on ``wlan_sta``).
    Idempotent. Returns the list of deleted connection names. Best-
    effort: every nmcli call's failure is logged, never raised.
    Called from two places:
      * ``lifespan`` startup, BEFORE the AP auto-bring-up - catches a
        ``MarriottBonvoy`` (or similar) profile that has hijacked the
        AP iface across a reboot.
      * ``_bring_up_ap`` Step 0.5 (between idempotent check and
        regdomain) - catches the in-session case where an external
        actor flipped the iface to client mode while meeting-scribe
        was running.
    """
    # splatfarm owns the shared radio → splatfarm-field legitimately holds wlP9s9; do NOT
    # delete it (that's the theft this whole guard exists to prevent).
    if _splat_owns_radio():
        logger.info(
            "splat owns the radio (%s present) - skipping foreign-profile sweep", _SPLAT_RADIO_FLAG
        )
        return []
    # Class A - actively bound to WIFI_IFACE via DEVICE.
    proc = _w._run_nmcli_sync(
        ["-t", "-f", "NAME,DEVICE,TYPE", "con", "show"],
        timeout=_NMCLI_CON_SHOW_TIMEOUT,
    )
    if proc.returncode != 0:
        logger.warning(
            "sweep_foreign_profiles_on_ap_iface: ``nmcli con show`` rc=%d - "
            "skipping; defensive sweep is best-effort.",
            proc.returncode,
        )
        return []
    candidates: set[str] = set()
    all_wifi_names: list[str] = []
    for line in proc.stdout.splitlines():
        # nmcli -t escapes colons inside fields with backslash; the
        # safe parse is to split on unescaped colons. With only 3
        # fields requested, name-with-colons appears at index 0 via
        # escape - split on raw ":" works because TYPE never contains
        # one and DEVICE is always a bare ifname.
        parts = line.split(":")
        if len(parts) < 3:
            continue
        device = parts[-2]
        conn_type = parts[-1]
        name = ":".join(parts[:-2]).replace("\\:", ":")
        if name == AP_CON_NAME:
            continue
        # Class A - active on the AP iface.
        if device == WIFI_IFACE:
            candidates.add(name)
        # Stash every wifi-type connection name for the Class B probe.
        if conn_type == "802-11-wireless":
            all_wifi_names.append(name)

    # Class B - pinned via connection.interface-name (may be inactive).
    # Per-name property query; tiny N (only wifi profiles), so the
    # extra nmcli round-trips are negligible compared to the bring-up
    # cost we're protecting.
    for name in all_wifi_names:
        if name in candidates:
            continue  # already flagged via Class A
        pin_proc = _w._run_nmcli_sync(
            ["-t", "-f", "connection.interface-name", "con", "show", name],
            timeout=_NMCLI_CON_SHOW_TIMEOUT,
        )
        if pin_proc.returncode != 0:
            continue
        # nmcli -t with one field returns ``connection.interface-name:VALUE``.
        # Empty/no-pin reads as ``connection.interface-name:`` or
        # ``connection.interface-name:--``.
        line = pin_proc.stdout.strip()
        _, _, pinned = line.partition(":")
        pinned = pinned.strip()
        if pinned == WIFI_IFACE:
            logger.warning(
                "Foreign wifi profile %r has connection.interface-name=%s but "
                "is currently inactive - will autoconnect onto the AP iface "
                "at next boot. Sweeping pre-emptively.",
                name,
                WIFI_IFACE,
            )
            candidates.add(name)
    deleted: list[str] = []
    for name in sorted(candidates):  # deterministic order for tests + logs
        logger.warning(
            "Foreign NM connection %r is holding %s - taking it down and "
            "deleting it so the AP can claim the iface. (This typically "
            "happens when something ran ``nmcli dev wifi connect <SSID>`` "
            "without ``--ifname wlan_sta``.)",
            name,
            WIFI_IFACE,
        )
        down = _w._run_nmcli_sync(["con", "down", name], timeout=_NMCLI_CON_DOWN_TIMEOUT)
        if down.returncode != 0:
            logger.warning(
                "sweep_foreign: ``con down %r`` rc=%d stderr=%s - proceeding to delete",
                name,
                down.returncode,
                down.stderr.strip()[:200],
            )
        delete = _w._run_nmcli_sync(["con", "delete", name], timeout=_NMCLI_CON_DOWN_TIMEOUT)
        if delete.returncode == 0:
            deleted.append(name)
        else:
            logger.warning(
                "sweep_foreign: ``con delete %r`` rc=%d stderr=%s - leaving in place",
                name,
                delete.returncode,
                delete.stderr.strip()[:200],
            )
    return deleted


def _wait_for_ap_active(
    timeout: int = _AP_ACTIVATION_WAIT_SECONDS,
) -> bool:
    """Poll nmcli for up to *timeout* seconds waiting for the AP to go live.

    Covers the case where ``nmcli con up`` returned non-zero (supplicant
    timeout) but NetworkManager subsequently auto-retried and succeeded.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _w._nmcli_ap_is_active():
            return True
        time.sleep(_AP_ACTIVATION_POLL_INTERVAL)
    return False


def _recreate_ap_profile_with_sae(
    ssid: str, psk: str, *, band: str = "bg", channel: int = 6
) -> subprocess.CompletedProcess[str] | None:
    """Recreate the AP NM connection from scratch with WPA3-SAE security.

    Used by the rotation self-heal path (``hotspot.ap_control``) when
    ``nmcli con modify`` rejects with ``key-mgmt: property is missing``
    because the existing profile carries inconsistent wifi-sec state
    from a prior mode swap (the 2026-05-14 demo failure). Same pattern
    the first-run bootstrap uses for SAE profiles (``_bring_up_ap``).

    Returns the ``con add`` CompletedProcess, or None if the delete
    raised. The bring-up path's open-mode delete-recreate is the
    closest analogue (``wifi.py`` around line 1691); this helper makes
    the same primitive reachable from rotation without copying the
    20-line bring-up function wholesale.
    """
    _w._run_nmcli_sync(
        ["con", "delete", AP_CON_NAME],
        timeout=_NMCLI_CON_DOWN_TIMEOUT,
    )
    # ``_scrub_netplan_ap_yaml`` removes the stale 90-NM-*.yaml mirror
    # NM auto-renders, which can otherwise re-introduce the inconsistent
    # security state on next NM start.
    _w._scrub_netplan_ap_yaml()
    return _w._run_nmcli_sync(
        [
            "con",
            "add",
            "type",
            "wifi",
            "ifname",
            WIFI_IFACE,
            "con-name",
            AP_CON_NAME,
            "autoconnect",
            "no",
            "connection.autoconnect-priority",
            "0",
            "ssid",
            ssid,
            "wifi.mode",
            "ap",
            "wifi.band",
            band,
            "wifi.channel",
            str(channel),
            "ipv4.method",
            "shared",
            "ipv6.method",
            "shared",
            "wifi-sec.key-mgmt",
            "sae",
            "wifi-sec.pmf",
            "required",
            "wifi-sec.proto",
            "rsn",
            "wifi-sec.pairwise",
            "ccmp",
            "wifi-sec.group",
            "ccmp",
            "wifi-sec.psk",
            psk,
        ],
        timeout=_NMCLI_CON_MODIFY_TIMEOUT,
    )


# ── State file I/O ──────────────────────────────────────────────────────


def _write_hotspot_state_sync(mode: str = "admin") -> bool:
    """Sync ``HOTSPOT_STATE_FILE`` with the live AP credentials.

    Returns True if the state file now matches a currently-broadcasting AP,
    False otherwise. The state file is ONLY written when the AP is both
    readable and actively broadcasting. Never raises.
    """
    try:
        creds = _w._nmcli_read_live_ap_credentials()
        if creds is None:
            logger.debug("hotspot state sync: AP profile not readable")
            return False
        if not _w._nmcli_ap_is_active():
            logger.debug("hotspot state sync: AP profile readable but not active")
            return False
        ssid, psk = creds
        state: dict[str, Any] = {
            "ssid": ssid,
            "password": psk,
            "ap_ip": AP_IP,
            "port": 80,
            "mode": mode,
        }
        atomic_write_json(_w.HOTSPOT_STATE_FILE, state)
        return True
    except Exception as exc:
        logger.debug("hotspot state sync failed: %s", exc)
        return False


def _clear_hotspot_state() -> None:
    """Remove the hotspot state file."""
    _w.HOTSPOT_STATE_FILE.unlink(missing_ok=True)


def _load_hotspot_state() -> dict | None:
    """Read hotspot state from the shared state file."""
    if not _w.HOTSPOT_STATE_FILE.exists():
        return None
    try:
        return json.loads(_w.HOTSPOT_STATE_FILE.read_text())
    except json.JSONDecodeError, OSError:
        return None


# ── Regdomain helpers ───────────────────────────────────────────────────
#
# All regdomain logic lives in ``server_support.regdomain`` (apply +
# verify) and ``server_support.settings_store`` (read precedence + paths).
# Imported at the top of this module for use by the AP lifecycle.


# ── WPA supplicant security status ──────────────────────────────────────


def _wpa_supplicant_ap_security() -> dict[str, str] | None:
    """Parse ``wpa_cli -i <iface> status`` for live AP security state.

    Returns a dict with keys ``mode``, ``key_mgmt``, ``pairwise_cipher``,
    ``group_cipher``, ``wpa_state`` - only the fields wpa_supplicant
    actually reports. Returns None on error.
    """
    try:
        proc = subprocess.run(  # noqa: S603
            ["sudo", "wpa_cli", "-i", WIFI_IFACE, "status"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except FileNotFoundError, subprocess.TimeoutExpired, OSError:
        return None
    if proc.returncode != 0:
        return None
    wanted = {"mode", "key_mgmt", "pairwise_cipher", "group_cipher", "wpa_state"}
    out: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if "=" not in line:
            continue
        key, _, val = line.partition("=")
        if key in wanted:
            out[key] = val
    return out or None
