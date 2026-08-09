"""Admin-mode AP landing: land the operator on ``/auth`` (the sign-in
page) directly instead of a portal interstitial.

* ``GET /`` when ``wifi_mode=admin`` and no cookies → 302 ``/auth``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient


@pytest.fixture
def fresh_settings(tmp_path: Path, monkeypatch):
    """Pin settings_store to a per-test JSON file."""
    settings_path = tmp_path / "settings.json"
    import meeting_scribe.server_support.settings_store as store

    monkeypatch.setattr(store, "SETTINGS_OVERRIDE_FILE", settings_path)
    monkeypatch.setattr(store, "_settings_cache", None)
    monkeypatch.setattr(store, "_settings_cache_mtime", 0.0)
    monkeypatch.setattr(store, "_legacy_migration_attempted", False)
    return store


# ─── / when wifi_mode=admin ────────────────────────────────────


def _build_views_app() -> FastAPI:
    """A minimal app with just the views router so /-routing is testable."""
    from meeting_scribe.routes import views as views_routes

    app = FastAPI()
    app.include_router(views_routes.router)
    return app


def test_index_redirects_to_auth_in_admin_mode_without_cookies(fresh_settings, monkeypatch):
    """Admin AP, no cookies → /auth. The portal interstitial is for the
    guest-pin SSID flow, not the fixed admin SSID."""
    fresh_settings._save_settings_override({"wifi_mode": "admin"})

    # Stub out the captive_ack side effect so we don't need a real
    # hotspot state file for the test.
    monkeypatch.setattr("meeting_scribe.routes.views._captive_ack", lambda req: None)
    monkeypatch.setattr("meeting_scribe.routes.views.has_admin_session", lambda req: False)

    app = _build_views_app()
    with TestClient(app, base_url="http://test", follow_redirects=False) as client:
        resp = client.get("/")
    assert resp.status_code == 302
    assert resp.headers["location"] == "/auth"


def test_index_serves_admin_page_when_admin_session_present(fresh_settings, monkeypatch):
    fresh_settings._save_settings_override({"wifi_mode": "admin"})
    monkeypatch.setattr("meeting_scribe.routes.views.has_admin_session", lambda req: True)
    monkeypatch.setattr("meeting_scribe.routes.views._HTML", {"index": "<html>admin-index</html>"})

    app = _build_views_app()
    with TestClient(app, base_url="http://test", follow_redirects=False) as client:
        resp = client.get("/")
    assert resp.status_code == 200
    assert "admin-index" in resp.text


def test_index_serves_guest_when_portal_cookie_present(fresh_settings, monkeypatch):
    """A guest who already dismissed the portal lands on the guest view,
    regardless of AP mode."""
    fresh_settings._save_settings_override({"wifi_mode": "admin"})
    monkeypatch.setattr("meeting_scribe.routes.views._captive_ack", lambda req: None)
    monkeypatch.setattr("meeting_scribe.routes.views.has_admin_session", lambda req: False)
    monkeypatch.setattr("meeting_scribe.routes.views._HTML", {"guest": "<html>guest-view</html>"})

    app = _build_views_app()
    with TestClient(app, base_url="http://test", follow_redirects=False) as client:
        client.cookies.set("scribe_portal", "done")
        resp = client.get("/")
    assert resp.status_code == 200
    assert "guest-view" in resp.text


def test_index_serves_portal_when_wifi_mode_is_meeting(fresh_settings, monkeypatch):
    """In guest-flow (meeting) AP mode, the portal interstitial is the
    intended landing - preserve the existing behavior."""
    fresh_settings._save_settings_override({"wifi_mode": "meeting"})
    monkeypatch.setattr("meeting_scribe.routes.views._captive_ack", lambda req: None)
    monkeypatch.setattr("meeting_scribe.routes.views.has_admin_session", lambda req: False)
    monkeypatch.setattr("meeting_scribe.routes.views._HTML", {"portal": "<html>portal</html>"})

    app = _build_views_app()
    with TestClient(app, base_url="http://test", follow_redirects=False) as client:
        resp = client.get("/")
    assert resp.status_code == 200
    assert "portal" in resp.text


def test_admin_mode_ap_active_swallows_settings_failures(monkeypatch):
    """Defensive: a settings_store hiccup must NOT crash the / route."""
    from meeting_scribe.routes import views as views_routes

    def _explode():
        raise RuntimeError("simulated settings_store failure")

    # Patch the imported loader inside views.py.
    monkeypatch.setattr(
        "meeting_scribe.server_support.settings_store._load_settings_override",
        _explode,
    )
    assert views_routes._admin_mode_ap_active() is False


# ─── Guest-cookie precedence over a stale admin cookie ─────────


def test_index_prefers_guest_signal_over_stale_admin_cookie(fresh_settings, monkeypatch):
    """Regression: a tester who signs in as admin then enters the
    guest PIN must land on the guest view, NOT bounce into the admin
    panel. Reported 2026-05-26: "I joined the SSID, put the 1618 ID
    into the guest login, but it logged me into the admin panel".

    The bug was an ordering one - ``index()`` checked
    ``has_admin_session`` before the guest signal. Reversed the order
    so an explicit guest sign-in wins, even when the browser still has
    the older admin cookie.
    """
    fresh_settings._save_settings_override({"wifi_mode": "admin"})
    monkeypatch.setattr("meeting_scribe.routes.views._captive_ack", lambda req: None)
    # Stale admin cookie present on this browser.
    monkeypatch.setattr("meeting_scribe.routes.views.has_admin_session", lambda req: True)
    # Fresh guest cookie minted by the post-PIN flow.
    monkeypatch.setattr(
        "meeting_scribe.routes.guest_auth.verify_guest_cookie",
        lambda cookie, max_age=0: cookie == "good-guest-cookie",
    )
    monkeypatch.setattr(
        "meeting_scribe.routes.views._HTML",
        {"guest": "<html>guest-view</html>", "index": "<html>admin-index</html>"},
    )

    app = _build_views_app()
    with TestClient(app, base_url="http://test", follow_redirects=False) as client:
        client.cookies.set("scribe_admin", "stale-admin-cookie")
        client.cookies.set("ms_guest", "good-guest-cookie")
        resp = client.get("/")
    assert resp.status_code == 200
    assert "guest-view" in resp.text, (
        "guest signal (ms_guest cookie) must win over a stale admin session - see test docstring"
    )


def test_index_admin_cookie_beats_stale_guest_ipset_membership(fresh_settings, monkeypatch):
    """Regression: an admin whose IP is still in ``ms-allowed-guests``
    (e.g. captive-portal testing earlier in the session) MUST still
    land on the admin index when their browser carries a valid
    ``scribe_admin`` cookie. The first version of the guest-precedence
    fix had ipset membership beating the admin cookie - which left
    every probe + every dev box stuck on the guest page once they had
    poked the captive PIN flow even once.
    """
    fresh_settings._save_settings_override({"wifi_mode": "admin"})
    monkeypatch.setattr("meeting_scribe.routes.views._captive_ack", lambda req: None)
    monkeypatch.setattr("meeting_scribe.routes.views.has_admin_session", lambda req: True)
    # No explicit guest cookie. But the firewall_allowlist DOES say
    # this IP is a guest.
    import meeting_scribe.server_support.firewall_allowlist as fw

    monkeypatch.setattr(fw, "is_guest", lambda ip: True)
    monkeypatch.setattr(
        "meeting_scribe.routes.views._HTML",
        {"index": "<html>admin-index</html>", "guest": "<html>guest-view</html>"},
    )

    app = _build_views_app()
    with TestClient(app, base_url="http://test", follow_redirects=False) as client:
        client.cookies.set("scribe_admin", "good-admin-cookie")
        resp = client.get("/")
    assert resp.status_code == 200
    assert "admin-index" in resp.text, (
        "an admin with a valid scribe_admin cookie must NOT be downgraded "
        "to the guest view just because their IP is in ms-allowed-guests"
    )


def test_index_ipset_fallback_still_works_with_no_cookies(fresh_settings, monkeypatch):
    """And the bridge from the captive flow still works: no cookies on
    the browser (iOS CNA → Safari boundary), but the IP is in the
    guest ipset → render the guest view."""
    fresh_settings._save_settings_override({"wifi_mode": "admin"})
    monkeypatch.setattr("meeting_scribe.routes.views._captive_ack", lambda req: None)
    monkeypatch.setattr("meeting_scribe.routes.views.has_admin_session", lambda req: False)
    import meeting_scribe.server_support.firewall_allowlist as fw

    # Post-D3 the view fallback requires the IP's live lease MAC to still match
    # the one recorded at guest sign-in (is_guest_mac_bound), not raw membership.
    monkeypatch.setattr(fw, "is_guest_mac_bound", lambda ip: True)
    monkeypatch.setattr(
        "meeting_scribe.routes.views._HTML",
        {"guest": "<html>guest-view</html>"},
    )

    app = _build_views_app()
    with TestClient(app, base_url="http://test", follow_redirects=False) as client:
        resp = client.get("/")
    assert resp.status_code == 200
    assert "guest-view" in resp.text


def test_post_guest_pin_clears_admin_cookie(monkeypatch, tmp_path):
    """Belt-and-braces: POST /api/auth/guest-pin sends a
    ``Set-Cookie: scribe_admin=...; Max-Age=0`` so any leftover admin
    session is killed at the source the moment the guest authes."""
    monkeypatch.setenv("SCRIBE_STATE_DIR", str(tmp_path))

    from meeting_scribe.routes import guest_auth

    # Stub the PIN verifier so we don't have to prime the HMAC.
    monkeypatch.setattr(
        "meeting_scribe.setup_state.verify_guest_pin",
        lambda candidate, *, admin_secret: candidate == "1618",
    )

    # Stub the admin-secret store: any 32-byte buffer works.
    class _StubStore:
        secret = b"\x00" * 32

    monkeypatch.setattr(guest_auth, "_admin_secret_store", lambda: _StubStore())

    # Stub the captive ipset side-effect (no firewall in the test).
    async def _noop(req):
        return None

    monkeypatch.setattr(guest_auth, "_captive_add_guest", _noop)

    app = FastAPI()
    app.include_router(guest_auth.router)
    with TestClient(app, base_url="http://test", follow_redirects=False) as client:
        resp = client.post("/api/auth/guest-pin", data={"pin": "1618"})

    assert resp.status_code == 303
    # Find every Set-Cookie header. starlette flattens them into one
    # comma-joined string, so split on the cookie boundary.
    raw_cookies = resp.headers.get_list("set-cookie")
    set_admin = [c for c in raw_cookies if c.lower().startswith("scribe_admin=")]
    assert set_admin, "guest-pin response should clear scribe_admin cookie"
    cleared = set_admin[0].lower()
    assert "max-age=0" in cleared or 'scribe_admin=""' in cleared or "scribe_admin=;" in cleared, (
        f"scribe_admin cookie should be cleared; got {set_admin[0]!r}"
    )
