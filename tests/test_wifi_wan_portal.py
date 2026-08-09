"""Upstream Cisco ISE captive-portal sign-in (``wifi_wan.portal_login``).

Drives the reverse-engineered ISE Central-Web-Auth flow against the
:data:`NMCLI_RUNNER` curl seam. No network / real subprocess / sleeps.
"""

from __future__ import annotations

import asyncio
import subprocess
import urllib.parse
from pathlib import Path

import pytest

import meeting_scribe.wifi_wan as wifi_wan
from meeting_scribe.server_support import secrets

_USER = "GUESTUSER"
_PASS = "S3kretPa55!word"  # distinctive so we can assert it never hits argv


def _resp(stdout: str, rc: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr="")


def test_portal_credential_keys():
    assert wifi_wan.portal_credential_keys("DellEfficiency_Guest") == (
        "DELLEFFICIENCY_GUEST_USERNAME",
        "DELLEFFICIENCY_GUEST_PASSWORD",
    )
    # non-alnum runs collapse to one underscore; edges trimmed
    assert wifi_wan.portal_credential_keys("My WiFi-5G!") == (
        "MY_WIFI_5G_USERNAME",
        "MY_WIFI_5G_PASSWORD",
    )


@pytest.fixture
def _online_after_submit(monkeypatch):
    """probe: 'limited' first, then 'full' (simulating the ISE CoA landing)."""
    calls = {"n": 0}

    async def _probe():
        calls["n"] += 1
        return ("limited", None) if calls["n"] == 1 else ("full", None)

    monkeypatch.setattr(wifi_wan, "probe_wlan_sta_connectivity", _probe)
    monkeypatch.setattr(
        secrets,
        "resolve_secrets",
        lambda keys: {k: (_USER if k.endswith("USERNAME") else _PASS) for k in keys},
    )

    async def _nosleep(_seconds):
        return None

    monkeypatch.setattr(wifi_wan.asyncio, "sleep", _nosleep)
    return calls


def test_portal_login_success(monkeypatch, _online_after_submit):
    login_html = (
        '<form id="portalloginForm" name="loginForm" '
        'action="LoginSubmit.action?from=LOGIN" method="POST">'
        '<input type="text" name="user.username" id="user.username" value="" />'
        '<input type="password" name="user.password" value="" />'
        '<input type="checkbox" name="aupAccepted" id="aupAccepted" value="true"/>'
        '<input type="hidden" name="portal" value="PORTAL_ID">'
        '<input type="hidden" name="token" value="CSRF_TOKEN" /></form>'
    )
    detect = (
        '<meta http-equiv="refresh" content="1; '
        "URL=https://guest.example:8443/portal/gateway?"
        'sessionId=S&portal=PORTAL_ID&action=cwa&token=T">'
        "\n__EFFURL__http://nmcheck.gnome.org/check_network_status.txt"
    )
    gateway_eff = (
        "https://guest.example:8443/portal/PortalSetup.action?portal=PORTAL_ID&sessionId=S"
    )
    # a page-global CSRFGuard token OUTSIDE portalloginForm - must be ignored
    gateway_page = (
        '<input type="hidden" name="token" value="GLOBAL_DECOY_TOKEN">'
        + login_html
        + "\n__EFFURL__"
        + gateway_eff
    )
    seen = {}

    async def runner(argv, timeout):
        url = argv[-1]
        if url == wifi_wan._CAPTIVE_PROBE_URL:
            return _resp(detect)
        if "gateway" in url:
            return _resp(gateway_page)
        if "LoginSubmit.action" in url:
            seen["argv"] = argv
            seen["url"] = url
            for i, a in enumerate(argv):
                if a == "--data" and argv[i + 1].startswith("@"):
                    seen["body"] = Path(argv[i + 1][1:]).read_text()
            return _resp("You are now signed on to the network")
        return _resp("")

    monkeypatch.setattr(wifi_wan, "NMCLI_RUNNER", runner)

    ok, msg = asyncio.run(wifi_wan.portal_login("DellEfficiency_Guest"))

    assert ok, msg
    assert seen["url"] == "https://guest.example:8443/portal/LoginSubmit.action?from=LOGIN"
    # the form-scoped token is used, not the page-global decoy
    assert "token=CSRF_TOKEN" in seen["body"]
    assert "GLOBAL_DECOY_TOKEN" not in seen["body"]
    assert "aupAccepted=true" in seen["body"]
    assert "portal=PORTAL_ID" in seen["body"]
    # ISE requires the Referer header
    assert "-e" in seen["argv"]
    # credentials go through the --data @file body, never argv (process table)
    assert any(a.startswith("@") for a in seen["argv"])
    assert _PASS not in " ".join(seen["argv"])
    assert _USER not in " ".join(seen["argv"])


def test_portal_login_already_online(monkeypatch):
    async def _probe():
        return ("full", None)

    monkeypatch.setattr(wifi_wan, "probe_wlan_sta_connectivity", _probe)
    ok, msg = asyncio.run(wifi_wan.portal_login("DellEfficiency_Guest"))
    assert ok
    assert "online" in msg


def test_portal_login_missing_creds(monkeypatch):
    async def _probe():
        return ("limited", None)

    monkeypatch.setattr(wifi_wan, "probe_wlan_sta_connectivity", _probe)

    def _raise(keys):
        raise secrets.SecretNotFoundError("not present")

    monkeypatch.setattr(secrets, "resolve_secrets", _raise)
    ok, msg = asyncio.run(wifi_wan.portal_login("DellEfficiency_Guest"))
    assert not ok
    assert "portal-creds" in msg


def test_portal_login_rejected_credentials(monkeypatch, _online_after_submit):
    login_html = (
        '<form id="portalloginForm" action="LoginSubmit.action?from=LOGIN" method="POST">'
        '<input type="hidden" name="portal" value="P">'
        '<input type="hidden" name="token" value="T" /></form>'
    )
    detect = (
        '<meta http-equiv="refresh" content="1; URL=https://g.example:8443/portal/gateway?x=1">'
    )

    async def runner(argv, timeout):
        url = argv[-1]
        if url == wifi_wan._CAPTIVE_PROBE_URL:
            return _resp(detect)
        if "gateway" in url:
            return _resp(
                login_html + "\n__EFFURL__https://g.example:8443/portal/PortalSetup.action"
            )
        if "LoginSubmit.action" in url:
            return _resp("Invalid username or password")
        return _resp("")

    monkeypatch.setattr(wifi_wan, "NMCLI_RUNNER", runner)
    ok, msg = asyncio.run(wifi_wan.portal_login("DellEfficiency_Guest"))
    assert not ok
    assert "rejected" in msg


def test_sta_route_metric_respects_prefer_sta(monkeypatch):
    from meeting_scribe.server_support import settings_store

    monkeypatch.setattr(settings_store, "_effective_wan_prefer_sta", lambda: True)
    assert wifi_wan._sta_route_metric() == wifi_wan.STA_PREFERRED_METRIC
    # "Prefer Wi-Fi over wired LAN" toggle: when ON, the WiFi STA default route
    # must WIN over the wired LAN (the GB10↔GB10 crossover carries no internet),
    # so the preferred metric sits BELOW wired (lower metric = higher priority)
    # - and well below the unpreferred STA metric so the toggle is observable.
    # The old 200 > 100 never actually beat a present LAN; 50 does (see wifi_wan).
    assert wifi_wan.STA_PREFERRED_METRIC < wifi_wan.WIRED_TARGET_METRIC
    assert wifi_wan.STA_PREFERRED_METRIC < wifi_wan.STA_TARGET_METRIC

    monkeypatch.setattr(settings_store, "_effective_wan_prefer_sta", lambda: False)
    assert wifi_wan._sta_route_metric() == wifi_wan.STA_TARGET_METRIC


def test_nm_add_profile_uses_qualified_bssid(monkeypatch):
    captured = {}

    async def runner(argv, timeout):
        captured["argv"] = argv
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(wifi_wan, "NMCLI_RUNNER", runner)
    from meeting_scribe.server_support import settings_store

    monkeypatch.setattr(settings_store, "_effective_wan_prefer_sta", lambda: False)
    asyncio.run(
        wifi_wan._nm_add_profile(
            "ms-test",
            security="open",
            ssid="S",
            bssid="AA:BB:CC:DD:EE:FF",
            band="a",
            psk=None,
            psk_ref=None,
            psk_hash_value="",
            profile_id="11111111-2222-3333-4444-555555555555",
        )
    )
    argv = captured["argv"]
    assert "802-11-wireless.bssid" in argv
    assert "bssid" not in argv  # the bare shorthand (rejected by nmcli) is gone
    assert argv[argv.index("802-11-wireless.bssid") + 1] == "AA:BB:CC:DD:EE:FF"


# ── portal_type dispatch: manual + generic_form ──────────────────


def test_portal_login_manual_does_not_submit(monkeypatch):
    """manual portal type never resolves creds nor POSTs - operator signs in."""

    async def _probe():
        return ("portal", "http://portal.example/login")

    monkeypatch.setattr(wifi_wan, "probe_wlan_sta_connectivity", _probe)

    def _boom(_keys):
        raise AssertionError("resolve_secrets must not be called for manual")

    monkeypatch.setattr(secrets, "resolve_secrets", _boom)
    ok, msg = asyncio.run(wifi_wan.portal_login("SomeGuest", portal_type="manual"))
    assert not ok
    assert "manual" in msg.lower()


@pytest.fixture
def _generic_creds(monkeypatch):
    """probe limited→full + stub generic-form creds + no real sleep."""
    calls = {"n": 0}

    async def _probe():
        calls["n"] += 1
        return ("limited", None) if calls["n"] == 1 else ("full", None)

    monkeypatch.setattr(wifi_wan, "probe_wlan_sta_connectivity", _probe)
    monkeypatch.setattr(
        secrets,
        "resolve_secrets",
        lambda keys: {k: (_USER if k.endswith("USERNAME") else _PASS) for k in keys},
    )

    async def _nosleep(_seconds):
        return None

    monkeypatch.setattr(wifi_wan.asyncio, "sleep", _nosleep)
    return calls


_GENERIC_PAGE = (
    '<html><body><form action="/guestlogin/submit" method="post">'
    '<input type="text" name="username" value="">'
    '<input type="password" name="password" value="">'
    '<input type="hidden" name="csrf" value="TOK123">'
    "</form></body></html>"
)


def test_portal_login_generic_form_success(monkeypatch, _generic_creds):
    seen: dict = {}

    async def runner(argv, timeout):
        url = argv[-1]
        if url == wifi_wan._CAPTIVE_PROBE_URL:
            return _resp(_GENERIC_PAGE + "\n__EFFURL__https://portal.example/login")
        if "submit" in url:
            seen["url"] = url
            seen["argv"] = argv
            for i, a in enumerate(argv):
                if a == "--data" and argv[i + 1].startswith("@"):
                    seen["body"] = Path(argv[i + 1][1:]).read_text()
            return _resp("You are now connected to the network")
        return _resp("")

    monkeypatch.setattr(wifi_wan, "NMCLI_RUNNER", runner)
    ok, msg = asyncio.run(wifi_wan.portal_login("MyGuest", portal_type="generic_form"))
    assert ok, msg
    assert seen["url"] == "https://portal.example/guestlogin/submit"
    # hidden CSRF carried; the secret value reached the body, never argv.
    assert "csrf=TOK123" in seen["body"]
    assert urllib.parse.quote_plus(_PASS) in seen["body"]
    assert _PASS not in " ".join(seen["argv"])
    assert _USER not in " ".join(seen["argv"])


def test_portal_login_generic_form_refuses_cross_origin(monkeypatch, _generic_creds):
    cross_page = (
        '<form action="https://evil.example/steal" method="post">'
        '<input type="text" name="username" value="">'
        '<input type="password" name="password" value=""></form>'
    )
    posted = {"hit": False}

    async def runner(argv, timeout):
        url = argv[-1]
        if url == wifi_wan._CAPTIVE_PROBE_URL:
            return _resp(cross_page + "\n__EFFURL__https://portal.example/login")
        posted["hit"] = True  # any second request would be the exfil POST
        return _resp("")

    monkeypatch.setattr(wifi_wan, "NMCLI_RUNNER", runner)
    ok, msg = asyncio.run(wifi_wan.portal_login("MyGuest", portal_type="generic_form"))
    assert not ok
    assert "cross-origin" in msg.lower()
    assert posted["hit"] is False  # credentials never left the box


def test_portal_login_generic_form_origin_mismatch(monkeypatch, _generic_creds):
    """Same host as probe but != operator-confirmed portal_origin → refuse."""

    async def runner(argv, timeout):
        if argv[-1] == wifi_wan._CAPTIVE_PROBE_URL:
            return _resp(_GENERIC_PAGE + "\n__EFFURL__https://portal.example/login")
        raise AssertionError("must not POST on origin mismatch")

    monkeypatch.setattr(wifi_wan, "NMCLI_RUNNER", runner)
    ok, msg = asyncio.run(
        wifi_wan.portal_login(
            "MyGuest", portal_type="generic_form", portal_origin="captive.corp.example"
        )
    )
    assert not ok
    assert "unconfirmed origin" in msg.lower()
