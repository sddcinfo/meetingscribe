"""Network state reconciliation - extracted from ``runtime.lifespan``.

Both the main service (via ``lifespan``) AND the network daemon (via
``net_daemon.daemon``) call ``boot_reconcile()`` at startup. The
function is idempotent - the existing fast-paths in ``wifi.py``
(``_bring_up_ap`` Step 0 idempotent check) and the foreign-profile
sweep (``_sweep_foreign_profiles_on_ap_iface``) mean the second caller
is a no-op rather than a conflict.

Architecture:

- ``boot_reconcile()`` runs ONCE at startup. It is SYNCHRONOUS for the
  daemon - the HTTP listeners (``:80`` + ``:8443``) must not bind
  before ``10.42.0.1`` exists on the AP iface.
- ``reconcile_once()`` runs every 30 s in the daemon's background
  loop. It's a defensive sweep: idempotent AP + STA state checks; any
  drift gets repaired without bouncing healthy links.
- ``wgcf_watchdog_once()`` is the fire-and-forget WARP autoconnect
  enforcement that used to live inline in lifespan. Same single-shot
  semantics; daemon owns it now.

When the daemon is NOT running (e.g. dev sidecar, fresh install
without the new unit), ``lifespan`` calls ``boot_reconcile()`` exactly
as it did before - same behaviour, no regressions.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace as _dc_replace
from time import monotonic as _monotonic

logger = logging.getLogger(__name__)

# STA-chase backoff ladder (seconds). After a wan_up failure (uplink absent,
# clients present) the reconcile must NOT retry every 30s tick, because each
# attempt sweeps the single radio off-channel for the scan and starves the AP.
# First failure -> 2 min, then 5 min, then cap at 10 min. The reconcile interval
# (30s) is the floor for the first attempt.
_STA_BACKOFF_LADDER_S = (120.0, 300.0, 600.0)


class _StaChaseBackoff:
    """Per-active-profile cooldown on the reconcile's STA re-up attempts.

    Keyed by profile id so switching the active WAN profile bypasses a prior
    profile's cooldown (a freshly-selected uplink is tried immediately, not made
    to wait out the old one's backoff). Mockable clock via ``_monotonic`` at
    module scope for tests.
    """

    def __init__(self) -> None:
        self._profile_id: str | None = None
        self._next_attempt: float = 0.0
        self._failures: int = 0

    def _rekey(self, profile_id: str) -> None:
        if profile_id != self._profile_id:
            self._profile_id = profile_id
            self._next_attempt = 0.0
            self._failures = 0

    def should_skip(self, profile_id: str) -> bool:
        self._rekey(profile_id)
        return _monotonic() < self._next_attempt

    def record_failure(self, profile_id: str) -> None:
        self._rekey(profile_id)
        idx = min(self._failures, len(_STA_BACKOFF_LADDER_S) - 1)
        self._next_attempt = _monotonic() + _STA_BACKOFF_LADDER_S[idx]
        self._failures += 1

    def record_success(self, profile_id: str | None = None) -> None:
        if profile_id is not None:
            self._rekey(profile_id)
        self._next_attempt = 0.0
        self._failures = 0


_sta_chase_backoff = _StaChaseBackoff()


# AP self-heal backoff (seconds). The FIRST detection of a down AP heals
# immediately (the common boot/repair race succeeds on the first co-channel
# retry). Only CONSECUTIVE failed recoveries escalate, so a genuinely stuck AP
# (hardware fault, a STA parked on a channel the AP can't share) does not
# hot-retry a multi-second bring-up on every 30s tick. Reset the instant the AP
# is confirmed active, or when it is intentionally off / splat-ceded.
_AP_HEAL_BACKOFF_LADDER_S = (60.0, 120.0, 300.0)


class _ApHealBackoff:
    """Cooldown on AP self-heal attempts. Single AP, so unkeyed. Mockable clock
    via module-scope ``_monotonic`` for tests, same as ``_StaChaseBackoff``."""

    def __init__(self) -> None:
        self._next_attempt: float = 0.0
        self._failures: int = 0

    def should_skip(self) -> bool:
        return _monotonic() < self._next_attempt

    def record_failure(self) -> None:
        idx = min(self._failures, len(_AP_HEAL_BACKOFF_LADDER_S) - 1)
        self._next_attempt = _monotonic() + _AP_HEAL_BACKOFF_LADDER_S[idx]
        self._failures += 1

    def record_success(self) -> None:
        self._next_attempt = 0.0
        self._failures = 0


_ap_heal_backoff = _ApHealBackoff()


async def _sta_cochannel_target() -> dict | None:
    """The channel/band the AP must adopt to stay co-channel with the STA on
    the single radio, or ``None`` when there is no STA to follow.

    Returns ``{"channel", "band", "allowed", "source"}``:
      - ``allowed`` False means the STA sits on a channel the AP legally cannot
        beacon on (DFS 5 GHz or 6 GHz). On the single radio the AP and STA then
        cannot coexist (terminal conflict), so the caller must NOT align onto it.
      - ``source`` ``"live"`` (associated STA, frequency-authoritative) or
        ``"profile"`` (the active WAN profile's stored channel, the
        pre-association best guess that wins the boot/repair race).

    Frequency, not channel, classifies the live path: a 6 GHz BSS at 5955 MHz
    reports as "channel 1", which a channel-only check would mistake for an
    allowed 2.4 GHz ch 1. ``is_allowed_ap_freq`` avoids that trap.
    """
    from meeting_scribe.wifi_channels import (
        channel_to_band,
        is_allowed_ap_channel,
        is_allowed_ap_freq,
    )

    try:
        from meeting_scribe.wifi_wan import _read_sta_link_info

        link = await _read_sta_link_info()
    except Exception:
        link = None
    if link and link.get("freq_mhz") and link.get("channel"):
        channel = int(link["channel"])
        return {
            "channel": channel,
            "band": channel_to_band(channel),
            "allowed": is_allowed_ap_freq(int(link["freq_mhz"])),
            "source": "live",
        }

    # STA not associated yet (boot/repair race). Fall back to the active WAN
    # profile's stored channel so the AP comes up on the channel the STA is
    # ABOUT to land on, not its stale stored one. The appliance never joins
    # 6 GHz, so the stored channel is unambiguous - a channel-based guard is
    # safe here.
    from meeting_scribe.server_support.settings_store import (
        _effective_wan_active_profile_id,
        _find_wan_profile_by_id,
    )

    active = _effective_wan_active_profile_id()
    prof = _find_wan_profile_by_id(active) if active else None
    if not prof or not prof.get("channel"):
        return None
    channel = int(prof["channel"])
    band = channel_to_band(channel)
    return {
        "channel": channel,
        "band": band,
        "allowed": is_allowed_ap_channel(channel, band),
        "source": "profile",
    }


async def _admin_cfg_aligned_to_sta(build_config):
    """``build_config("admin")`` but with channel/band overridden to keep the
    AP co-channel with the STA on the single-radio MT7925.

    The wiphy can be on only one channel, so bringing the AP up on a different
    channel than an active (or about-to-be-active) STA times out. Align to the
    STA's channel (live if associated, else the active WAN profile's stored
    channel). If the STA is on a channel the AP legally cannot share (DFS/6 GHz)
    the operator-stored channel stands and the coexistence conflict is
    classified + backed off in ``reconcile_once``.
    """
    cfg = build_config("admin")
    target = await _sta_cochannel_target()
    if not target or not target["allowed"]:
        return cfg
    if target["channel"] == cfg.channel:
        return cfg
    logger.info(
        "boot_reconcile: aligning AP to %s STA channel %d (%s) - was ch %d. "
        "Single-radio coexistence: AP and STA must share the channel.",
        target["source"],
        target["channel"],
        target["band"],
        cfg.channel,
    )
    return _dc_replace(cfg, channel=target["channel"], band=target["band"])


async def wgcf_watchdog_once() -> None:
    """Force wgcf-profile autoconnect=no.

    Catches the case where someone re-imported the WARP profile
    (manual nmcli, gnome-control-center, old installer path) with the
    default ``autoconnect=yes`` - which at next boot would make NM
    auto-up WARP before the STA was associated, claim the default
    route + DNS=1.1.1.1, and brick connectivity over a captive
    uplink. Single-shot, fire-and-forget so it never blocks startup.
    """
    try:
        from meeting_scribe import wifi_wan as _wan

        result = await _wan.enforce_wgcf_autoconnect_off()
        if result.get("forced"):
            logger.warning(
                "wgcf-profile autoconnect was %r at boot - forced to "
                "'no'. Use `sddc gb10 warp up/down` for WARP lifecycle.",
                result.get("autoconnect_before"),
            )
        elif result.get("present"):
            logger.debug("wgcf-profile present with autoconnect=no (already correct)")
        else:
            logger.debug("wgcf-profile not present in NM - nothing to enforce")
    except Exception:
        logger.exception("wgcf autoconnect watchdog failed")


async def boot_reconcile() -> None:
    """Run the boot-time WiFi state machine.

    Synchronous: returns only after the AP is fully up (or after a hard
    failure is logged). The network daemon depends on this contract -
    its HTTP listeners cannot bind ``10.42.0.1`` before this function
    returns.

    Steps:
      1. Sweep foreign NM profiles off the AP iface (e.g. a stray
         ``MarriottBonvoy`` that hijacked ``wlP9s9``).
      2. Read ``wifi_mode`` from settings (default ``"admin"``).
      3. Bring the AP up - for ``admin`` mode, align the channel to a
         live STA if one's associated.

    Idempotent: a second caller (e.g. lifespan after the daemon
    already ran this) hits the ``_bring_up_ap`` fast-path and no-ops.
    """
    # Lazy imports - wifi.py pulls in firewall machinery + lots of
    # state that the daemon's HTTP loop doesn't need yet. Importing
    # here defers the cost until the first reconcile actually runs.
    from meeting_scribe.wifi import (
        WIFI_IFACE,
        _sweep_foreign_profiles_on_ap_iface,
        build_config,
        wifi_up,
    )

    loop = asyncio.get_event_loop()

    # 1. Defensive sweep.
    deleted = await loop.run_in_executor(None, _sweep_foreign_profiles_on_ap_iface)
    if deleted:
        logger.warning(
            "boot_reconcile: swept %d foreign NM profile(s) from %s: %s",
            len(deleted),
            WIFI_IFACE,
            ", ".join(repr(n) for n in deleted),
        )

    # 2. Settings-driven mode.
    from meeting_scribe.server_support.settings_store import _load_settings_override

    desired_wifi_mode = _load_settings_override().get("wifi_mode", "admin")

    if desired_wifi_mode == "off":
        logger.info("boot_reconcile: skipped (wifi_mode=off persisted)")
        return

    # 3. Bring the AP up. Only "admin" and "off" are valid; anything
    # else (including the retired "setup" mode) falls back to admin.
    try:
        if desired_wifi_mode != "admin":
            logger.warning(
                "boot_reconcile: wifi_mode=%r is not a recognized value - defaulting to admin",
                desired_wifi_mode,
            )
        await wifi_up(await _admin_cfg_aligned_to_sta(build_config))
    except Exception as exc:
        logger.error("boot_reconcile: WiFi bring-up failed: %s", exc)
        raise

    # Pin the wired LAN below the WiFi STA metric so a WiFi uplink can never steal
    # the default route from a live LAN (the dead-code enforce that never ran).
    from meeting_scribe import wifi_wan as _wan

    await _wan.enforce_wired_preferred()


async def reconcile_once() -> dict:
    """Per-interval defensive reconciliation.

    Cheap probes via ``iw`` + ``nmcli``. Repairs only when something is
    actually drifted; quiet on no-op. Returns a small summary dict the
    daemon's status surface can show.

    Currently checks:
      - AP profile is active on the radio (authoritative ``_nmcli_ap_is_active``,
        not the stored-channel fallback), and is healed co-channel with the STA
        unless it is intentionally off / splat-ceded / in heal-backoff.
      - STA is associated to the active WAN profile (if one is set).

    Defensive: an active WAN profile getting dropped (radio glitch,
    upstream timeout) will get re-upped on the next tick. The AP stays
    up because ``_bring_up_ap``'s fast-path no-ops when the live state
    matches the desired one - only a genuine drift triggers a bounce.
    """
    summary: dict = {"ap": "unknown", "sta": "unknown", "actions": []}
    try:
        from meeting_scribe import wifi as _wifi
        from meeting_scribe.radio_claim import splat_owns_radio
        from meeting_scribe.server_support.settings_store import _load_settings_override

        # Authoritative liveness. ``runtime_ap_channel`` falls back to the
        # STORED NM channel when the iface is down, so a dead AP reads as "up on
        # its stored channel" and the watchdog would never repair it.
        # ``_nmcli_ap_is_active`` (bypass_cache) is the exact predicate the
        # bring-up uses for success, so "reconciler sees down" is identical to
        # "the last bring-up would have failed". Off-thread: it shells sudo nmcli.
        ap_active = await asyncio.to_thread(_wifi._nmcli_ap_is_active, bypass_cache=True)
        ap_was_up = ap_active
        wifi_mode = _load_settings_override().get("wifi_mode", "admin")

        if not ap_active and wifi_mode == "off":
            # Down ON PURPOSE (operator turned the AP off). Not a failure.
            summary["ap"] = "off"
            _ap_heal_backoff.record_success()
        elif not ap_active and splat_owns_radio():
            # splatfarm holds the shared radio for field capture; ceding is
            # correct, not an outage.
            summary["ap"] = "ceded"
            _ap_heal_backoff.record_success()
        elif not ap_active:
            target = await _sta_cochannel_target()
            if target and not target["allowed"]:
                # STA is on a channel the AP legally cannot share (DFS/6 GHz).
                # On the single radio the two cannot coexist, so a bring-up
                # would just time out - classify + back off rather than
                # hot-retrying a doomed 45s activation every tick.
                logger.warning(
                    "reconcile_once: STA on off-limits ch %d (%s) - AP cannot "
                    "coexist on the single radio; backing off",
                    target["channel"],
                    target["source"],
                )
                summary["ap"] = "sta_off_limits"
                _ap_heal_backoff.record_failure()
            elif _ap_heal_backoff.should_skip():
                # A recent recovery failed; wait out the cooldown.
                summary["ap"] = "heal_backoff"
            else:
                logger.warning(
                    "reconcile_once: AP profile not active on the radio - re-running boot_reconcile"
                )
                summary["actions"].append("ap_restart")
                try:
                    await boot_reconcile()
                except Exception:
                    # A bring-up raise (the dominant failure is _bring_up_ap's
                    # 45s activation timeout) is a failed heal attempt. Arm the
                    # backoff HERE: without this, the raise jumps to the outer
                    # handler, record_failure() below never runs, should_skip()
                    # stays False, and the 30s loop bounces the single MT7925
                    # radio every tick instead of honoring the 60/120/300s ladder.
                    logger.exception("reconcile_once: boot_reconcile raised during AP heal")
                    _ap_heal_backoff.record_failure()
                    summary["ap"] = "recovering"
                else:
                    ap_active = await asyncio.to_thread(
                        _wifi._nmcli_ap_is_active, bypass_cache=True
                    )
                    if ap_active:
                        _ap_heal_backoff.record_success()
                        ap_channel = await _wifi.runtime_ap_channel()
                        summary["ap"] = f"ch={ap_channel}" if ap_channel else "up"
                    else:
                        _ap_heal_backoff.record_failure()
                        summary["ap"] = "recovering"
        else:
            _ap_heal_backoff.record_success()
            ap_channel = await _wifi.runtime_ap_channel()
            summary["ap"] = f"ch={ap_channel}" if ap_channel else "up"

        # Firewall presence check. The captive REDIRECT + egress rules
        # are tagged ``ms-fw`` and applied only on transitions
        # (boot/wifi/wan up-down). An external actor that rebuilds
        # iptables out from under us - k3s/kube-proxy reconciling, or a
        # table flush during the k3s cutover - wipes them with no
        # transition to trigger re-apply, and ``boot_reconcile`` no-ops
        # because the AP is already up. Detect the wipe here and
        # re-apply so captive-portal + egress posture self-heal on the
        # next 30 s tick (2026-05-28: k3s cutover silently dropped the
        # captive REDIRECT; phones stopped getting the portal).
        if ap_was_up and not _wifi._ms_fw_present():
            logger.warning(
                "reconcile_once: ms-fw firewall rules missing while AP is up "
                "(likely flushed by an external iptables rebuild) - re-applying"
            )
            summary["actions"].append("firewall_reapply")
            await _wifi.reconcile_network_state()
    except Exception:
        logger.exception("reconcile_once: AP probe failed")
        summary["ap"] = "error"

    # Keep the wired LAN pinned below the WiFi STA metric every tick. Idempotent
    # no-op when already at target; covers a wired cable/profile that comes up
    # AFTER an STA is already active (else the STA at 600 keeps beating a wired 700).
    from meeting_scribe import wifi_wan as _wan_metric

    if await _wan_metric.enforce_wired_preferred():
        summary["actions"].append("wired_metric_pinned")

    try:
        from meeting_scribe.server_support.settings_store import (
            _effective_wan_active_profile_id,
        )
        from meeting_scribe.wifi_wan import _read_sta_link_info

        active = _effective_wan_active_profile_id()
        link = await _read_sta_link_info()
        if active is None:
            # AP-only posture: nothing to chase. Clear any stale cooldown so a
            # newly-selected uplink is tried immediately.
            summary["sta"] = "no_active_profile"
            _sta_chase_backoff.record_success()
        elif link is None:
            # Active profile set but STA not associated. Bringing it up runs a
            # disruptive single-radio rescan, so guard it:
            #  1. Never sweep the radio while AP clients are connected (or the
            #     count is unknown) - the serving AP always wins.
            #  2. Back off on repeated failure (uplink absent) so we don't sweep
            #     every 30s tick forever.
            #  3. Don't force-bounce the AP, and abort the scan if a client
            #     appears between the gate and the rescan.
            from meeting_scribe import wifi as _wifi
            from meeting_scribe import wifi_wan as _wan

            stations = await _wifi.runtime_ap_station_count_or_unknown()
            if stations is None or stations > 0:
                summary["sta"] = "deferred_clients" if stations else "deferred_unknown"
            elif _wan.wan_up_in_progress():
                logger.info(
                    "reconcile_once: STA not associated but a wan_up is already "
                    "in progress - skipping this tick"
                )
                summary["sta"] = "wan_up_in_progress"
            elif _sta_chase_backoff.should_skip(active):
                summary["sta"] = "backoff"
            else:
                # Co-channel-only auto-uplink: the periodic reconciler NEVER moves
                # the AP and NEVER sweeps the radio off-channel. Bring the uplink up
                # only if it is reachable on the AP's CURRENT channel (retune_ap=
                # False + an on-channel scan). A channel-moving uplink is left to an
                # explicit operator ``wan up --retune-ap``. This is what keeps the
                # serving AP joinable regardless of uplink state on the single radio.
                ap_ch = await _wifi.runtime_ap_channel()
                if ap_ch is None:
                    summary["sta"] = "no_ap_channel"
                else:
                    logger.info(
                        "reconcile_once: active profile %s not associated - co-channel "
                        "uplink probe on ch%d (AP not moved)",
                        active,
                        ap_ch,
                    )
                    summary["actions"].append("sta_up")
                    try:
                        await _wan.wan_up(
                            active,
                            retune_ap=False,
                            force_retune=False,
                            abort_if_clients=True,
                            scan_channels=[ap_ch],
                        )
                        summary["sta"] = "re-associated"
                        _sta_chase_backoff.record_success(active)
                    except _wan.WanUpError as exc:
                        if exc.code == "uplink_not_co_channel":
                            # Uplink is not on the AP's channel. Skip quietly: not a
                            # failure, and nothing was scanned off-channel or bounced.
                            summary["sta"] = "no_cochannel_uplink"
                        else:
                            logger.info(
                                "reconcile_once: wan_up failed (%s) - backing off", exc.code
                            )
                            summary["sta"] = "wan_up_failed"
                            _sta_chase_backoff.record_failure(active)
                    except Exception:
                        # Uplink absent on-channel, or a client just appeared.
                        logger.info("reconcile_once: wan_up failed - backing off")
                        summary["sta"] = "wan_up_failed"
                        _sta_chase_backoff.record_failure(active)
        else:
            summary["sta"] = f"associated:{link.get('bssid')}:ch{link.get('channel')}"
            _sta_chase_backoff.record_success(active)
    except Exception:
        logger.exception("reconcile_once: STA probe failed")
        summary["sta"] = "error"

    return summary
