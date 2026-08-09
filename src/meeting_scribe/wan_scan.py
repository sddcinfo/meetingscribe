"""Upstream Wi-Fi scan + consolidation + BSS target selection + wired-link
claim/metric, extracted from wifi_wan.py.

The ``_run`` seam and the patched ``scan_upstream`` / ``choose_target_bss`` /
``wan_status`` / ``wan_up`` are reached through ``_wan`` so test patches on
``meeting_scribe.wifi_wan.<name>`` still intercept. wifi_wan.py re-exports
these (incl. ``WanUpError`` / ``TargetBss`` / ``SsidGroup`` / ``WiredClaim``)
at its bottom.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

import meeting_scribe.wifi_wan as _wan
from meeting_scribe.wifi import WIFI_IFACE
from meeting_scribe.wifi_channels import (
    NON_DFS_5GHZ_CHANNELS as _NON_DFS_5GHZ_CHANNELS,
)
from meeting_scribe.wifi_channels import (
    NON_DFS_5GHZ_FREQS as _NON_DFS_5GHZ_FREQS,
)
from meeting_scribe.wifi_channels import (
    channel_to_band,
    channel_to_freq,
)
from meeting_scribe.wifi_sta import STA_IFACE, ScanEntry, Security, parse_security_from_nmcli
from meeting_scribe.wifi_wan import (
    _NMCLI_TIMEOUT_SHORT,
    _NMCLI_TIMEOUT_UP,
    WIRED_IFACE_DEFAULT,
    WIRED_TARGET_METRIC,
)

logger = logging.getLogger("meeting_scribe.wifi_wan")


@dataclass(frozen=True)
class WiredClaim:
    """Result of :func:`claim_wired_profile` for the wired ``enP7s7`` iface.

    ``name`` is the NM connection currently active on ``enP7s7`` (e.g.
    ``"Wired connection 3"``). ``prior_metric`` is ``-1`` when NM had
    the route-metric set to its default (auto); we represent that as
    ``None`` in the returned dataclass for clarity.
    """

    name: str
    prior_metric: int | None


async def claim_wired_profile(iface: str = WIRED_IFACE_DEFAULT) -> WiredClaim | None:
    """Locate the NM connection active on ``iface`` and return its name + metric.

    Returns ``None`` if no NM connection is currently active on
    ``iface`` (the wired port may be down - caller decides whether
    that is an error).

    Pure inspection - no mutations to NM. ``enforce_wired_metric`` is
    a separate idempotent step that actually adjusts the metric.
    """
    proc = await _wan._run(["nmcli", "-t", "-f", "NAME,DEVICE", "con", "show", "--active"])
    if proc.returncode != 0:
        return None
    name: str | None = None
    for line in proc.stdout.splitlines():
        # nmcli -t terse format: NAME:DEVICE with colon separator and
        # backslash-escaped embedded colons in NAME. We split from the
        # right since DEVICE is a fixed-form interface name.
        if not line:
            continue
        if ":" not in line:
            continue
        cand_name, _, cand_dev = line.rpartition(":")
        if cand_dev == iface and cand_name:
            name = cand_name.replace("\\:", ":")
            break
    if name is None:
        return None
    metric = await _read_route_metric(name)
    return WiredClaim(name=name, prior_metric=metric)


async def _read_route_metric(connection_name: str) -> int | None:
    proc = await _wan._run(
        ["nmcli", "-t", "-f", "ipv4.route-metric", "con", "show", connection_name]
    )
    if proc.returncode != 0:
        return None
    # Output form: ``ipv4.route-metric:600`` or ``ipv4.route-metric:-1``
    for line in proc.stdout.splitlines():
        if line.startswith("ipv4.route-metric:"):
            raw = line.split(":", 1)[1].strip()
            try:
                value = int(raw)
            except ValueError:
                return None
            return None if value < 0 else value
    return None


async def enforce_wired_metric(name: str, target: int = WIRED_TARGET_METRIC) -> bool:
    """Set ``ipv4.route-metric`` on ``name`` to ``target`` if not already set.

    Returns True if a change was applied; False if the connection was
    already at the target metric (idempotent no-op).
    """
    current = await _read_route_metric(name)
    if current == target:
        return False
    proc = await _wan._run(
        ["nmcli", "con", "modify", name, "ipv4.route-metric", str(target)],
        timeout=_NMCLI_TIMEOUT_SHORT,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"nmcli con modify {name} ipv4.route-metric {target} failed "
            f"rc={proc.returncode}: {proc.stderr.strip()[:200]}"
        )
    # Re-up to apply the new metric to the active default route.
    await _wan._run(["nmcli", "con", "up", name], timeout=_NMCLI_TIMEOUT_UP)
    return True


async def enforce_wired_preferred() -> bool:
    """Best-effort: pin the active wired LAN to ``WIRED_TARGET_METRIC`` (100).

    Idempotent + safe to call every reconcile tick. This is what keeps the wired
    LAN ALWAYS outranking the WiFi STA uplink (``STA_TARGET_METRIC``=600) so a WiFi
    uplink can never steal the default route from a live LAN (the design invariant
    ``WIRED(100) < STA(600)``). No-op when the wired port is down or already at the
    target metric. Never raises - a wired-metric hiccup must not break the tick.
    """
    try:
        claim = await claim_wired_profile()
        if claim is None:
            return False
        return await enforce_wired_metric(claim.name)
    except Exception:
        logger.debug("enforce_wired_preferred: best-effort failed", exc_info=True)
        return False


# ── wan_status ─────────────────────────────────────────────────


def _parse_iface_state(stdout: str) -> str | None:
    """Return the operstate field from ``ip -br link show <iface>`` output."""
    tokens = stdout.strip().split()
    if len(tokens) < 2:
        return None
    return tokens[1]


async def scan_upstream(
    *, abort_if_clients: bool = False, channels: list[int] | None = None
) -> list[ScanEntry]:
    """Return upstream WiFi APs visible to the radio (one entry per BSS).

    ``abort_if_clients`` (the periodic reconcile passes this; operator-initiated
    scans do not): re-check AP clients immediately before the disruptive rescan
    and raise ``WanUpError("clients_connected")`` if any are present OR the count
    is unknown. On the single-radio MT7925 the rescan sweeps the AP off-channel,
    so chasing an absent uplink must never run while clients are connected.

    ``channels`` (the periodic reconcile passes ``[ap_channel]``): scan ONLY those
    channels via a single-frequency ``iw scan freq`` instead of the full
    ``nmcli dev wifi rescan`` off-channel sweep. The radio dwells on the AP's own
    channel, so the serving AP is never swept off-channel - this is what lets the
    reconciler discover a co-channel uplink without ever bouncing the AP (the
    co-channel-only auto-uplink contract). Returns only BSS on those channels.

    Critical: when the AP is broadcasting on ``wlP9s9``, that
    interface can't do meaningful off-channel scans because the radio
    is busy beaconing. The single-radio dual-mode design routes
    scanning to a separate virtual interface ``wlan_sta`` (created via
    ``iw phy ... interface add``) so the supplicant can timeshare for
    a proper scan without interrupting the AP. We provision the vif
    first, then use NM to rescan + read the cache.

    If ``wlan_sta`` cannot be created (no root, no MT7925 multi-vif
    support), we fall back to ``wlP9s9`` - which still works when the
    AP isn't broadcasting, and degrades gracefully (returns just the
    AP self-beacon) when it is.
    """
    from meeting_scribe.wifi_sta import sta_iface_ensure

    # Best-effort vif provision. If this fails, fall back to scanning
    # on the AP iface - at worst the scan is degraded; we never block.
    sta_ok = await sta_iface_ensure()
    # ``_wan.Path`` (not the local import) so the test seam that patches
    # ``meeting_scribe.wifi_wan.Path`` to simulate a missing wlan_sta vif works.
    iface = (
        STA_IFACE if sta_ok and _wan.Path(f"/sys/class/net/{STA_IFACE}").exists() else WIFI_IFACE
    )
    # Final client re-check immediately before the disruptive rescan: closes the
    # window between the reconcile's pre-check and here where a client could have
    # associated. Fail-SAFE (unknown -> abort).
    if abort_if_clients:
        from meeting_scribe import wifi as _wifi

        stations = await _wifi.runtime_ap_station_count_or_unknown()
        if stations is None or stations > 0:
            raise WanUpError("clients_connected", clients=stations or 0)
    if channels is not None:
        # On-channel single-frequency scan: the radio stays on the AP's channel(s)
        # so the serving AP is never swept off-channel. NO full ``nmcli dev wifi
        # rescan``. iw needs CAP_NET_ADMIN, so sudo (same as the iw vif provision).
        from meeting_scribe.wifi_sta import parse_iw_scan

        freqs = [str(f) for c in channels if (f := channel_to_freq(c)) is not None]
        if not freqs:
            return []
        proc = await _wan._run(["sudo", "iw", "dev", iface, "scan", "freq", *freqs], timeout=10.0)
        if proc.returncode != 0:
            return []
        wanted = set(channels)
        return [e for e in parse_iw_scan(proc.stdout) if e.channel in wanted]
    # Force a fresh rescan. ``--rescan yes`` ensures nmcli kicks the
    # supplicant; we ignore rc because polkit may deny it on a user
    # shell (server context runs as root and succeeds).
    await _wan._run(["nmcli", "dev", "wifi", "rescan", "ifname", iface], timeout=8.0)
    # Wait for the scan to actually complete. NM's rescan is async -
    # the kernel takes ~3-5s to sweep the regdomain's channels. The
    # earlier 0.2s settle returned the stale cache and surfaced as
    # "scan finds only my own SSID".
    await asyncio.sleep(3.5)
    proc = await _wan._run(
        [
            "nmcli",
            "-t",
            "-f",
            "SSID,BSSID,SIGNAL,FREQ,CHAN,SECURITY",
            "dev",
            "wifi",
            "list",
            "ifname",
            iface,
            "--rescan",
            "no",
        ],
        timeout=10.0,
    )
    if proc.returncode != 0:
        return []
    return _parse_nmcli_wifi_list(proc.stdout)


def _parse_nmcli_wifi_list(text: str) -> list[ScanEntry]:
    """Parse the terse ``nmcli -t dev wifi list`` output.

    The terse format uses ``:`` as a separator with ``\\:`` escaping any
    colons inside fields (notably BSSIDs). Lines look like:

        DellEfficiency_Guest:CC\\:DB\\:93\\:C0\\:4F\\:A1:89:5180 MHz:36:

    SSID may legitimately contain colons too, so we walk the string
    splitting on un-escaped colons. FREQ (``5180 MHz``) carries the real
    band so the non-DFS classifier can tell a 6 GHz BSS from a 2.4 GHz
    one whose channel number collides.
    """
    out: list[ScanEntry] = []
    for raw in text.splitlines():
        fields = _split_nmcli_terse(raw)
        if len(fields) < 6:
            continue
        ssid, bssid, signal, freq, chan, security = fields[:6]
        if not ssid:
            continue  # hidden / probe-only SSID - skip per existing scan semantics
        try:
            channel = int(chan)
        except ValueError:
            continue
        try:
            signal_pct = int(signal)
        except ValueError:
            signal_pct = 0
        # FREQ is e.g. "5180 MHz"; keep the leading int, None if unparseable.
        try:
            freq_mhz: int | None = int(freq.split()[0])
        except ValueError, IndexError:
            freq_mhz = None
        # nmcli SIGNAL is NM's 0-100 quality. NM derives it from the
        # supplicant's dBm via nm_wifi_utils_level_to_quality():
        # clamp(dbm, -100, -40), then pct = (dbm + 100) * 100 / 60.
        # Invert that exactly so the WAN_MIN_SIGNAL_DBM floor compares
        # like-for-like with the iw-scan path's real dBm. (The old 0.5
        # slope under-reported by up to 10 dB, which made the -75 floor
        # behave like -70 and rejected every mid-strength BSS with
        # ``uplink_too_weak``.)
        signal_dbm = -100.0 + (signal_pct * 0.6)
        out.append(
            ScanEntry(
                bssid=bssid.lower(),
                ssid=ssid,
                channel=channel,
                signal_dbm=signal_dbm,
                security=parse_security_from_nmcli(security),
                freq_mhz=freq_mhz,
            )
        )
    return out


def _split_nmcli_terse(line: str) -> list[str]:
    """Split an ``nmcli -t`` line on un-escaped ``:`` separators."""
    fields: list[str] = []
    buf: list[str] = []
    i = 0
    while i < len(line):
        ch = line[i]
        if ch == "\\" and i + 1 < len(line) and line[i + 1] == ":":
            buf.append(":")
            i += 2
            continue
        if ch == ":":
            fields.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    fields.append("".join(buf))
    return fields


# ── Band classification + scan consolidation ──────────────────
# Channel/frequency math + the non-DFS tables live in the dependency-free
# ``wifi_channels`` leaf (imported at the top); the historical
# ``wifi_wan.channel_to_band`` / ``channel_to_freq`` names keep working
# via the re-export block at the bottom of wifi_wan.py.


def band_label(band: str) -> str:
    """Human label for a band code. Used by CLI + UI surfaces."""
    if band == "a":
        return "5 GHz"
    if band == "bg":
        return "2.4 GHz"
    return "Auto"


@dataclass(frozen=True)
class SsidGroup:
    """Consolidated scan result - one row per (SSID, security) network.

    Aggregates all BSSes of a given SSID + security so the UI can show
    a single selectable row instead of N rows for the same network.
    The roaming decision is then a NM/wpa_supplicant concern (set
    ``wifi.band`` to constrain, omit it for auto roaming across bands).

    ``security`` is the canonical type (open / owe / wpa2-psk /
    wpa3-sae / wpa-eap / unknown). The same SSID advertised as both
    OWE and WPA2-PSK (uncommon but possible during a security
    rotation) produces two groups so the UI can disambiguate.
    """

    ssid: str
    security: Security
    bands: tuple[str, ...]  # sorted subset of ("bg", "a")
    best_signal_dbm: float
    best_signal_band: str  # the band of the strongest BSS
    ap_count: int
    channels: tuple[int, ...]  # sorted unique channels


def consolidate_scan(entries: list[ScanEntry]) -> list[SsidGroup]:
    """Group raw scan entries by (ssid, security), drop the BSS-level noise.

    Order: by descending best signal so the strongest network is first.
    Hidden / empty SSIDs are already filtered upstream by the nmcli
    parser; we just need to consolidate.
    """
    buckets: dict[tuple[str, Security], list[ScanEntry]] = {}
    for e in entries:
        if not e.ssid:
            continue
        buckets.setdefault((e.ssid, e.security), []).append(e)

    groups: list[SsidGroup] = []
    for (ssid, sec), bss_list in buckets.items():
        bss_list.sort(key=lambda b: b.signal_dbm, reverse=True)
        best = bss_list[0]
        bands = sorted({channel_to_band(b.channel) for b in bss_list})
        channels = sorted({b.channel for b in bss_list})
        groups.append(
            SsidGroup(
                ssid=ssid,
                security=sec,
                bands=tuple(bands),
                best_signal_dbm=best.signal_dbm,
                best_signal_band=channel_to_band(best.channel),
                ap_count=len(bss_list),
                channels=tuple(channels),
            )
        )
    groups.sort(key=lambda g: g.best_signal_dbm, reverse=True)
    return groups


async def scan_upstream_consolidated() -> list[SsidGroup]:
    """Convenience: raw scan + consolidation in one call.

    Presentation helper: DFS / 6 GHz BSSes are dropped so no user-facing
    consolidated view can surface a network the appliance can't associate to.
    """
    return consolidate_scan(drop_dfs(await _wan.scan_upstream()))


# ── BSS preflight (Phase 3) ────────────────────────────────────


# The non-DFS association allowlists (``_NON_DFS_5GHZ_CHANNELS`` /
# ``_NON_DFS_5GHZ_FREQS``) come from the shared ``wifi_channels`` leaf,
# imported at the top of this module.


def _entry_is_non_dfs(e: ScanEntry) -> bool:
    """True when ``e`` sits on a channel the appliance may associate to.

    Non-DFS means 2.4 GHz (never radar-protected) or the explicit 5 GHz
    UNII-1/UNII-3 allowlist. DFS 5 GHz (52-144), all 6 GHz, and anything
    unrecognized are excluded - on the single-radio MT7925 the AP would have to
    follow the STA there, and a DFS channel blacks the AP out for a CAC window
    while 6 GHz STA mode isn't supported at all.
    """
    if e.freq_mhz is not None:
        if 2400 <= e.freq_mhz <= 2500:  # all of 2.4 GHz is non-DFS
            return True
        return e.freq_mhz in _NON_DFS_5GHZ_FREQS  # 5 GHz UNII-1/3 only
    # Freq-absent fallback (legacy/synthetic rows): channel heuristic. This
    # cannot see 6 GHz, but production scans always carry a frequency.
    return channel_to_band(e.channel) == "bg" or e.channel in _NON_DFS_5GHZ_CHANNELS


def drop_dfs(entries: list[ScanEntry]) -> list[ScanEntry]:
    """Filter a scan list down to the associable (non-DFS, non-6 GHz) BSSes.

    Applied at every user-facing scan surface (REST + CLI) and by
    ``choose_target_bss`` so DFS never shows up and is never selected.
    """
    return [e for e in entries if _entry_is_non_dfs(e)]


# Usable-uplink signal floor. A BSS below this is too weak to be a reliable WAN
# and, on the single-radio MT7925, chasing it destabilizes the serving AP (a
# -90 dBm upstream flaps and drags the shared radio). The floor is applied at
# target selection, not by dropping raw scan results; operators can opt into a
# weak link with ``allow_weak_signal`` (CLI ``wan up --allow-weak-signal``).
WAN_MIN_SIGNAL_DBM: float = -75.0


@dataclass(frozen=True)
class TargetBss:
    """The exact BSS chosen by ``choose_target_bss`` for an association.

    Carries the full radio-tuple end-to-end so the retune coordinator
    can configure the AP with both band AND channel together (avoiding
    the silent ``build_config`` ``band="a"`` default for a 2.4 GHz
    target), and so the STA activation can pin to ``bssid`` rather
    than letting NM/wpa_supplicant pick any BSS of the same ESSID.
    Without this guarantee, after the retune NM could re-roam to a
    different BSS at a different channel and the AP would be out of
    lockstep with the STA again.
    """

    ssid: str
    bssid: str  # lowercase MAC, the unambiguous identifier
    band: str  # "a" (5 GHz) | "bg" (2.4 GHz)
    channel: int
    signal_dbm: float


class WanUpError(Exception):
    """Structured failure from ``wan_up`` so callers can react per-code.

    The ``code`` field is a string label the REST / CLI layer maps to
    user-facing messages. Carry-along data lives in ``detail``.
    """

    def __init__(self, code: str, **detail: Any) -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


def choose_target_bss(
    entries: list[ScanEntry],
    *,
    profile_bssid: str | None,
    profile_band: str,
    allow_weak_signal: bool = False,
) -> TargetBss:
    """Pick the single BSS the AP+STA pair will lock onto.

    Filtering order (top-to-bottom, short-circuit on first match):

      0. **Non-DFS only** - drop every DFS 5 GHz / 6 GHz BSS up front. DFS
         is never a valid target on the single radio (following the STA
         there blacks the AP out for a CAC window). If nothing non-DFS
         remains, raise ``WanUpError("uplink_dfs_only")``.
      1. **Operator-pinned BSSID** - if ``profile_bssid`` matches a
         surviving (non-DFS) BSS, use it. If the pin matches only a DFS
         BSS, roam to the SSID's best non-DFS BSS instead of failing. If
         the pin is absent from the scan entirely, raise
         ``WanUpError("ssid_not_visible", ...)``.
      2. **Band filter** - if ``profile_band`` is ``"a"`` or ``"bg"``,
         drop entries on the wrong band so the AP doesn't retune to a
         channel the operator's profile forbids.
      3. **Signal floor + tie-break** - drop sub-floor BSSes (auto path),
         then prefer non-DFS 5 GHz over 2.4 GHz, highest signal wins.

    Raises ``WanUpError("ssid_not_visible", ...)`` when no candidate
    BSS remains; this is the structured error the REST layer turns
    into a 404 / 422.
    """
    if not entries:
        raise WanUpError("ssid_not_visible", scanned=0)

    # 0. Non-DFS only. DFS 5 GHz / 6 GHz is never associable here, so a DFS BSS
    # can never become the target regardless of signal or an operator pin.
    non_dfs = drop_dfs(entries)
    if not non_dfs:
        raise WanUpError(
            "uplink_dfs_only",
            scanned=len(entries),
            dfs_channels=sorted({e.channel for e in entries}),
        )

    # 1. Operator-pinned BSSID.
    if profile_bssid:
        target_mac = profile_bssid.lower()
        pinned = [e for e in non_dfs if e.bssid.lower() == target_mac]
        if pinned:
            # Pinned BSSID is non-DFS - operator's exact choice wins.
            best = pinned[0]
            return TargetBss(
                ssid=best.ssid,
                bssid=best.bssid.lower(),
                band=channel_to_band(best.channel),
                channel=best.channel,
                signal_dbm=best.signal_dbm,
            )
        if any(e.bssid.lower() == target_mac for e in entries):
            # The pin exists but only on a DFS/6 GHz channel we can't use.
            # Roam to the SSID's best non-DFS BSS rather than fail the join.
            logger.warning(
                "choose_target_bss: pinned BSSID %s is only on a DFS/unsupported "
                "channel; roaming to the best non-DFS BSS of the same SSID.",
                target_mac,
            )
        else:
            raise WanUpError(
                "ssid_not_visible",
                scanned=len(entries),
                reason="pinned_bssid_not_visible",
                pinned_bssid=target_mac,
            )

    # 2. Band filter (when set), over the non-DFS survivors.
    if profile_band in ("a", "bg"):
        candidates = [e for e in non_dfs if channel_to_band(e.channel) == profile_band]
    else:
        candidates = list(non_dfs)
    if not candidates:
        raise WanUpError(
            "ssid_not_visible",
            scanned=len(entries),
            reason="no_bss_for_band",
            requested_band=profile_band,
        )

    # 2b. Signal floor (auto path only). A too-weak upstream is not a usable WAN
    # and destabilizes the single-radio AP; refuse it unless the operator opted in.
    if not allow_weak_signal:
        strong = [e for e in candidates if e.signal_dbm >= WAN_MIN_SIGNAL_DBM]
        if not strong:
            raise WanUpError(
                "uplink_too_weak",
                scanned=len(entries),
                floor_dbm=WAN_MIN_SIGNAL_DBM,
                best_dbm=max(e.signal_dbm for e in candidates),
            )
        candidates = strong

    # 3. Rank the non-DFS candidates: prefer 5 GHz over 2.4 GHz, then signal.
    def _rank(e: ScanEntry) -> tuple[int, float]:
        band_priority = 1 if channel_to_band(e.channel) == "a" else 0
        return (band_priority, e.signal_dbm)

    best = max(candidates, key=_rank)
    return TargetBss(
        ssid=best.ssid,
        bssid=best.bssid.lower(),
        band=channel_to_band(best.channel),
        channel=best.channel,
        signal_dbm=best.signal_dbm,
    )


def filter_co_channel(candidates: list[ScanEntry], current_channel: int | None) -> list[ScanEntry]:
    """Restrict scan ``candidates`` to the AP's ``current_channel`` (co-channel-only).

    Used by the ``retune_ap=False`` auto path so a stronger off-channel BSS never
    hides a usable co-channel one and the serving AP is never moved. Raises
    ``WanUpError("uplink_not_co_channel")`` when nothing remains on the AP's channel.
    """
    co = [e for e in candidates if e.channel == current_channel]
    if not co:
        off = candidates[0].channel if candidates else None
        raise WanUpError(
            "uplink_not_co_channel", current_channel=current_channel, target_channel=off
        )
    return co
