"""Post-association BSSID/channel verification.

After ``nmcli con up``, ``wan_up`` reads ``iw dev wlan_sta link`` and
confirms the supplicant landed on the BSSID + channel chosen by the
preflight. If NM/wpa_supplicant picked a DIFFERENT BSS of the same
ESSID (rare but possible - BSSID pins aren't always honored), we
raise :class:`WanUpError` (``bss_drift``) so the operator knows the
AP and STA are NOT in lockstep.

The plumbing of ``wan_up`` is heavyweight (settings, secrets, runtime
helpers, full nmcli orchestration). Rather than monkey-patching every
moving part, this suite drives the post-association parser directly
via :func:`wifi_wan._read_sta_link_info` against a `FakeRunner` that
returns synthetic ``iw dev wlan_sta link`` output.
"""

from __future__ import annotations

import asyncio
import subprocess

import pytest

import meeting_scribe.wifi_wan as wifi_wan


class _FakeRunner:
    def __init__(self, stdout: str, rc: int = 0) -> None:
        self.stdout = stdout
        self.rc = rc
        self.calls: list[list[str]] = []

    async def __call__(self, argv, timeout):
        self.calls.append(list(argv))
        return subprocess.CompletedProcess(
            args=argv, returncode=self.rc, stdout=self.stdout, stderr=""
        )


def _run(coro):
    return asyncio.run(coro)


# ─── _read_sta_link_info parser ───────────────────────────────


def test_read_sta_link_returns_bssid_and_channel_5ghz(monkeypatch) -> None:
    fake = _FakeRunner(
        "Connected to e8:1d:a8:d0:67:6c (on wlan_sta)\n"
        "\tSSID: MarriottBonvoy\n"
        "\tfreq: 5220\n"
        "\tRX: 1234567 bytes (5432 packets)\n"
        "\tsignal: -47 dBm\n"
    )
    monkeypatch.setattr(wifi_wan, "NMCLI_RUNNER", fake)
    info = _run(wifi_wan._read_sta_link_info())
    assert info is not None
    assert info["bssid"] == "e8:1d:a8:d0:67:6c"
    assert info["channel"] == 44  # 5220 MHz → ch 44


def test_read_sta_link_returns_bssid_and_channel_2_4ghz(monkeypatch) -> None:
    fake = _FakeRunner(
        "Connected to aa:bb:cc:11:22:33 (on wlan_sta)\n\tSSID: HomeNet\n\tfreq: 2437\n"
    )
    monkeypatch.setattr(wifi_wan, "NMCLI_RUNNER", fake)
    info = _run(wifi_wan._read_sta_link_info())
    assert info is not None
    assert info["bssid"] == "aa:bb:cc:11:22:33"
    assert info["channel"] == 6  # 2437 MHz → ch 6


def test_read_sta_link_returns_none_when_not_associated(monkeypatch) -> None:
    """``Not connected.`` output → no BSSID/freq match → None."""
    fake = _FakeRunner("Not connected.\n")
    monkeypatch.setattr(wifi_wan, "NMCLI_RUNNER", fake)
    assert _run(wifi_wan._read_sta_link_info()) is None


def test_read_sta_link_returns_none_on_iw_failure(monkeypatch) -> None:
    fake = _FakeRunner("", rc=237)  # ENODEV-ish
    monkeypatch.setattr(wifi_wan, "NMCLI_RUNNER", fake)
    assert _run(wifi_wan._read_sta_link_info()) is None


def test_read_sta_link_handles_uppercase_bssid(monkeypatch) -> None:
    """``iw`` typically lowercases but some kernels emit uppercase.
    Parser normalises to lowercase so equality against ``target.bssid``
    (always lowercased) works."""
    fake = _FakeRunner("Connected to AA:BB:CC:DD:EE:FF (on wlan_sta)\n\tfreq: 5180\n")
    monkeypatch.setattr(wifi_wan, "NMCLI_RUNNER", fake)
    info = _run(wifi_wan._read_sta_link_info())
    assert info is not None
    assert info["bssid"] == "aa:bb:cc:dd:ee:ff"


# ─── _freq_to_channel ─────────────────────────────────────────


@pytest.mark.parametrize(
    "freq, channel",
    [
        (2412, 1),
        (2437, 6),
        (2462, 11),
        (2484, 14),  # Japan-only ch 14
        (5180, 36),
        (5220, 44),
        (5500, 100),  # DFS range
        (5825, 165),
    ],
)
def test_freq_to_channel_table(freq: int, channel: int) -> None:
    assert wifi_wan._freq_to_channel(freq) == channel


def test_freq_to_channel_out_of_range() -> None:
    assert wifi_wan._freq_to_channel(999) is None
    assert wifi_wan._freq_to_channel(4000) is None  # between the bands
    # 6 GHz maps to its true channel number now that the table is the
    # shared wifi_channels leaf (the scan classifier needs it). The STA
    # can never associate there, so a 6 GHz reading in the
    # post-association verify still mismatches the (5/2.4 GHz) target
    # and raises bss_drift - fail-loud either way.
    assert wifi_wan._freq_to_channel(6500) == 110


# ─── WanUpError shape ─────────────────────────────────────────


def test_wan_up_error_carries_structured_detail() -> None:
    """Sanity that the exception carries `code` + `detail` per the
    REST/CLI contract."""
    err = wifi_wan.WanUpError(
        "bss_drift",
        expected_bssid="aa:bb:cc:00:00:01",
        expected_channel=44,
        actual_bssid="aa:bb:cc:00:00:02",
        actual_channel=6,
    )
    assert err.code == "bss_drift"
    assert err.detail["expected_bssid"] == "aa:bb:cc:00:00:01"
    assert err.detail["expected_channel"] == 44
    assert err.detail["actual_bssid"] == "aa:bb:cc:00:00:02"
    assert err.detail["actual_channel"] == 6
