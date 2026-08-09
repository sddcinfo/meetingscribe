"""Channel / frequency / band classification tables - dependency-free leaf.

Single source of truth for the 802.11 channel math that was previously
copied across wifi_sta.py, wifi_wan.py, wan_scan.py, wifi_coord.py and
wifi.py. Import-safe from anywhere (no project imports), same pattern
as ``radio_claim``.

The appliance's radio policy (single-radio MT7925, AP+STA share one
channel) is: **non-DFS only, everywhere**. DFS 5 GHz (52-144) forces a
60 s+ Channel Availability Check blackout on the serving AP, and 6 GHz
STA mode is unsupported - so neither is ever shown, saved, joined, or
used for the AP itself.
"""

from __future__ import annotations

# 5 GHz channels the appliance may use: UNII-1 (36-48) + UNII-3
# (149-165). Everything between (52-144) is DFS / radar-protected.
NON_DFS_5GHZ_CHANNELS: frozenset[int] = frozenset({36, 40, 44, 48, 149, 153, 157, 161, 165})

# The same allowlist as center frequencies (MHz). Frequency is the
# authoritative classifier: a channel number alone cannot separate a
# 6 GHz BSS (5955 MHz reports as "channel 1") from 2.4 GHz.
NON_DFS_5GHZ_FREQS: frozenset[int] = frozenset(
    {5180, 5200, 5220, 5240, 5745, 5765, 5785, 5805, 5825}
)

# The radar-protected 5 GHz slice (5250-5725 MHz).
DFS_5GHZ_CHANNELS: frozenset[int] = frozenset(
    {52, 56, 60, 64, 100, 104, 108, 112, 116, 120, 124, 128, 132, 136, 140, 144}
)

# Channels the AP is allowed to beacon on. 2.4 GHz 1-13 (14 is the
# JP 11b-only oddity - never used) plus the non-DFS 5 GHz allowlist.
AP_ALLOWED_2GHZ_CHANNELS: frozenset[int] = frozenset(range(1, 14))


def channel_to_band(channel: int) -> str:
    """NM band code for ``channel``: ``"bg"`` (2.4 GHz, 1-14) or ``"a"``.

    Anything ≥ 15 falls back to ``"a"`` - the MT7925 doesn't support
    6 GHz station mode in v1 and the >100 channels are 5 GHz proper.
    """
    return "bg" if 1 <= channel <= 14 else "a"


def channel_to_freq(channel: int) -> int | None:
    """Center frequency (MHz) for a 2.4 / 5 GHz ``channel``; None if out of range."""
    if 1 <= channel <= 13:
        return 2407 + channel * 5
    if channel == 14:
        return 2484
    if 32 <= channel <= 177:
        return 5000 + channel * 5
    return None


def freq_to_channel(freq_mhz: int) -> int | None:
    """802.11 channel number for a center frequency (2.4 / 5 / 6 GHz)."""
    if 2412 <= freq_mhz <= 2484:
        return 14 if freq_mhz == 2484 else 1 + (freq_mhz - 2412) // 5
    if 5160 <= freq_mhz <= 5885:
        return (freq_mhz - 5000) // 5
    if 5955 <= freq_mhz <= 7115:
        return (freq_mhz - 5955) // 5 + 1
    return None


def is_allowed_ap_channel(channel: int, band: str) -> bool:
    """True when the AP may beacon on ``channel``/``band``.

    Non-DFS only: DFS would trap the serving AP in a CAC blackout, so a
    DFS AP channel is rejected at config-build time rather than being
    given a longer activation deadline.
    """
    if band == "bg":
        return channel in AP_ALLOWED_2GHZ_CHANNELS
    return channel in NON_DFS_5GHZ_CHANNELS


def is_allowed_ap_freq(freq_mhz: int) -> bool:
    """True when the AP may beacon co-channel with a STA on ``freq_mhz``.

    Frequency, not channel, is authoritative here: a 6 GHz BSS at
    5955 MHz maps to "channel 1", which ``is_allowed_ap_channel(1, "bg")``
    would wrongly accept as 2.4 GHz. Classifying by frequency keeps 6 GHz
    (STA-only, no AP mode on the MT7925) and DFS 5 GHz out of the AP's
    co-channel allowlist. 2.4 GHz (2412-2484) and the non-DFS 5 GHz
    allowlist are the only frequencies the AP may share with the STA.
    """
    if 2412 <= freq_mhz <= 2484:
        return True
    return freq_mhz in NON_DFS_5GHZ_FREQS
