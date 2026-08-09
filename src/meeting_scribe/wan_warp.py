"""WARP/WGCF teardown + prefer-STA toggle + STA-profile cleanup.

Extracted from wifi_wan.py to keep it under the size ceiling. Reaches the
``_run`` seam, ``RECONCILE_HOOK``, and the patched core functions through
``_wan`` so test patches on ``meeting_scribe.wifi_wan.<name>`` still
intercept; stable constants are imported by value. wifi_wan.py re-exports
these at its bottom.
"""

from __future__ import annotations

import logging

import meeting_scribe.wifi_wan as _wan
from meeting_scribe.server_support import settings_store
from meeting_scribe.wifi_sta import STA_IFACE
from meeting_scribe.wifi_wan import _NMCLI_TIMEOUT_SHORT, _NMCLI_TIMEOUT_UP

logger = logging.getLogger("meeting_scribe.wifi_wan")


async def apply_prefer_sta(enable: bool) -> dict:
    """Set the prefer-Wi-Fi-over-LAN posture and apply it live, AP-safely.

    Persists ``wan_prefer_sta`` then re-stamps the active STA profile's
    ``ipv4.route-metric`` to :func:`_sta_route_metric` and runs ``nmcli
    device reapply wlan_sta``.

    Crucially this does NOT call :func:`wan_up`: wan_up rescans + may
    retune the AP onto the upstream's channel, which can bounce the AP
    and drop every connected guest. A route-metric change needs none of
    that - ``device reapply`` re-applies the connection's IP/routing to
    the already-associated STA in place (no re-auth, no AP involvement),
    so the default route flips without disturbing the AP or the STA
    association.

    Returns ``{"prefer_sta", "sta_metric", "applied", "default_route"}``.
    ``applied`` is False when there's no active STA profile to stamp
    (the setting is still persisted and takes effect on the next
    ``wan up``).
    """
    settings_store._set_wan_prefer_sta(enable)
    metric = _wan._sta_route_metric()

    active_id = settings_store._effective_wan_active_profile_id()
    name = _wan._profile_name_for(active_id) if active_id else None
    if name is None or not await _wan._nm_profile_exists(name):
        logger.info(
            "apply_prefer_sta: prefer_sta=%s persisted; no active STA profile to "
            "re-stamp (takes effect on next wan up)",
            enable,
        )
        return {
            "prefer_sta": enable,
            "sta_metric": metric,
            "applied": False,
            "default_route": await _wan._default_route_iface(),
        }

    modify = await _wan._run(
        ["nmcli", "con", "modify", name, "ipv4.route-metric", str(metric)],
        timeout=_NMCLI_TIMEOUT_UP,
    )
    if modify.returncode != 0:
        raise RuntimeError(
            f"nmcli con modify {name} ipv4.route-metric failed "
            f"rc={modify.returncode}: {modify.stderr.strip()[:200]}"
        )
    # Re-apply the connection to the live device in place - updates the
    # default-route metric without deactivating (no STA re-auth, no AP
    # touch). Best-effort: if reapply fails the new metric is already on
    # the profile and lands on the next activation.
    reapply = await _wan._run(["nmcli", "device", "reapply", STA_IFACE], timeout=_NMCLI_TIMEOUT_UP)
    if reapply.returncode != 0:
        logger.warning(
            "apply_prefer_sta: `nmcli device reapply %s` rc=%d: %s - metric is on "
            "the profile and will apply on next activation",
            STA_IFACE,
            reapply.returncode,
            reapply.stderr.strip()[:200],
        )
    logger.info(
        "apply_prefer_sta: prefer_sta=%s → STA %s metric=%d (reapply rc=%d)",
        enable,
        name,
        metric,
        reapply.returncode,
    )
    return {
        "prefer_sta": enable,
        "sta_metric": metric,
        "applied": True,
        "default_route": await _wan._default_route_iface(),
    }


async def wan_down() -> None:
    """Tear down the active STA and delete the owned NM profile.

    Deleting the profile removes ``/etc/NetworkManager/system-connections/
    meeting-scribe-sta-<id>.nmconnection`` and the persisted PSK with
    it. Clears ``wan_active_profile_id``. Idempotent - safe to call
    when nothing is active.

    Serialized against ``wan_up`` via the same ``_WAN_UP_LOCK``: a REST /
    CLI tear-down landing mid-``wan_up`` used to delete the NM profile
    between the add and the ``con up`` (or between activation and the
    stamp write), leaving a half-activated STA. Internal callers that
    already hold the lock use :func:`_wan_down_locked`.
    """
    async with _wan._WAN_UP_LOCK:
        await _wan_down_locked()


async def _wan_down_locked() -> None:
    """Tear-down body; caller must hold ``_WAN_UP_LOCK``."""
    active = settings_store._effective_wan_active_profile_id()
    if active is None:
        # Nothing claimed in settings, but a stray owned profile may
        # still be on disk from an earlier crash. Run the orphan sweep
        # so callers can rely on a clean state after wan_down.
        await cleanup_orphan_sta_profiles()
        await _wan.RECONCILE_HOOK()
        return

    name = _wan._profile_name_for(active)
    # con down - ignore rc (may already be inactive).
    await _wan._run(["nmcli", "con", "down", name], timeout=_NMCLI_TIMEOUT_UP)
    # con delete - best-effort; if the profile is already gone, that's
    # a successful end state.
    await _wan._run(["nmcli", "con", "delete", name], timeout=_NMCLI_TIMEOUT_SHORT)
    # Drop the sidecar stamp so a future ``wan_up`` of a new profile
    # under the same name (same uuid4 string) starts fresh.
    _wan._delete_stamp(name)
    settings_store._set_wan_active_profile_id(None)
    await _wan.RECONCILE_HOOK()


async def cleanup_orphan_sta_profiles() -> int:
    """Delete ``meeting-scribe-sta-*`` profiles whose id ≠ active.

    Returns the number of profiles deleted. By design, the active
    profile is **preserved** across reboot (v1 PSK-at-rest decision);
    only profiles abandoned by prior ``set-active`` changes without
    a clean down are removed.
    """
    active = settings_store._effective_wan_active_profile_id()
    active_name = _wan._profile_name_for(active) if active else None
    names = await _wan._owned_sta_profile_names()
    deleted = 0
    for n in names:
        if n == active_name:
            continue
        proc = await _wan._run(["nmcli", "con", "delete", n], timeout=_NMCLI_TIMEOUT_SHORT)
        if proc.returncode == 0:
            deleted += 1
            _wan._delete_stamp(n)
        else:
            logger.warning(
                "nmcli con delete %s failed rc=%d: %s",
                n,
                proc.returncode,
                proc.stderr.strip()[:200],
            )
    # Sweep orphan sidecar stamps too - any stamp whose con-name no
    # longer corresponds to a known profile (active or otherwise).
    stamps = _wan._load_stamps()
    known = {active_name} if active_name else set()
    known.update(_wan._profile_name_for(p["id"]) for p in settings_store._load_wan_profiles())
    drop = [n for n in stamps if n not in known]
    if drop:
        for n in drop:
            del stamps[n]
        _wan._save_stamps(stamps)
    return deleted


# ── WARP autoconnect drift watchdog ───────────────────────────


# Name of the WARP/wgcf NM connection. Imported here as a string so
# this module doesn't have to depend on sddc-cli (the canonical source
# in sddc/commands/warp.py:_WG_CON_NAME); both sides agree on the
# wire-format. If this ever changes, update both ends in lockstep.
_WGCF_NM_CON_NAME = "wgcf-profile"


async def enforce_wgcf_autoconnect_off() -> dict:
    """Defensive: force the WARP NM connection to ``autoconnect=no``.

    The architectural failure mode this guards against:

        NM starts (boot / network-online.target / DBus restart) →
        wgcf-profile has ``autoconnect=yes`` from a prior session →
        NM brings it up before the STA is even associated to an
        upstream → wgcf claims the default route + DNS=1.1.1.1 →
        WireGuard can't tunnel through the captive intercept →
        appliance becomes unreachable until the operator finds
        someone with a console.

    ``sddc gb10 warp up`` already sets ``autoconnect=no`` on every
    invocation, AND ``sddc gb10 warp down`` deletes the connection
    entirely (Phase 3-WARP-1). This watchdog catches the remaining
    drift surface: someone (manual nmcli, gnome-control-center, an
    old wgcf installer) re-imports the connection with the default
    ``autoconnect=yes``. Runs once at meeting-scribe startup; logs
    + reverts; no recurring poll (the drift is rare and
    one-time-on-import, not continuous).

    Returns a status dict for log + diagnostics surfacing:

      ``{present, autoconnect_before, autoconnect_after, forced}``

    Caller is expected to log + carry on. Never raises - this is a
    fail-open defensive layer; the main app must boot even if the
    wgcf state is weird.
    """
    proc = await _wan._run(
        [
            "nmcli",
            "-t",
            "-f",
            "connection.autoconnect,connection.autoconnect-retries",
            "con",
            "show",
            _WGCF_NM_CON_NAME,
        ],
        timeout=_NMCLI_TIMEOUT_SHORT,
    )
    if proc.returncode != 0:
        # No wgcf-profile present - this is the architecturally-clean
        # state after ``sddc gb10 warp down``. Nothing to enforce.
        return {
            "present": False,
            "autoconnect_before": None,
            "autoconnect_after": None,
            "forced": False,
        }

    autoconnect_before: str | None = None
    for line in proc.stdout.splitlines():
        if line.startswith("connection.autoconnect:"):
            autoconnect_before = line.split(":", 1)[1].strip()
            break

    if autoconnect_before == "no":
        return {
            "present": True,
            "autoconnect_before": autoconnect_before,
            "autoconnect_after": autoconnect_before,
            "forced": False,
        }

    logger.warning(
        "wgcf-profile NM connection has autoconnect=%r - forcing off to "
        "prevent WARP auto-up over a captive uplink at boot. The fix is "
        "to always use `sddc gb10 warp up/down` for WARP lifecycle.",
        autoconnect_before,
    )
    mod = await _wan._run(
        [
            "sudo",
            "nmcli",
            "con",
            "modify",
            _WGCF_NM_CON_NAME,
            "connection.autoconnect",
            "no",
            "connection.autoconnect-retries",
            "0",
            "connection.autoconnect-priority",
            "0",
        ],
        timeout=_NMCLI_TIMEOUT_SHORT,
    )
    if mod.returncode != 0:
        logger.error(
            "wgcf-profile autoconnect-drift fix FAILED rc=%d stderr=%s - "
            "operator action required: `sudo nmcli con modify wgcf-profile "
            "connection.autoconnect no`",
            mod.returncode,
            mod.stderr.strip()[:200],
        )
        return {
            "present": True,
            "autoconnect_before": autoconnect_before,
            "autoconnect_after": autoconnect_before,
            "forced": False,
        }
    return {
        "present": True,
        "autoconnect_before": autoconnect_before,
        "autoconnect_after": "no",
        "forced": True,
    }


# The NM-created WireGuard interface shares the connection name.
_WGCF_IFACE = _WGCF_NM_CON_NAME

# Priority band of the split-tunnel exclusion rules `sddc gb10 warp up`
# installs (RFC1918 + link-local -> main table, 4 rules at 1000..1003).
# Teardown removes them so they never outlive the tunnel.
_WARP_SPLIT_RULE_PRIOS: tuple[int, ...] = (1000, 1001, 1002, 1003)


async def ensure_warp_down() -> dict:
    """Tear WARP down and flush ALL residual routing artifacts.

    Shape-agnostic teardown so the wired-LAN return path can never stay
    hijacked by a leftover tunnel route:

      1. ``nmcli con down`` + ``con delete`` the wgcf-profile (removes the
         NM-managed link, its default route, and the DNS override - the
         normal, clean path).
      2. If a ``wgcf-profile`` WireGuard link still exists, ``ip link del``
         it - deleting the device drops every route bound to it in any
         table, so this covers both the plain main-table ``default dev
         wgcf-profile`` shape AND a policy-routed shape on other NM
         versions.
      3. Delete any ``ip rule`` that references the tunnel (rare on this
         box; defensive against a wg-quick-style fwmark/table rule).
      4. Confirm the default route is no longer the tunnel.

    Idempotent and fail-open: a no-op when WARP was never up; never
    raises (a teardown failure must not crash the boot path - the caller
    surfaces a degraded flag and retries). Returns
    ``{down, was_active, residue_cleared}``.
    """
    residue_cleared: list[str] = []
    try:
        state_proc = await _wan._run(
            ["nmcli", "-t", "-f", "GENERAL.STATE", "con", "show", _WGCF_NM_CON_NAME],
            timeout=_NMCLI_TIMEOUT_SHORT,
        )
        present = state_proc.returncode == 0
        was_active = present and "activated" in state_proc.stdout.lower()

        if present:
            await _wan._run(
                ["sudo", "nmcli", "con", "down", _WGCF_NM_CON_NAME],
                timeout=_NMCLI_TIMEOUT_UP,
            )
            await _wan._run(
                ["sudo", "nmcli", "con", "delete", _WGCF_NM_CON_NAME],
                timeout=_NMCLI_TIMEOUT_SHORT,
            )
            residue_cleared.append("nm-connection")

        # Leftover WireGuard link → delete it (drops all device-bound routes).
        link = await _wan._run(["ip", "link", "show", _WGCF_IFACE], timeout=_NMCLI_TIMEOUT_SHORT)
        if link.returncode == 0:
            d = await _wan._run(
                ["sudo", "ip", "link", "del", _WGCF_IFACE], timeout=_NMCLI_TIMEOUT_SHORT
            )
            if d.returncode == 0:
                residue_cleared.append("wg-link")

        # Defensive: any policy rule referencing the tunnel iface/table.
        rules = await _wan._run(["ip", "rule", "show"], timeout=_NMCLI_TIMEOUT_SHORT)
        if rules.returncode == 0:
            for line in rules.stdout.splitlines():
                if _WGCF_IFACE in line or "wgcf" in line.lower():
                    spec = line.split(":", 1)[1].strip() if ":" in line else line.strip()
                    if spec:
                        await _wan._run(
                            ["sudo", "ip", "rule", "del", *spec.split()],
                            timeout=_NMCLI_TIMEOUT_SHORT,
                        )
                        residue_cleared.append(f"rule:{spec[:60]}")

        # Remove the split-tunnel exclusion rules `sddc gb10 warp up`
        # installs (RFC1918 -> main, priority band 1000+). They must never
        # outlive the tunnel. Best-effort, idempotent.
        for prio in _WARP_SPLIT_RULE_PRIOS:
            d = await _wan._run(
                ["sudo", "ip", "rule", "del", "priority", str(prio)],
                timeout=_NMCLI_TIMEOUT_SHORT,
            )
            if d.returncode == 0:
                residue_cleared.append(f"split-rule:{prio}")

        down = (await _wan._default_route_iface()) != _WGCF_IFACE
    except Exception:
        logger.exception("ensure_warp_down: teardown hit an unexpected error")
        return {"down": False, "was_active": False, "residue_cleared": residue_cleared}

    if residue_cleared or was_active:
        logger.info(
            "ensure_warp_down: was_active=%s down=%s cleared=%s",
            was_active,
            down,
            residue_cleared,
        )
    return {"down": down, "was_active": was_active, "residue_cleared": residue_cleared}


# ── Wired-profile claim ────────────────────────────────────────
