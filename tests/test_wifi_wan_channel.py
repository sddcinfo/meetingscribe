"""choose_target_bss - the BSS preflight that drives the retune.

Pins:

* **Pinned BSSID wins** - if the operator pinned ``profile_bssid``,
  the chosen BSS must match exactly; no candidate → structured
  ``ssid_not_visible`` (``reason=pinned_bssid_not_visible``).
* **Band filter respected** - ``profile_band="bg"`` drops 5 GHz BSSes;
  ``profile_band="a"`` drops 2.4 GHz BSSes.
* **Non-DFS only** - DFS 5 GHz (52-144) and 6 GHz BSSes are dropped
  entirely (never selected, even a stronger one or an operator pin); a
  non-DFS 5 GHz BSS wins over 2.4 GHz.
* **Signal tie-break** - within the same band, highest signal wins.
* **Empty scan** - empty entries list → ``ssid_not_visible(scanned=0)``.
"""

from __future__ import annotations

import pytest

from meeting_scribe.wifi_sta import ScanEntry
from meeting_scribe.wifi_wan import WanUpError, choose_target_bss, drop_dfs


def _bss(*, bssid: str, channel: int, signal: float = -60.0, freq: int | None = None) -> ScanEntry:
    return ScanEntry(
        bssid=bssid,
        ssid="TestSSID",
        channel=channel,
        signal_dbm=signal,
        security="open",
        freq_mhz=freq,
    )


# ─── pinned BSSID ─────────────────────────────────────────────


def test_pinned_bssid_picks_exact_match() -> None:
    entries = [
        _bss(bssid="aa:00:00:00:00:01", channel=36, signal=-50),
        _bss(bssid="aa:00:00:00:00:02", channel=11, signal=-40),  # stronger but not pinned
    ]
    target = choose_target_bss(entries, profile_bssid="aa:00:00:00:00:01", profile_band="auto")
    assert target.bssid == "aa:00:00:00:00:01"
    assert target.channel == 36
    assert target.band == "a"


def test_pinned_bssid_case_insensitive() -> None:
    entries = [_bss(bssid="aa:bb:cc:dd:ee:ff", channel=44)]
    target = choose_target_bss(entries, profile_bssid="AA:BB:CC:DD:EE:FF", profile_band="auto")
    assert target.bssid == "aa:bb:cc:dd:ee:ff"


def test_pinned_bssid_not_visible_raises_structured() -> None:
    entries = [_bss(bssid="aa:00:00:00:00:01", channel=36)]
    with pytest.raises(WanUpError) as exc_info:
        choose_target_bss(
            entries,
            profile_bssid="ff:ff:ff:ff:ff:ff",  # not in scan
            profile_band="auto",
        )
    assert exc_info.value.code == "ssid_not_visible"
    assert exc_info.value.detail.get("reason") == "pinned_bssid_not_visible"
    assert exc_info.value.detail.get("pinned_bssid") == "ff:ff:ff:ff:ff:ff"


# ─── band filter ───────────────────────────────────────────────


def test_band_bg_drops_5ghz() -> None:
    """Marriott-style: BSSes on both bands; profile_band='bg' MUST pick 2.4 GHz."""
    entries = [
        _bss(bssid="aa:00:00:00:00:01", channel=44, signal=-40),  # strong 5 GHz
        _bss(bssid="aa:00:00:00:00:02", channel=6, signal=-70),  # weaker 2.4 GHz
    ]
    target = choose_target_bss(entries, profile_bssid=None, profile_band="bg")
    assert target.channel == 6
    assert target.band == "bg"


def test_band_a_drops_2_4ghz() -> None:
    entries = [
        _bss(bssid="aa:00:00:00:00:01", channel=11, signal=-40),  # strong 2.4 GHz
        _bss(bssid="aa:00:00:00:00:02", channel=44, signal=-70),  # weaker 5 GHz
    ]
    target = choose_target_bss(entries, profile_bssid=None, profile_band="a")
    assert target.channel == 44
    assert target.band == "a"


def test_band_filter_no_match_raises() -> None:
    entries = [_bss(bssid="aa:00:00:00:00:01", channel=6)]  # only 2.4 GHz
    with pytest.raises(WanUpError) as exc_info:
        choose_target_bss(entries, profile_bssid=None, profile_band="a")
    assert exc_info.value.code == "ssid_not_visible"
    assert exc_info.value.detail.get("reason") == "no_bss_for_band"
    assert exc_info.value.detail.get("requested_band") == "a"


# ─── non-DFS preference ────────────────────────────────────────


def test_non_dfs_5ghz_beats_dfs_5ghz_at_same_signal() -> None:
    entries = [
        _bss(bssid="aa:00:00:00:00:01", channel=100, signal=-50),  # DFS
        _bss(bssid="aa:00:00:00:00:02", channel=44, signal=-50),  # non-DFS
    ]
    target = choose_target_bss(entries, profile_bssid=None, profile_band="auto")
    assert target.channel == 44


def test_non_dfs_5ghz_beats_2_4ghz_at_same_signal() -> None:
    entries = [
        _bss(bssid="aa:00:00:00:00:01", channel=6, signal=-50),
        _bss(bssid="aa:00:00:00:00:02", channel=44, signal=-50),
    ]
    target = choose_target_bss(entries, profile_bssid=None, profile_band="auto")
    assert target.channel == 44
    assert target.band == "a"


def test_marriott_shape_picks_non_dfs_5ghz() -> None:
    """The actual live scan shape from MarriottBonvoy this conversation
    triggered: BSSIDs on 1/6/11 (2.4 GHz) and 44/52/56/60/64 (5 GHz mix).
    The strongest BSS happens to be on ch 1 (-42 dBm), but the non-DFS
    preference picks ch 44 (-47 dBm) so the AP doesn't have to drop to
    2.4 GHz or sit on a DFS channel."""
    entries = [
        _bss(bssid="e8:1d:a8:d0:ad:a8", channel=1, signal=-42),  # strongest, 2.4 GHz
        _bss(bssid="e8:1d:a8:d0:ad:ac", channel=56, signal=-42),  # 5 GHz DFS
        _bss(bssid="e8:1d:a8:d0:67:6c", channel=44, signal=-47),  # 5 GHz non-DFS
        _bss(bssid="e8:1d:a8:d0:a4:2c", channel=52, signal=-50),  # 5 GHz DFS
    ]
    target = choose_target_bss(entries, profile_bssid=None, profile_band="auto")
    assert target.channel == 44  # non-DFS 5 GHz wins
    assert target.band == "a"


# ─── signal tie-break ──────────────────────────────────────────


def test_signal_tiebreak_within_non_dfs_5ghz() -> None:
    entries = [
        _bss(bssid="aa:00:00:00:00:01", channel=36, signal=-55),
        _bss(bssid="aa:00:00:00:00:02", channel=44, signal=-50),  # stronger
        _bss(bssid="aa:00:00:00:00:03", channel=48, signal=-60),
    ]
    target = choose_target_bss(entries, profile_bssid=None, profile_band="auto")
    assert target.channel == 44


# ─── empty scan ────────────────────────────────────────────────


def test_empty_scan_raises_structured() -> None:
    with pytest.raises(WanUpError) as exc_info:
        choose_target_bss([], profile_bssid=None, profile_band="auto")
    assert exc_info.value.code == "ssid_not_visible"
    assert exc_info.value.detail.get("scanned") == 0


# ─── signal floor (allow_weak_signal) + channel_to_freq ───────


def test_signal_floor_rejects_weak_upstream() -> None:
    """A too-weak upstream is refused at target selection (uplink_too_weak)."""
    entries = [_bss(bssid="aa:00:00:00:00:01", channel=36, signal=-90)]
    with pytest.raises(WanUpError) as ei:
        choose_target_bss(entries, profile_bssid=None, profile_band="auto")
    assert ei.value.code == "uplink_too_weak"
    assert ei.value.detail["best_dbm"] == -90.0
    assert ei.value.detail["floor_dbm"] == -75.0


def test_signal_floor_bypassed_with_allow_weak_signal() -> None:
    entries = [_bss(bssid="aa:00:00:00:00:01", channel=36, signal=-90)]
    target = choose_target_bss(
        entries, profile_bssid=None, profile_band="auto", allow_weak_signal=True
    )
    assert target.channel == 36


def test_signal_floor_keeps_strong_drops_weak() -> None:
    entries = [
        _bss(bssid="aa:00:00:00:00:01", channel=36, signal=-90),  # weak, dropped
        _bss(bssid="aa:00:00:00:00:02", channel=44, signal=-60),  # strong, kept
    ]
    target = choose_target_bss(entries, profile_bssid=None, profile_band="auto")
    assert target.channel == 44


def test_pinned_bssid_bypasses_signal_floor() -> None:
    # An operator-pinned BSS is chosen even below the floor (explicit intent).
    entries = [_bss(bssid="aa:00:00:00:00:01", channel=36, signal=-90)]
    target = choose_target_bss(entries, profile_bssid="aa:00:00:00:00:01", profile_band="auto")
    assert target.channel == 36


def test_channel_to_freq() -> None:
    from meeting_scribe.wan_scan import channel_to_freq

    assert channel_to_freq(36) == 5180
    assert channel_to_freq(48) == 5240
    assert channel_to_freq(1) == 2412
    assert channel_to_freq(14) == 2484
    assert channel_to_freq(0) is None
    assert channel_to_freq(999) is None


# ─── DFS / 6 GHz are dropped entirely ─────────────────────────


def test_drop_dfs_truth_table() -> None:
    """Frequency is authoritative: a 6 GHz BSS reports as 'channel 1' but MUST
    be excluded, while a real 2.4 GHz channel-1 BSS is kept."""
    entries = [
        _bss(bssid="aa:00:00:00:00:01", channel=36, freq=5180),  # non-DFS 5 GHz - keep
        _bss(bssid="aa:00:00:00:00:02", channel=1, freq=2412),  # 2.4 GHz - keep
        _bss(bssid="aa:00:00:00:00:03", channel=52, freq=5260),  # DFS 5 GHz - drop
        _bss(bssid="aa:00:00:00:00:04", channel=1, freq=5955),  # 6 GHz (collides) - drop
    ]
    kept = {e.bssid for e in drop_dfs(entries)}
    assert kept == {"aa:00:00:00:00:01", "aa:00:00:00:00:02"}


def test_dfs_dropped_even_when_stronger_than_non_dfs() -> None:
    """A stronger DFS BSS never wins: DFS is removed before ranking."""
    entries = [
        _bss(bssid="aa:00:00:00:00:01", channel=100, signal=-40, freq=5500),  # strong DFS
        _bss(bssid="aa:00:00:00:00:02", channel=44, signal=-70, freq=5220),  # weak non-DFS
    ]
    target = choose_target_bss(entries, profile_bssid=None, profile_band="auto")
    assert target.channel == 44


def test_dfs_only_ssid_raises_uplink_dfs_only() -> None:
    """A network reachable only on DFS channels is a clean terminal error,
    not a silently-chosen blackout."""
    entries = [
        _bss(bssid="aa:00:00:00:00:01", channel=52, freq=5260),
        _bss(bssid="aa:00:00:00:00:02", channel=100, freq=5500),
    ]
    with pytest.raises(WanUpError) as ei:
        choose_target_bss(entries, profile_bssid=None, profile_band="auto")
    assert ei.value.code == "uplink_dfs_only"
    assert set(ei.value.detail["dfs_channels"]) == {52, 100}


def test_pinned_dfs_bssid_roams_to_non_dfs_bss() -> None:
    """The :4443 join fix: a profile pinned to a DFS BSS roams to the same
    SSID's non-DFS BSS instead of failing with a DFS error."""
    entries = [
        _bss(bssid="aa:00:00:00:00:0d", channel=56, signal=-45, freq=5280),  # pinned, DFS
        _bss(bssid="aa:00:00:00:00:0e", channel=36, signal=-60, freq=5180),  # non-DFS, same SSID
    ]
    target = choose_target_bss(entries, profile_bssid="aa:00:00:00:00:0d", profile_band="auto")
    assert target.channel == 36
    assert target.bssid == "aa:00:00:00:00:0e"


def test_pinned_bssid_absent_entirely_still_raises_not_visible() -> None:
    """A pin that is nowhere in the scan (not even DFS) keeps the old
    ssid_not_visible behavior - it does not silently roam."""
    entries = [_bss(bssid="aa:00:00:00:00:01", channel=36, freq=5180)]
    with pytest.raises(WanUpError) as ei:
        choose_target_bss(entries, profile_bssid="ff:ff:ff:ff:ff:ff", profile_band="auto")
    assert ei.value.code == "ssid_not_visible"
    assert ei.value.detail.get("reason") == "pinned_bssid_not_visible"
