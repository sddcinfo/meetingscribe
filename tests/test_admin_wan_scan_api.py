"""``GET /api/admin/wan/scan`` - the upstream scan surface.

Split out of test_admin_wan_api.py (that file sits at the size ceiling).
Covers the server-side DFS / 6 GHz filter, the consolidated ``networks`` and
raw ``entries`` views, the ``creatable`` phase policy, and the top-level
``ap_channel`` the UI colours scan rows against.

The route passes ``capability_gate`` before it reaches NetworkManager, so on a
host with no NetworkManager it answers with a 200 degraded envelope instead of
a scan. ``scan_app`` takes ``appliance_capabilities`` (tests/conftest.py) to
pin that posture, which keeps these tests about the route rather than about
the machine running them.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient


@pytest.fixture
def scan_app(monkeypatch, appliance_capabilities) -> FastAPI:
    """Admin-OK app on an appliance posture. The gate stub goes on through
    monkeypatch so it is undone at teardown instead of following the
    production module into whatever runs next in this worker."""
    from meeting_scribe.routes import admin_wan as admin_wan_mod

    monkeypatch.setattr(admin_wan_mod, "_require_admin_response", lambda req: None)
    app = FastAPI()
    app.include_router(admin_wan_mod.router)
    return app


def test_scan_passes_through_entries(scan_app) -> None:
    from meeting_scribe.wifi_sta import ScanEntry

    entries = [
        # Non-DFS 5 GHz - kept.
        ScanEntry("aa:bb:cc:dd:ee:ff", "TestSSID", 36, -55.0, "wpa2-psk", freq_mhz=5180),
        # DFS 5 GHz + 6 GHz (channel 1 collision) - both filtered out server-side.
        ScanEntry("aa:00:00:00:00:02", "DfsNet", 52, -45.0, "open", freq_mhz=5260),
        ScanEntry("aa:00:00:00:00:03", "SixGhz", 1, -40.0, "open", freq_mhz=5955),
    ]
    with (
        patch("meeting_scribe.wifi_wan.scan_upstream", new=AsyncMock(return_value=entries)),
        patch("meeting_scribe.wifi.runtime_ap_channel", new=AsyncMock(return_value=44)),
        TestClient(scan_app, base_url="http://test") as client,
    ):
        resp = client.get("/api/admin/wan/scan")
    assert resp.status_code == 200
    body = resp.json()
    # Only the non-DFS network survives, in both the raw + consolidated views.
    assert {e["ssid"] for e in body["entries"]} == {"TestSSID"}
    assert {n["ssid"] for n in body["networks"]} == {"TestSSID"}
    assert body["entries"][0]["security"] == "wpa2-psk"


def test_scan_exposes_ap_channel_top_level(scan_app) -> None:
    """Phase 4: scan JSON includes the live AP channel so the UI
    can colour scan rows green/amber against it without a second
    /wan/status round-trip.
    """
    with (
        patch("meeting_scribe.wifi_wan.scan_upstream", new=AsyncMock(return_value=[])),
        patch("meeting_scribe.wifi.runtime_ap_channel", new=AsyncMock(return_value=44)),
        TestClient(scan_app, base_url="http://test") as client,
    ):
        resp = client.get("/api/admin/wan/scan")
    assert resp.status_code == 200
    assert resp.json()["ap_channel"] == 44


def test_scan_ap_channel_is_null_when_ap_down(scan_app) -> None:
    """``runtime_ap_channel`` returns None when the AP is down + the
    NM profile carries no channel; the scan JSON propagates None so
    the UI knows it can't render channel-match pills.
    """
    with (
        patch("meeting_scribe.wifi_wan.scan_upstream", new=AsyncMock(return_value=[])),
        patch("meeting_scribe.wifi.runtime_ap_channel", new=AsyncMock(return_value=None)),
        TestClient(scan_app, base_url="http://test") as client,
    ):
        resp = client.get("/api/admin/wan/scan")
    assert resp.status_code == 200
    assert resp.json()["ap_channel"] is None


@pytest.mark.real_gb10  # exercises the host's real per-iface connectivity probe; not hermetic
def test_scan_returns_consolidated_networks_and_raw_entries(scan_app) -> None:
    """REST scan exposes both ``networks`` (consolidated) and ``entries`` (raw)."""
    from meeting_scribe.wifi_sta import ScanEntry

    entries = [
        ScanEntry(
            bssid="aa:00:00:00:00:01",
            ssid="DellEfficiency_Guest",
            channel=36,
            signal_dbm=-50.0,
            security="open",
        ),
        ScanEntry(
            bssid="aa:00:00:00:00:02",
            ssid="DellEfficiency_Guest",
            channel=1,
            signal_dbm=-72.0,
            security="open",
        ),
        ScanEntry(
            bssid="bb:00:00:00:00:01",
            ssid="DellEfficiency_Corp",
            channel=36,
            signal_dbm=-58.0,
            security="wpa2-psk",
        ),
    ]
    with (
        patch("meeting_scribe.wifi_wan.scan_upstream", new=AsyncMock(return_value=entries)),
        TestClient(scan_app, base_url="http://test") as client,
    ):
        resp = client.get("/api/admin/wan/scan")
    assert resp.status_code == 200
    body = resp.json()
    # Consolidated form: one row per (SSID, security).
    networks = {(n["ssid"], n["security"]): n for n in body["networks"]}
    guest = networks[("DellEfficiency_Guest", "open")]
    assert guest["ap_count"] == 2
    assert sorted(guest["bands"]) == ["a", "bg"]
    assert guest["best_signal_band"] == "a"  # strongest BSS is on ch 36

    # Raw form preserved for advanced callers.
    raw_bssids = {e["bssid"] for e in body["entries"]}
    assert raw_bssids == {"aa:00:00:00:00:01", "aa:00:00:00:00:02", "bb:00:00:00:00:01"}


@pytest.mark.real_gb10  # exercises the host's real per-iface connectivity probe; not hermetic
def test_scan_marks_creatable_field_per_security_type(scan_app) -> None:
    """The consolidated scan JSON includes ``creatable: bool`` so the UI
    can disable Use for OWE / SAE / EAP / unknown without duplicating the
    phase policy.
    """
    from meeting_scribe.wifi_sta import ScanEntry

    entries = [
        ScanEntry(
            bssid="aa:00:00:00:00:01", ssid="OpenSSID", channel=6, signal_dbm=-50, security="open"
        ),
        ScanEntry(
            bssid="aa:00:00:00:00:02",
            ssid="WPA2SSID",
            channel=6,
            signal_dbm=-50,
            security="wpa2-psk",
        ),
        ScanEntry(
            bssid="aa:00:00:00:00:03", ssid="OWESSID", channel=6, signal_dbm=-50, security="owe"
        ),
        ScanEntry(
            bssid="aa:00:00:00:00:04",
            ssid="SAESSID",
            channel=6,
            signal_dbm=-50,
            security="wpa3-sae",
        ),
        ScanEntry(
            bssid="aa:00:00:00:00:05", ssid="EAPSSID", channel=6, signal_dbm=-50, security="wpa-eap"
        ),
    ]
    with (
        patch("meeting_scribe.wifi_wan.scan_upstream", new=AsyncMock(return_value=entries)),
        TestClient(scan_app, base_url="http://test") as client,
    ):
        resp = client.get("/api/admin/wan/scan")
    by_ssid = {n["ssid"]: n for n in resp.json()["networks"]}
    assert by_ssid["OpenSSID"]["creatable"] is True
    assert by_ssid["WPA2SSID"]["creatable"] is True
    assert by_ssid["OWESSID"]["creatable"] is False
    assert by_ssid["SAESSID"]["creatable"] is False
    assert by_ssid["EAPSSID"]["creatable"] is False
