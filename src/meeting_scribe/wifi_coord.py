"""Coordinator: AP retune for STA channel-coexistence.

The MT7925 in the GB10 is a single radio - AP (``wlP9s9``) and STA
(``wlan_sta`` virtual iface) must share a channel. When the operator
brings up an upstream STA whose best BSS is on a different channel
than the AP, this module re-tunes the AP into lockstep before
:func:`meeting_scribe.wifi_wan.wan_up` activates the STA.

Single public entry-point:

* :func:`retune_ap_to` - given a :class:`wifi_wan.TargetBss`, tear
  down + re-add the AP at the target's channel/band. Refuses with
  ``reason="guests_connected"`` when the AP has associated stations
  unless ``force=True`` - the bounce drops every client during the
  re-add, which is destructive to an in-progress meeting.

The actual atomic delete+re-add of the AP profile is handled by
:func:`wifi.wifi_up` (specifically the ``wifi.py:1816-1840`` branch),
which already does the right thing when the live profile carries
different ``wifi-sec.*`` shape - we just hand it a fresh ``WifiConfig``
with the target's channel + band, and the existing path absorbs the
rest.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from meeting_scribe.wifi_channels import DFS_5GHZ_CHANNELS

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RetuneResult:
    """Outcome of an :func:`retune_ap_to` call.

    ``applied=True`` means the AP was re-tuned to ``target_channel``.
    ``skipped=True`` carries a ``reason``: ``guests_connected`` /
    ``client_count_unknown`` (AP has, or may have, associated stations
    and ``force`` was not set - REST/CLI surface a 409 confirm),
    ``dfs_refused`` (target is on a DFS channel - see below), or
    ``already_on_target``.

    ``target_channel`` and ``current_channel`` are present on every
    result so the UI can render the "would retune from X to Y" hint
    without a second round-trip.

    ``is_dfs`` is true when ``target_channel`` is one of the 5 GHz
    radar-protected channels (52-144). The single-radio MT7925 forces
    AP+STA to share a channel, so a DFS STA target would drag the AP
    onto DFS too, where it must do a 60+ second Channel Availability
    Check (CAC) silent-listen before it can beacon again - a multi-
    minute blackout of the serving AP. DFS is never a valid target:
    selection drops it upstream, and this coordinator refuses the move
    unconditionally (``reason="dfs_refused"``, AP left on its current
    channel) as a defensive backstop.
    """

    applied: bool
    skipped: bool
    reason: str | None
    clients: int
    target_channel: int
    target_band: str
    current_channel: int | None
    is_dfs: bool = False


def _channel_is_dfs(channel: int, band: str) -> bool:
    """Return True when ``channel`` is in the 5 GHz radar-protected slice."""
    return band == "a" and channel in DFS_5GHZ_CHANNELS


async def retune_ap_to(target, *, force: bool = False) -> RetuneResult:
    """Re-tune the AP to ``target.channel`` (and ``target.band``).

    ``target`` is a :class:`meeting_scribe.wifi_wan.TargetBss`. The
    coordinator:

    1. Reads :func:`wifi.runtime_ap_channel` and
       :func:`wifi.runtime_ap_station_count` from the kernel - not the
       NM stored config - so a freshly-bounced AP doesn't fool us.
    2. If `clients > 0` and not `force`, returns
       ``RetuneResult(skipped=True, reason="guests_connected", ...)``
       without touching the radio. Caller decides whether to prompt.
    3. Otherwise calls :func:`wifi.wifi_up` with a fresh ``WifiConfig``
       that pins ``band`` AND ``channel`` from the target - bypassing
       the silent ``build_config`` ``band="a"`` default that would
       otherwise produce an invalid 5 GHz config for a 2.4 GHz target.

    Returns the result. Raises on actual AP-bringup failure (NM error
    paths) - `wifi.wifi_up` already classifies those.
    """
    # Lazy imports: `wifi_coord` is consumed by `wifi_wan.wan_up` and
    # we don't want a top-level import cycle through `wifi.py`'s heavy
    # firewall machinery.
    from meeting_scribe import wifi

    current = await wifi.runtime_ap_channel()
    # Fail-SAFE client probe: None (unknown) when the dump fails. A non-forced
    # retune must NOT bounce the AP when clients may be present, including when
    # the count is simply unknown.
    clients_known = await wifi.runtime_ap_station_count_or_unknown()
    clients = clients_known if clients_known is not None else 0
    is_dfs = _channel_is_dfs(target.channel, target.band)

    if current == target.channel:
        # Sanity: shouldn't reach the coordinator at all if the caller
        # checked first, but guard anyway. No retune needed.
        return RetuneResult(
            applied=False,
            skipped=True,
            reason="already_on_target",
            clients=clients,
            target_channel=target.channel,
            target_band=target.band,
            current_channel=current,
            is_dfs=is_dfs,
        )

    # DFS guard: refuse to MOVE the serving AP onto a radar-protected channel
    # (52-144) before any teardown. Moving there forces a 60 s+ CAC silent
    # listen during which the AP cannot beacon, blacking out the appliance's
    # primary function for minutes (and the move can time out entirely). DFS is
    # never a valid target - selection drops it upstream, and ``build_config``
    # rejects DFS AP channels outright - so this is an unconditional defensive
    # backstop: keep the AP on its current channel and surface a structured
    # refusal. Fires only when a move is actually needed (the
    # already_on_target case returned above).
    if is_dfs:
        logger.warning(
            "retune_ap_to: refusing to move AP onto DFS channel %d (band %s) - "
            "CAC would black out the AP. AP left on ch %s.",
            target.channel,
            target.band,
            current,
        )
        return RetuneResult(
            applied=False,
            skipped=True,
            reason="dfs_refused",
            clients=clients,
            target_channel=target.channel,
            target_band=target.band,
            current_channel=current,
            is_dfs=True,
        )

    # This guard protects a retune when clients are attached, but note that an
    # IDLE AP (0 clients) is exactly when a client is about to try to join, so the
    # periodic reconciler must never ask for a retune at all: it calls with
    # ``retune_ap=False`` (co-channel-only), so this coordinator only ever runs for
    # an explicit operator retune. See ``wifi_wan._wan_up_locked`` co-channel gate.
    if not force and (clients_known is None or clients_known > 0):
        reason = "guests_connected" if clients_known else "client_count_unknown"
        logger.info(
            "retune_ap_to: refusing to bounce AP (clients=%s, target_ch=%d, reason=%s)",
            "unknown" if clients_known is None else clients_known,
            target.channel,
            reason,
        )
        return RetuneResult(
            applied=False,
            skipped=True,
            reason=reason,
            clients=clients,
            target_channel=target.channel,
            target_band=target.band,
            current_channel=current,
            is_dfs=is_dfs,
        )

    # Build a config with BOTH band and channel from the target. The
    # default ``build_config(band="a")`` would produce an invalid 5 GHz
    # config for a 2.4 GHz target - we pass band explicitly to avoid it.
    # A DFS target can't reach here (the guard above returned), so
    # build_config's non-DFS channel validation always passes.
    cfg = wifi.build_config(
        mode="admin",
        band=target.band,
        channel=target.channel,
    )
    logger.info(
        "retune_ap_to: applying ch=%d band=%s (was ch=%s) force=%s",
        target.channel,
        target.band,
        current,
        force,
    )
    # ARCHITECTURAL: use ``wifi_switch`` (NOT ``wifi_up``) so a failed
    # bring-up rolls the AP back to its prior config rather than
    # leaving it down. ``wifi_up`` has no rollback path - a partial
    # failure (NM polkit hiccup, regdomain rejects the channel, kernel
    # cfg80211 refuses the band) would strand the AP and the operator
    # would lose admin access. ``wifi_switch`` captures a
    # RollbackSnapshot, tears the old AP down, attempts the new
    # config, and on failure restores the snapshot + retries
    # bring-up (``wifi.py::wifi_switch``). The contract: the AP MUST
    # stay up across an STA retune attempt, even if the STA never
    # comes online.
    await wifi.wifi_switch(cfg)
    return RetuneResult(
        applied=True,
        skipped=False,
        reason=None,
        clients=clients,
        target_channel=target.channel,
        target_band=target.band,
        current_channel=current,
        is_dfs=is_dfs,
    )
