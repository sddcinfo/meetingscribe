"""WAN orchestration: STA upstream + wired-link claim + per-iface probes.

This module is the **only** caller that mutates ``wlan_sta`` NM
profiles and the only one that claims a metric on the wired
``enP7s7`` profile. All AP-side concerns stay in :mod:`wifi`; this
module is strictly about reaching upstream.

Public surface:

* :func:`wan_up` - bring up an STA association for a stored profile
* :func:`wan_down` - tear down the active STA + delete the NM profile
* :func:`cleanup_orphan_sta_profiles` - boot-time helper (deletes
  ``meeting-scribe-sta-*`` profiles whose id ≠ current active id)
* :func:`wan_status` - read per-interface state (wired + WiFi)
* :func:`claim_wired_profile` - record + enforce route-metric on the
  wired profile so it deterministically wins as the default route
* :func:`probe_wlan_sta_connectivity` - interface-bound captive probe

All subprocess shell-outs go through :func:`_run` so tests can inject
deterministic argv→output mappings via :data:`NMCLI_RUNNER`.

The plaintext PSK only crosses one frame (this module) and one argv
(``nmcli con add/modify wifi-sec.psk <plaintext>``). No log statement
ever sees it; no ``repr`` ever returns it. See
``docs/plans/wifi-wan-gateway.md`` Synthesis for the residual
exposure model.
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import logging
import re
import shutil
import subprocess
from collections.abc import Awaitable, Callable
from pathlib import Path

from meeting_scribe.server_support import secrets, settings_store
from meeting_scribe.wifi import WIFI_IFACE
from meeting_scribe.wifi_channels import freq_to_channel as _channels_freq_to_channel
from meeting_scribe.wifi_sta import STA_IFACE, Security

logger = logging.getLogger(__name__)


# ── Constants ──────────────────────────────────────────────────


WIRED_IFACE_DEFAULT = "enP7s7"
WIRED_TARGET_METRIC = 100
STA_TARGET_METRIC = 600
# Prefer-STA posture: STA default-route metric drops BELOW the wired LAN
# (50 < wired's 100 target - and below a higher manually/claimed value too)
# so the WiFi STA wins whenever both uplinks are up. This is the
# "prefer Wi-Fi over wired LAN" toggle in the :4443 admin portal - for
# when the wired port is a defunct/secondary network (e.g. the GB10↔GB10
# crossover, which has no internet). Default posture (prefer_sta False)
# keeps STA at 600, ABOVE wired, so a directly-connected LAN always wins
# and the STA is a hot standby.
#
# NOTE: 50 (not the old 200) is deliberate - 200 sits ABOVE wired's 100,
# so the previous "prefer-STA" never actually beat a present LAN. Operators
# had to drop the metric by hand; this makes the toggle do what it says.
STA_PREFERRED_METRIC = 50


def _sta_route_metric() -> int:
    """STA default-route metric.

    ``prefer_sta`` True  → 50  (BELOW wired → STA wins when both up).
    ``prefer_sta`` False → 600 (ABOVE wired → LAN wins; STA hot standby).
    """
    if settings_store._effective_wan_prefer_sta():
        return STA_PREFERRED_METRIC
    return STA_TARGET_METRIC


STA_PROFILE_PREFIX = "meeting-scribe-sta-"

# Per-iface sysctl key for IPv6 disable. Applied before any NM up so
# the kernel never assigns a link-local v6 address to wlan_sta.
_V6_DISABLE_SYSCTL_KEY = f"net.ipv6.conf.{STA_IFACE}.disable_ipv6"

_NMCLI_TIMEOUT_SHORT = 8.0
_NMCLI_TIMEOUT_UP = 60.0
_CURL_PROBE_TIMEOUT = 6.0

# NM connectivity-check URL used by the per-iface probe.
_CAPTIVE_PROBE_URL = "http://nmcheck.gnome.org/check_network_status.txt"
_CAPTIVE_PROBE_EXPECTED = "NetworkManager is online"

# Upstream captive-portal sign-in (Cisco ISE Central Web Auth). The portal
# intercepts any plain-HTTP GET with a <meta refresh> to its gateway URL; we
# follow it to the server-rendered guest login page and POST the stored
# credentials + AUP acceptance so ISE issues a CoA and NATs our MAC out.
_PORTAL_UA = (
    "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)
_PORTAL_CURL_TIMEOUT = 20.0
# ISE pushes a CoA after a successful LoginSubmit; MAC authorization observed
# to land ~20 s later, so poll up to ~45 s.
_PORTAL_AUTH_POLL_TRIES = 15
_PORTAL_AUTH_POLL_INTERVAL = 3.0


# ── Subprocess seam (test injection point) ──────────────────────


RunnerFn = Callable[[list[str], float], Awaitable[subprocess.CompletedProcess]]


# NM CLI commands that mutate system connections / iface state need
# polkit auth that the systemd-managed service (running as the operator account)
# doesn't carry. The existing AP-side code in ``wifi.py`` prefixes
# ``sudo nmcli`` because the operator account has ``NOPASSWD: ALL`` on this box.
# Mirror that here so OPEN / WPA / band-bound profiles can all be
# created. Tests bypass this auto-prefix entirely because they replace
# :data:`NMCLI_RUNNER` rather than invoking :func:`_default_run`.
_AUTO_SUDO_FIRST_ARG: frozenset[str] = frozenset({"nmcli"})


async def _default_run(argv: list[str], timeout: float) -> subprocess.CompletedProcess:
    loop = asyncio.get_running_loop()
    if argv and argv[0] in _AUTO_SUDO_FIRST_ARG:
        # Fail fast when the binary is absent (wired LAN server without
        # NetworkManager): raising here lets every caller degrade before
        # a doomed sudo attempt spams PAM auth failures into the journal.
        if shutil.which(argv[0]) is None:
            raise FileNotFoundError(argv[0])
        argv = ["sudo", *argv]

    def _blocking() -> subprocess.CompletedProcess:
        return subprocess.run(  # noqa: S603
            argv,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )

    return await loop.run_in_executor(None, _blocking)


# Tests monkeypatch this with a recording stub. Production keeps the
# subprocess shell-out.
NMCLI_RUNNER: RunnerFn = _default_run


async def _run(
    argv: list[str], *, timeout: float = _NMCLI_TIMEOUT_SHORT
) -> subprocess.CompletedProcess:
    """Indirect every subprocess through this seam so tests can stub."""
    return await NMCLI_RUNNER(argv, timeout)


# ── Reconciliation hook ─────────────────────────────────────────


async def _real_reconcile() -> None:
    # Lazy import keeps the reconcile-hook decoupled at import time so
    # tests that don't touch the firewall path don't pull in wifi.py.
    from meeting_scribe.wifi import reconcile_network_state

    await reconcile_network_state()


# Tests override this with a recording stub. Production routes every
# transition through ``wifi.reconcile_network_state``.
RECONCILE_HOOK: Callable[[], Awaitable[None]] = _real_reconcile


# ── Per-iface IPv6 disable ─────────────────────────────────────


async def _ensure_wlan_sta_ipv6_disabled() -> None:
    """Set ``net.ipv6.conf.wlan_sta.disable_ipv6=1``.

    Must run BEFORE ``nmcli con up`` so the kernel never autoconfigures
    a link-local v6 address from the upstream RAs. Idempotent - sysctl
    silently no-ops on a repeat write.
    """
    proc = await _run(
        ["sudo", "sysctl", "-w", f"{_V6_DISABLE_SYSCTL_KEY}=1"],
        timeout=_NMCLI_TIMEOUT_SHORT,
    )
    if proc.returncode != 0:
        # Don't fail the whole wan_up over a sysctl write that may have
        # already been applied. But log loudly so the test/cutover
        # checklist catches misconfiguration.
        logger.warning(
            "sysctl %s=1 failed rc=%d stderr=%s",
            _V6_DISABLE_SYSCTL_KEY,
            proc.returncode,
            proc.stderr.strip()[:200],
        )


# ── NM profile presence helpers ────────────────────────────────


def _profile_name_for(profile_id: str) -> str:
    return f"{STA_PROFILE_PREFIX}{profile_id}"


async def _nm_profile_exists(name: str) -> bool:
    proc = await _run(["nmcli", "-t", "-f", "NAME", "con", "show"])
    if proc.returncode != 0:
        return False
    return any(line.strip() == name for line in proc.stdout.splitlines())


async def _owned_sta_profile_names() -> list[str]:
    """List NM connection names matching ``meeting-scribe-sta-*``."""
    proc = await _run(["nmcli", "-t", "-f", "NAME", "con", "show"])
    if proc.returncode != 0:
        return []
    return [
        line.strip()
        for line in proc.stdout.splitlines()
        if line.strip().startswith(STA_PROFILE_PREFIX)
    ]


# ── wan_up / wan_down ──────────────────────────────────────────


# ── Security enum → nmcli mapping ──────────────────────────────


def _key_mgmt_for(security: Security) -> str:
    """Map our ``Security`` enum to nmcli ``wifi-sec.key-mgmt`` values.

    ``open`` → empty (no ``wifi-sec`` section at all; the absence of
    the setting is what makes it truly open). ``unknown`` returns the
    empty string so the diff machinery treats it like open; callers
    are expected to refuse to associate before reaching the add path.
    """
    return {
        "open": "",
        "owe": "owe",
        "wpa2-psk": "wpa-psk",
        "wpa3-sae": "sae",
        "wpa-eap": "wpa-eap",
        "unknown": "",
    }[security]


def _profile_security(profile: dict) -> Security:
    """Resolve the security type from a stored WAN profile (dual-read).

    Phase 2 introduces ``security: Security`` as the canonical field.
    Profiles persisted by a pre-Phase-2 binary only carry the legacy
    ``open: bool`` + ``psk_ref`` fields; we derive ``security`` from
    them so those profiles still bring up correctly. After Phase 5 the
    legacy fallback can be removed (rollback window closes there).

    Legacy fallback rules:
      * ``open: True`` (with or without psk_ref) → open
      * No ``open`` field, no ``psk_ref`` → open (pre-Phase-2
                                                    convention for
                                                    plain hotspots -
                                                    forbidding it
                                                    would break every
                                                    existing legacy
                                                    profile)
      * ``psk_ref`` set → wpa2-psk
    """
    sec = profile.get("security")
    if sec in ("open", "owe", "wpa2-psk", "wpa3-sae", "wpa-eap", "unknown"):
        return sec
    if profile.get("open") is True:
        return "open"
    if profile.get("psk_ref"):
        return "wpa2-psk"
    # No ``security``, no ``open: True``, no ``psk_ref`` - treat as
    # plain open. Matches the pre-Phase-2 contract where the absence
    # of psk_ref implicitly meant "open".
    return "open"


# ── PSK-identity stamping ──────────────────────────────────────
#
# Plaintext PSKs are never observable through ``nmcli con show``, so
# secret-rotation detection uses psk-ref + salted psk-hash stamps in a
# sidecar JSON file. The full contract (stamp fields, OPEN-network
# empty stamps, and why NM's ``connection.user-data`` couldn't carry
# this on Ubuntu 24.04) is documented in :mod:`wan_stamps`, where the
# machinery lives; this module keeps only the test-seam override.


# Test seam: when set to a Path, _stamps_path returns it verbatim.
_STAMPS_PATH_OVERRIDE: Path | None = None


# Serializes STA bring-up across the daemon's concurrent callers. Inside
# the net daemon, the 30s reconcile loop (``reconciler.reconcile_once``)
# and the admin REST handler (``POST /api/admin/wan/up``) run in the SAME
# event loop and can both call ``wan_up`` - two overlapping ``nmcli con
# up`` on one wifi profile produce ``rc=4 "The base network connection
# was interrupted"`` and a deauth/reassoc churn ("failed to join a few
# times"). This lock makes the second caller wait for the first to finish
# instead of interrupting it. The reconciler additionally *skips* its
# bring-up when the lock is held (see ``wan_up_in_progress``) so ticks
# don't queue. Note: this is per-process - a separate ``sddc``/CLI
# invocation has its own lock, but the in-daemon overlap is the reported
# failure mode.
_WAN_UP_LOCK = asyncio.Lock()


def wan_up_in_progress() -> bool:
    """True when a ``wan_up`` is currently running in this process.

    The reconciler consults this to skip its STA bring-up rather than
    block behind an operator-initiated (REST/CLI) ``wan_up`` already in
    flight - avoids piling up redundant association attempts.
    """
    return _WAN_UP_LOCK.locked()


async def wan_up(
    profile_id: str,
    *,
    retune_ap: bool = True,
    force_retune: bool = True,
    abort_if_clients: bool = False,
    scan_channels: list[int] | None = None,
    allow_weak_signal: bool = False,
) -> dict:
    """Bring up the upstream STA association for ``profile_id``.

    Thin serialization wrapper around :func:`_wan_up_locked` - holds
    ``_WAN_UP_LOCK`` for the whole bring-up so concurrent in-process
    callers can't interrupt each other's ``nmcli con up``. See the lock's
    comment for the race this prevents.

    ``abort_if_clients`` (used by the periodic reconcile, not operator-initiated
    calls): re-check AP clients right before the disruptive STA rescan and abort
    with ``WanUpError("clients_connected")`` if any are present or the count is
    unknown, so chasing an uplink never sweeps the single radio out from under
    connected clients.
    """
    async with _WAN_UP_LOCK:
        return await _wan_up_locked(
            profile_id,
            retune_ap=retune_ap,
            force_retune=force_retune,
            abort_if_clients=abort_if_clients,
            scan_channels=scan_channels,
            allow_weak_signal=allow_weak_signal,
        )


async def _wan_up_locked(
    profile_id: str,
    *,
    retune_ap: bool = True,
    force_retune: bool = True,
    abort_if_clients: bool = False,
    scan_channels: list[int] | None = None,
    allow_weak_signal: bool = False,
) -> dict:
    """Bring up the upstream STA association for ``profile_id``.

    Phase 3 flow (channel coexistence + diff-then-mutate):

    1. Scan-driven BSS preflight: pick one ``TargetBss`` carrying
       ``{ssid, bssid, band, channel}`` so the AP retune and STA
       activation land on the same physical BSS. Raises
       ``WanUpError("ssid_not_visible")`` when no compatible BSS shows.
    2. AP retune via :func:`wifi_coord.retune_ap_to`, skipped when the
       AP is already on the target channel. ``force_retune`` defaults
       ``True`` (the AP MUST share the STA's channel on the single-radio
       MT7925, so a connected guest can't be allowed to block it); pass
       ``force_retune=False`` from a confirm-dialog surface. DFS is never
       a valid target (selection drops it upstream); the coordinator keeps
       a defensive refusal that surfaces ``WanUpError("uplink_dfs_only")``
       before any STA activation.
    3. Diff-then-mutate the STA profile, pinning ``target.bssid`` so
       NM/wpa_supplicant can't free-roam to a different-channel BSS.
    4. ``nmcli con up`` the STA profile.
    5. Post-association verify: read ``iw dev wlan_sta link`` and confirm
       the connected BSSID + channel match; raise
       ``WanUpError("bss_drift")`` on mismatch.

    If a different profile is active, :func:`wan_down` runs first so we
    never leave two owned profiles on disk. Returns
    ``{"retune": RetuneResult | None, "associated_bss": <bssid>}``;
    final invariant: exactly one active ``meeting-scribe-sta-<id>``.
    """
    profile = settings_store._find_wan_profile_by_id(profile_id)
    if profile is None:
        raise ValueError(f"no wan profile with id {profile_id!r}")

    # If another profile is currently marked active, tear it down so
    # the on-disk set stays at exactly one owned profile. The _locked
    # variant: this caller already holds _WAN_UP_LOCK (the public
    # wan_down acquires it and would deadlock).
    current_active = settings_store._effective_wan_active_profile_id()
    if current_active is not None and current_active != profile_id:
        await _wan_down_locked()

    # Sysctl v6 disable BEFORE assoc so kernel never autoconfigures v6.
    await _ensure_wlan_sta_ipv6_disabled()

    # Make sure the wlan_sta virtual interface exists. We import lazily
    # to keep the test surface narrow (sta_iface_ensure shells out).
    from meeting_scribe.wifi_sta import sta_iface_ensure

    await sta_iface_ensure()

    # Resolve the security type from the profile. Phase 2 path:
    # ``security`` is the canonical field; ``open: bool`` is the
    # legacy fallback (dual-read so a pre-Phase-2 binary's profiles
    # still bring up correctly).
    security = _profile_security(profile)
    if security == "wpa-eap":
        raise RuntimeError(
            "WPA-Enterprise upstream profiles are not yet supported "
            "(no EAP credential model in v1). Reject at create instead."
        )
    if security == "unknown":
        raise RuntimeError(
            f"profile {profile_id!r} has unknown security type - refusing to associate"
        )

    # Open / OWE networks have no PSK; skip the decrypt step. WPA-PSK /
    # SAE resolve at the boundary and propagate SecretNotFoundError /
    # SecretDecryptError so the CLI/REST layer can report a clean
    # message.
    psk_ref = profile.get("psk_ref")
    needs_psk = security in ("wpa2-psk", "wpa3-sae")
    psk: str | None = secrets.resolve_psk(psk_ref) if (needs_psk and psk_ref) else None

    name = _profile_name_for(profile_id)
    ssid = profile["ssid"]
    profile_bssid = profile.get("bssid")
    # Older profiles omit ``band`` entirely; normalize to ``"auto"``.
    profile_band = profile.get("band") or "auto"
    # Sticky weak-signal opt-in: once forced (CLI/UI), the profile
    # remembers it so the reconciler's re-up doesn't fail the floor
    # check every tick and back off forever.
    allow_weak_signal = allow_weak_signal or bool(profile.get("allow_weak_signal"))

    # ── Phase 3.2: scan-driven BSS preflight ───────────────────────
    # Pick the exact BSS the AP+STA will lock onto. Carries band and
    # channel so the retune (next step) doesn't have to infer them.
    scan_entries = await scan_upstream(abort_if_clients=abort_if_clients, channels=scan_channels)
    target_candidates = [e for e in scan_entries if e.ssid == ssid]

    # Co-channel-only: ``retune_ap=False`` (the reconciler) must NOT move the AP, so
    # restrict candidates to the AP's channel and abort off-channel before STA up.
    if not retune_ap:
        from meeting_scribe import wifi as _wifi_ap

        _ap_ch = await _wifi_ap.runtime_ap_channel()
        target_candidates = filter_co_channel(target_candidates, _ap_ch)

    target = choose_target_bss(
        target_candidates,
        profile_bssid=profile_bssid,
        profile_band=profile_band,
        allow_weak_signal=allow_weak_signal,
    )

    # ── Phase 3.3: AP retune (if needed) ──────────────────────────
    retune_result = None
    if retune_ap:
        from meeting_scribe import wifi, wifi_coord

        current_ap_ch = await wifi.runtime_ap_channel()
        if current_ap_ch != target.channel:
            retune_result = await wifi_coord.retune_ap_to(target, force=force_retune)
            if retune_result.skipped and retune_result.reason == "dfs_refused":
                # Defensive: selection already drops DFS, but if a DFS target ever
                # reaches the coordinator it refuses the move and leaves the AP
                # untouched. Abort here BEFORE any STA activation so the STA never
                # comes up on a channel the AP was not moved to.
                raise WanUpError(
                    "uplink_dfs_only",
                    target_channel=retune_result.target_channel,
                    target_band=retune_result.target_band,
                    current_channel=retune_result.current_channel,
                )
            if retune_result.skipped and retune_result.reason in (
                "guests_connected",
                "client_count_unknown",
            ):
                # Clients present (or the count is unknown) and force=False:
                # abort rather than proceed to STA activation on a channel the
                # AP was not retuned to. Surface a structured error so REST can
                # reply with 409.
                raise WanUpError(
                    retune_result.reason,
                    clients=retune_result.clients,
                    target_channel=retune_result.target_channel,
                    target_band=retune_result.target_band,
                    current_channel=retune_result.current_channel,
                )

    # The STA profile gets pinned to the chosen BSSID so NM doesn't
    # silently re-roam to a different BSS of the same ESSID at a
    # different channel after the retune. If the operator already
    # pinned a BSSID in the profile (which we validated matched at the
    # preflight step), keep that value as-is.
    bssid = target.bssid  # always pin to the chosen BSS for this activation
    # Band: preserve the operator's intent (``auto`` stays auto). The
    # BSSID pin is the architectural guarantee - band is informational
    # for the supplicant only. ``retune_ap_to`` already used
    # ``target.band`` to configure the AP correctly.
    band = profile_band

    # Map security enum → nmcli ``wifi-sec.key-mgmt`` value. This is
    # the canonical mapping consulted by both the add path (writes
    # the field) and the diff machinery (compares against live state).
    desired_key_mgmt = _key_mgmt_for(security)
    desired_psk_hash = _psk_hash(psk, profile_id)

    live = await _read_live_profile(name)
    if live is None:
        await _nm_add_profile(
            name,
            security=security,
            ssid=ssid,
            bssid=bssid,
            band=band,
            psk=psk,
            psk_ref=psk_ref,
            psk_hash_value=desired_psk_hash,
            profile_id=profile_id,
        )
    else:
        drift = _profile_drift(
            live,
            desired_key_mgmt=desired_key_mgmt,
            desired_psk_ref=psk_ref,
            desired_psk_hash=desired_psk_hash,
            desired_ssid=ssid,
            desired_bssid=bssid,
            desired_band=band,
        )
        logger.info(
            "wan_up drift=%s name=%s security=%s psk_ref=%r target_bss=%s ch=%d",
            drift,
            name,
            security,
            psk_ref,
            bssid,
            target.channel,
        )
        if drift in ("security_class", "psk_rotation"):
            # The only path that can change ``wifi-sec.*`` cleanly. Also
            # the only path that can swap a NM-stored PSK. Recreate
            # ensures the live profile shape matches desired exactly,
            # and re-stamps psk-ref/psk-hash.
            await _run(
                ["nmcli", "con", "delete", name],
                timeout=_NMCLI_TIMEOUT_SHORT,
            )
            await _nm_add_profile(
                name,
                security=security,
                ssid=ssid,
                bssid=bssid,
                band=band,
                psk=psk,
                psk_ref=psk_ref,
                psk_hash_value=desired_psk_hash,
                profile_id=profile_id,
            )
        elif drift == "benign":
            await _nm_modify_benign(name, ssid=ssid, bssid=bssid, band=band)
        # drift == "none" → no mutation; just ``con up`` below.

    # Discard the local plaintext PSK reference now that nmcli owns it.
    del psk

    # Bring up. ``con up`` is idempotent - re-applying on an active
    # connection is a no-op.
    up = await _run(["nmcli", "con", "up", name], timeout=_NMCLI_TIMEOUT_UP)
    if up.returncode != 0:
        raise RuntimeError(
            f"nmcli con up {name} failed rc={up.returncode}: {up.stderr.strip()[:200]}"
        )

    # ── Phase 3.3a: post-association verification ──────────────────
    # The supplicant CAN drift to a different BSS during association in
    # rare cases (BSSID pin ignored, race during retune, etc.). Read the
    # actual associated BSSID + channel from ``iw dev wlan_sta link``
    # and refuse to claim success if it differs from the target.
    actual = await _read_sta_link_info()
    if actual is not None and (
        actual["bssid"] != target.bssid or actual["channel"] != target.channel
    ):
        raise WanUpError(
            "bss_drift",
            expected_bssid=target.bssid,
            expected_channel=target.channel,
            actual_bssid=actual["bssid"],
            actual_channel=actual["channel"],
        )

    settings_store._set_wan_active_profile_id(profile_id)
    # Stamp association facts onto the saved profile: the locked channel
    # (shown next to the BSSID in CLI/UI) + when, + the sticky opt-in.
    stamped = dict(profile)
    stamped["channel"] = target.channel
    stamped["last_seen"] = _dt.datetime.now(_dt.UTC).isoformat(timespec="seconds")
    if allow_weak_signal:
        stamped["allow_weak_signal"] = True
    settings_store._save_wan_profile(stamped)
    # STA up at metric 600; pin wired LAN to 100 so it outranks the uplink (no gw steal).
    await enforce_wired_preferred()
    await RECONCILE_HOOK()
    return {"retune": retune_result, "associated_bss": target.bssid}


async def _read_sta_link_info() -> dict | None:
    """Parse ``iw dev wlan_sta link`` into ``{bssid, channel}``.

    Returns ``None`` when the iface is not associated (parser miss) so
    the caller can choose whether to fail-closed (treat as drift) or
    fail-open (assume the supplicant is still settling). The current
    Phase 3.3a integration treats ``None`` as a soft pass - the
    structured-drift check only fires when we got a definite reading
    that disagrees with the target.
    """
    proc = await _run(["iw", "dev", STA_IFACE, "link"], timeout=_NMCLI_TIMEOUT_SHORT)
    if proc.returncode != 0:
        return None
    bssid_m = re.search(r"Connected to\s+([0-9a-f:]{17})", proc.stdout, re.IGNORECASE)
    freq_m = re.search(r"^\s*freq:\s+(\d+)", proc.stdout, re.MULTILINE)
    if not bssid_m or not freq_m:
        return None
    freq_mhz = int(freq_m.group(1))
    return {
        "bssid": bssid_m.group(1).lower(),
        "channel": _freq_to_channel(freq_mhz),
        "freq_mhz": freq_mhz,
    }


# MHz → 802.11 channel number; canonical implementation in the
# ``wifi_channels`` leaf (same table wifi_sta uses).
_freq_to_channel = _channels_freq_to_channel


async def _nm_add_profile(
    name: str,
    *,
    security: Security,
    ssid: str,
    bssid: str | None,
    band: str,
    psk: str | None,
    psk_ref: str | None,
    psk_hash_value: str,
    profile_id: str,
) -> None:
    """Create a fresh NM profile, branching on ``security``.

    The security enum is the single source of truth - never compute
    "is this open" from ``psk is None`` (open and OWE both have no
    PSK but produce very different nmcli profiles).

    Branches:
      ``open``     - no ``wifi-sec.*`` args at all. NM stores no
                     802-11-wireless-security section, the only shape
                     that reads back as a truly open network. (Setting
                     ``wifi-sec.key-mgmt=none`` would create a WEP
                     profile - the architectural anti-pattern this
                     phase systematically eliminates.)
      ``owe``      - ``wifi-sec.key-mgmt=owe`` + PMF required.
      ``wpa2-psk`` - ``wifi-sec.key-mgmt=wpa-psk`` + PSK plaintext.
      ``wpa3-sae`` - ``wifi-sec.key-mgmt=sae`` + PMF required + PSK
                     plaintext. (NM's wpa-psk handles SAE clients via
                     transition mode; this branch is for operators
                     who want SAE-only intent recorded.)
      ``wpa-eap``  - never reached on add: validation rejects EAP at
                     the boundary because the EAP credential model
                     isn't shipped in v1.
    """
    del profile_id  # captured by the caller for the hash salt only
    args = [
        "nmcli",
        "con",
        "add",
        "type",
        "wifi",
        "ifname",
        STA_IFACE,
        "con-name",
        name,
        "ssid",
        ssid,
    ]
    if bssid:
        # ``con add`` needs the fully-qualified property; the bare ``bssid``
        # shorthand (unlike ``ssid``) is rejected with "invalid <setting>".
        args += ["802-11-wireless.bssid", bssid]
    if security == "owe":
        args += [
            "wifi-sec.key-mgmt",
            "owe",
            "wifi-sec.pmf",
            "required",
        ]
    elif security == "wpa2-psk":
        if psk is None:
            raise RuntimeError("wpa2-psk profile requires a PSK; got None")
        args += [
            "wifi-sec.key-mgmt",
            "wpa-psk",
            "wifi-sec.psk",
            psk,
        ]
    elif security == "wpa3-sae":
        if psk is None:
            raise RuntimeError("wpa3-sae profile requires a PSK; got None")
        args += [
            "wifi-sec.key-mgmt",
            "sae",
            "wifi-sec.pmf",
            "required",
            "wifi-sec.psk",
            psk,
        ]
    elif security == "open":
        # Deliberately no wifi-sec.* args. See docstring.
        pass
    else:
        # ``wpa-eap`` / ``unknown`` should never reach here - validated
        # earlier in wan_up. Defensive raise so this function stays a
        # safe boundary even if a caller bypasses validation.
        raise RuntimeError(f"_nm_add_profile cannot create profile with security={security!r}")
    args += [
        "ipv4.method",
        "auto",
        "ipv4.route-metric",
        str(_sta_route_metric()),
        "ipv6.method",
        "disabled",
        "connection.autoconnect",
        "no",
    ]
    if band in ("a", "bg"):
        # Constrain the supplicant to a single band. Omit the property
        # entirely when "auto" so NM lets the supplicant pick across
        # bands and roam freely.
        args += ["wifi.band", band]
    proc = await _run(args, timeout=_NMCLI_TIMEOUT_UP)
    if proc.returncode != 0:
        raise RuntimeError(
            f"nmcli con add {name} failed rc={proc.returncode}: {proc.stderr.strip()[:200]}"
        )
    # Stamp the psk-ref + psk-hash AFTER nmcli accepts the profile so a
    # future ``wan_up`` can classify drift without ever needing the
    # plaintext PSK back. Sidecar JSON; see ``_stamps_path``.
    _write_stamp(name, psk_ref, psk_hash_value)


async def _nm_modify_benign(
    name: str,
    *,
    ssid: str,
    bssid: str | None,
    band: str,
) -> None:
    """In-place modify that ONLY touches ``802-11-wireless.*`` + routing.

    Called only when :func:`_profile_drift` returns ``"benign"`` (SSID
    or BSSID or band changed, but security identity is unchanged). This
    function MUST NEVER emit ``wifi-sec.*`` args - that's the
    architectural guarantee that prevents the old WEP-via-key-mgmt-none
    bug from ever recurring.
    """
    args = [
        "nmcli",
        "con",
        "modify",
        name,
        "802-11-wireless.ssid",
        ssid,
        "ipv4.method",
        "auto",
        "ipv4.route-metric",
        str(_sta_route_metric()),
        "ipv6.method",
        "disabled",
        "connection.autoconnect",
        "no",
    ]
    # nmcli expects ``-`` prefix to clear a property (e.g. clear a stale
    # BSSID pin when caller passes bssid=None, or clear ``wifi.band``
    # when caller flips back to auto).
    if bssid:
        args += ["802-11-wireless.bssid", bssid]
    else:
        args += ["-802-11-wireless.bssid", ""]
    if band in ("a", "bg"):
        args += ["wifi.band", band]
    else:
        args += ["-wifi.band", ""]
    proc = await _run(args, timeout=_NMCLI_TIMEOUT_UP)
    if proc.returncode != 0:
        raise RuntimeError(
            f"nmcli con modify {name} failed rc={proc.returncode}: {proc.stderr.strip()[:200]}"
        )


async def wan_status() -> dict:
    """Return per-interface status. No global ``nmcli connectivity`` mixing."""
    wired_iface = WIRED_IFACE_DEFAULT
    wired_up = await _iface_link_up(wired_iface)
    wired_lease = await _iface_v4_lease(wired_iface) if wired_up else None
    wired_profile = await _active_connection_name(wired_iface)
    wired_metric = await _read_route_metric(wired_profile) if wired_profile else None

    sta_up = (
        await _iface_link_up(STA_IFACE) if Path(f"/sys/class/net/{STA_IFACE}").exists() else False
    )
    sta_lease = await _iface_v4_lease(STA_IFACE) if sta_up else None
    sta_profile_name: str | None = None
    active_id = settings_store._effective_wan_active_profile_id()
    if active_id:
        candidate = _profile_name_for(active_id)
        if await _nm_profile_exists(candidate):
            sta_profile_name = candidate
    sta_metric = await _read_route_metric(sta_profile_name) if sta_profile_name else None
    sta_ssid, sta_bssid, sta_signal = await _sta_ssid_and_signal() if sta_up else (None, None, None)
    if sta_up:
        connectivity, portal_url = await probe_wlan_sta_connectivity()
    else:
        connectivity, portal_url = "none", None

    default_iface = await _default_route_iface()

    # Phase 3: surface live AP channel + station count so the UI can
    # render the channel-mismatch pill + guest-warning modal without
    # a second round-trip. Both helpers fail-open (return None / 0).
    from meeting_scribe import wifi as _wifi

    ap_channel = await _wifi.runtime_ap_channel()
    ap_station_count = await _wifi.runtime_ap_station_count()

    return {
        "wired": {
            "iface": wired_iface,
            "up": wired_up,
            "lease": wired_lease,
            "profile_name": wired_profile,
            "route_metric": wired_metric,
            "default_route": default_iface == wired_iface,
        },
        "wifi": {
            "iface": STA_IFACE,
            "up": sta_up,
            "lease": sta_lease,
            "profile_name": sta_profile_name,
            "ssid": sta_ssid,
            "bssid": sta_bssid,
            "signal_dbm": sta_signal,
            "route_metric": sta_metric,
            "default_route": default_iface == STA_IFACE,
            "connectivity": connectivity,
            "portal_url": portal_url,
        },
        "ap": {
            "iface": WIFI_IFACE,
            # The serving profile's SSID (fixed "Dell Meeting <pin>" convention)
            # so the :4443 console can NAME the hotspot on its network card in
            # every non-splat mode instead of showing only channel + clients.
            "ssid": _wifi._admin_ssid(),
            "channel": ap_channel,
            "station_count": ap_station_count,
        },
        "active_default": default_iface,
        # Drives the "Prefer Wi-Fi over wired LAN" toggle in the :4443
        # admin portal's Advanced section.
        "prefer_sta": settings_store._effective_wan_prefer_sta(),
    }


# ── Captive-portal poller ──────────────────────────────────────


_CAPTIVE_POLL_INTERVAL_NON_FULL_S = 5.0
_CAPTIVE_POLL_INTERVAL_FULL_S = 30.0


async def _poll_captive_state(
    interval_s: float | None = None,
) -> None:
    """Periodic per-iface captive-portal probe; cache result in settings.

    Started as an asyncio task by the server lifespan when a WAN
    profile is active. Persists each result so the admin UI can render
    without re-probing. Never raises - long-running task is robust to
    transient subprocess failures.

    Adaptive cadence: 5 s while STA reports ``connectivity ∈ {portal,
    limited, none}`` so the UI sees the transition to ``full`` within
    seconds of the operator clearing the captive portal; back to 30 s
    once ``full`` to avoid burning a curl probe every 5 s for normal
    operation. The fixed-interval form (``interval_s`` passed
    explicitly) is preserved for tests / legacy callers.
    """
    while True:
        next_sleep = interval_s if interval_s is not None else _CAPTIVE_POLL_INTERVAL_FULL_S
        try:
            if settings_store._effective_wan_active_profile_id() is not None:
                conn, url = await probe_wlan_sta_connectivity()
                settings_store._save_wan_captive_state(
                    STA_IFACE,
                    connectivity=conn,
                    portal_url=url,
                    probed_at=_dt.datetime.now(_dt.UTC).isoformat(timespec="seconds"),
                )
                # Adaptive cadence: only applies when the caller didn't
                # pin an explicit interval. Tests that pass interval_s
                # keep deterministic timing.
                if interval_s is None:
                    next_sleep = (
                        _CAPTIVE_POLL_INTERVAL_FULL_S
                        if conn == "full"
                        else _CAPTIVE_POLL_INTERVAL_NON_FULL_S
                    )
        except Exception:
            logger.exception("captive-state poll iteration failed")
        await asyncio.sleep(next_sleep)


# ── Extracted subsystems (re-exported for back-compat + test patch surface) ──
# The stamps / live-profile / drift helpers were lifted into wan_stamps.py to
# keep this module under the size ceiling. Re-exported here so the staying
# core (wan_up / _nm_add_profile / _wan_up_locked) keeps calling them by their
# original ``wifi_wan.X`` names. The sibling reaches _STAMPS_PATH_OVERRIDE / _run
# back through ``import meeting_scribe.wifi_wan as _wan``.
from meeting_scribe.wan_portal import (  # noqa: F401
    _active_connection_name,
    _attr,
    _curl_sta,
    _default_route_iface,
    _iface_link_up,
    _iface_v4_lease,
    _parse_login_form,
    _portal_login_cisco_ise,
    _portal_login_generic_form,
    _sta_ssid_and_signal,
    portal_credential_keys,
    portal_login,
    probe_wlan_sta_connectivity,
)
from meeting_scribe.wan_scan import (  # noqa: F401
    SsidGroup,
    TargetBss,
    WanUpError,
    WiredClaim,
    _parse_iface_state,
    _parse_nmcli_wifi_list,
    _read_route_metric,
    _split_nmcli_terse,
    band_label,
    channel_to_band,
    channel_to_freq,
    choose_target_bss,
    claim_wired_profile,
    consolidate_scan,
    drop_dfs,
    enforce_wired_metric,
    enforce_wired_preferred,
    filter_co_channel,
    scan_upstream,
    scan_upstream_consolidated,
)
from meeting_scribe.wan_stamps import (  # noqa: F401
    _LIVE_PROFILE_FIELDS,
    ProfileDrift,
    _delete_stamp,
    _load_stamps,
    _profile_drift,
    _psk_hash,
    _read_live_profile,
    _read_stamp,
    _save_stamps,
    _stamps_path,
    _write_stamp,
)
from meeting_scribe.wan_warp import (  # noqa: F401
    _WGCF_IFACE,
    _WGCF_NM_CON_NAME,
    _wan_down_locked,
    apply_prefer_sta,
    cleanup_orphan_sta_profiles,
    enforce_wgcf_autoconnect_off,
    ensure_warp_down,
    wan_down,
)
