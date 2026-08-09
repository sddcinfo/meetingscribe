"""``net_daemon.admin_app`` - minimal HTTPS surface for :4443.

Pins the architectural contract that the daemon's FastAPI app exposes
EXACTLY the routes the operator needs to manage the network without
the main service: WAN + WARP + auth + shell. No accidental drift into
the main app's meetings/asr/tts/translate surfaces.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

# Capture the genuine guard function at MODULE IMPORT TIME (collection phase),
# before any test's _build_app(admin_ok=True) can overwrite admin_guard's
# module-level attribute with a permissive lambda and leave it unrestored.
# Using the captured reference in the fixture guarantees we always reinstall
# the real gate regardless of which other test ran before us.
from meeting_scribe.server_support.admin_guard import (
    _require_admin_response as _GENUINE_REQUIRE_ADMIN_RESPONSE,
)


@pytest.fixture
def admin_app(monkeypatch, tmp_path, appliance_profile):
    """Build the daemon admin app with a fresh-in-tmp auth realm.

    ``appliance_profile`` pins auth-on: the :4443 net daemon is an appliance
    surface, and its shell root (``GET /``) is a GET read that the tiered gate
    treats as OPEN on an auth-off host - so ``has_admin_session`` would pass
    cookieless there and the unauth-redirect tests could not see their 303. The
    redirect-before-shell contract is the appliance's, so pin it.

    Defends against a long-standing cross-test leak: several other
    suites (``test_admin_warp_api.py``, ``test_wan_mode_control.py``,
    ``test_mic_mute.py``, ``test_admin_bt_api.py``,
    ``test_admin_credentials_api.py``) replace the route modules'
    ``_require_admin_response`` with a permissive ``lambda req: None``
    via DIRECT attribute assignment - never restored. Whichever of
    those runs last leaves the gate wide open for every subsequent
    test that reuses ``admin_wan.router`` / ``admin_warp.router`` -
    which the daemon admin app does. These tests assert the REAL 403
    gate, so they MUST re-install the genuine
    ``admin_guard._require_admin_response`` (monkeypatch auto-reverts
    it cleanly when the test ends).
    """
    # Redirect every persistent file used by configure_admin_signer +
    # ensure_claimed into tmp_path so the test doesn't touch real
    # ~/.config or /var/lib state. ``SCRIBE_ADMIN_SECRET_FILE`` is the
    # var ``terminal.auth._env_path`` actually reads; ``SCRIBE_STATE_DIR``
    # is where the HMACs + setup-complete marker live.
    monkeypatch.setenv("MEETING_SCRIBE_SESSION_SALT_PATH", str(tmp_path / "session-salt"))
    monkeypatch.setenv("SCRIBE_ADMIN_SECRET_FILE", str(tmp_path / "admin-secret"))
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SCRIBE_STATE_DIR", str(state_dir))
    from meeting_scribe.runtime import state

    monkeypatch.setattr(state, "_terminal_cookie_signer", None, raising=False)
    monkeypatch.setattr(state, "_terminal_admin_secret", None, raising=False)
    monkeypatch.setattr(state, "boot_session_id", None, raising=False)

    # Undo any leaked permissive ``_require_admin_response`` on the
    # route modules. monkeypatch.setattr restores the genuine
    # admin-guard function and auto-reverts at test teardown, so we
    # also stop leaking onward to OTHER suites.
    # Use _GENUINE_REQUIRE_ADMIN_RESPONSE (captured at module-import time)
    # rather than importing from admin_guard here: by the time this fixture
    # runs, other tests may have already overwritten admin_guard's module
    # attribute with a permissive lambda and left it unrestored.
    from meeting_scribe.routes import admin_wan, admin_warp

    monkeypatch.setattr(admin_wan, "_require_admin_response", _GENUINE_REQUIRE_ADMIN_RESPONSE)
    monkeypatch.setattr(admin_warp, "_require_admin_response", _GENUINE_REQUIRE_ADMIN_RESPONSE)

    from meeting_scribe.server_support.admin_auth_init import configure_admin_signer

    configure_admin_signer(reset=True)

    from meeting_scribe.net_daemon.admin_app import build_admin_app

    return build_admin_app()


def test_healthz_no_auth_required(admin_app) -> None:
    """``/healthz`` is intentionally auth-free - used by systemd /
    curl smoke tests + the live cold-reboot walkthrough."""
    client = TestClient(admin_app)
    resp = client.get("/healthz")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["ok"] is True
    assert payload["surface"] == "net-daemon-admin"


def test_shell_root_redirects_unauth_to_auth(admin_app) -> None:
    """Root → 303 to /auth when no admin cookie is present.

    User-flagged regression (2026-05-28): hitting the daemon URL in a
    private browser used to render the shell HTML directly, exposing
    the admin UI structure to an anonymous visitor. The redirect
    matches the main service's behaviour and forces sign-in before
    the operator sees anything.
    """
    client = TestClient(admin_app)
    # follow_redirects=False so we observe the 303 directly.
    resp = client.get("/", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/auth"


def test_shell_root_ipset_admin_sso_bridge(admin_app, monkeypatch) -> None:
    """Captive-gateway SSO: an ipset-admin client with NO cookie (e.g.
    authed in the iOS captive sheet, separate cookie jar from Safari)
    still gets the shell on :4443 - the bridge mints + sets a cookie."""
    from meeting_scribe.server_support import firewall_allowlist

    # Post-D3 the SSO bridge requires the IP's live lease MAC to still match the
    # one recorded at admin sign-in (is_admin_mac_bound), not raw membership.
    monkeypatch.setattr(firewall_allowlist, "is_admin_mac_bound", lambda ip: True)
    client = TestClient(admin_app)
    resp = client.get("/", follow_redirects=False)
    assert resp.status_code == 200
    # A scribe_admin cookie was minted + set so later requests are cookie-based.
    assert "scribe_admin" in resp.headers.get("set-cookie", "")


def test_shell_root_no_bridge_for_non_admin_ip(admin_app, monkeypatch) -> None:
    """A non-ipset-admin client with no cookie still 303s to /auth."""
    from meeting_scribe.server_support import firewall_allowlist

    monkeypatch.setattr(firewall_allowlist, "is_admin", lambda ip: False)
    client = TestClient(admin_app)
    resp = client.get("/", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/auth"


def test_shell_root_returns_html_when_authenticated(admin_app) -> None:
    """Root → admin shell HTML when a valid scribe_admin cookie is
    present. Verifies the auth gate is keyed off the SAME signer the
    main service uses, so SSO works."""
    from meeting_scribe.runtime import state

    # Mint a cookie using the live signer (configured by the fixture).
    signer = state._terminal_cookie_signer
    assert signer is not None, "fixture must configure the cookie signer"
    cookie_value = signer.issue(session_id="test-session-id")

    client = TestClient(admin_app)
    client.cookies.set("scribe_admin", cookie_value)
    resp = client.get("/", follow_redirects=False)
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    body = resp.text
    # Must contain the wan-card markup - the whole point of the shell.
    assert 'id="wan-card"' in body
    # Must reference the daemon's CSS bundle (built by build_css.py).
    assert "net-daemon-admin.css" in body


def test_wan_routes_require_admin_cookie(admin_app) -> None:
    """The reused admin_wan router still gates on the cookie - no
    unauth bypass just because we're on the daemon surface."""
    client = TestClient(admin_app)
    resp = client.get("/api/admin/wan/status")
    assert resp.status_code == 403
    assert resp.json().get("error") == "forbidden"


def test_warp_routes_require_admin_cookie(admin_app) -> None:
    """Same gate on the WARP router."""
    client = TestClient(admin_app)
    resp = client.get("/api/admin/warp/status")
    assert resp.status_code == 403


def test_auth_endpoint_registered(admin_app) -> None:
    """``/auth`` must be reachable so the operator can sign in via the
    daemon's :4443 surface (same cookie realm as the main app)."""
    client = TestClient(admin_app)
    resp = client.get("/auth")
    # /auth renders HTML for the sign-in form; status 200 with HTML body.
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]


def test_admin_authorize_endpoint_registered(admin_app) -> None:
    """``/api/admin/authorize`` must accept POST (the form action)."""
    client = TestClient(admin_app)
    # No password → rejected, but the route MUST exist (no 404).
    resp = client.post("/api/admin/authorize", json={"password": "WRONG"})
    assert resp.status_code != 404, "authorize route missing from daemon app"


def test_auth_page_is_admin_only(admin_app) -> None:
    """The daemon's :4443 ``/auth`` is admin-only - it offers the admin
    password form but NOT the guest-PIN form (a guest sign-in there
    would dead-end at ``/``, which only accepts an admin session)."""
    client = TestClient(admin_app)
    body = client.get("/auth").text
    assert "/api/admin/authorize" in body, "admin sign-in form must be present"
    assert "/api/auth/guest-pin" not in body, "guest-PIN form must be omitted on :4443"


def test_guest_pin_endpoint_not_on_daemon(admin_app) -> None:
    """The guest auth router is NOT mounted on the daemon - only the
    admin surface lives here."""
    client = TestClient(admin_app)
    resp = client.post("/api/auth/guest-pin", data={"pin": "0000"})
    assert resp.status_code == 404


def test_authorize_with_deterministic_password_mints_cookie_and_opens_egress(
    admin_app, monkeypatch
) -> None:
    """End-to-end self-contained sign-in on :4443 with the :443 main
    service NOT running: claim the box headlessly, POST the deterministic
    admin password, and confirm (1) a valid ``scribe_admin`` cookie is
    minted and accepted by ``has_admin_session``, and (2) the caller's IP
    is added to ``ms-allowed-admins`` (the WAN-egress trigger)."""
    from meeting_scribe import setup_state
    from meeting_scribe.runtime import state

    # Headless claim writes admin-password-hmac under SCRIBE_STATE_DIR so
    # verify_admin_password accepts the deterministic password.
    setup_state.ensure_claimed(admin_secret=state._terminal_admin_secret.secret)
    password = setup_state._effective_admin_password()

    # Capture the egress hook (ipset add) without touching the firewall.
    added: list[str] = []

    async def _fake_add_admin(ip: str) -> bool:
        added.append(ip)
        return True

    from meeting_scribe.server_support import firewall_allowlist

    monkeypatch.setattr(firewall_allowlist, "add_admin", _fake_add_admin)

    client = TestClient(admin_app)
    resp = client.post(
        "/api/admin/authorize",
        json={"password": password},
        follow_redirects=False,
    )
    assert resp.status_code == 200, resp.text
    set_cookie = resp.headers.get("set-cookie", "")
    assert "scribe_admin=" in set_cookie

    # The minted cookie is accepted by the shared signer's gate.
    cookie_val = client.cookies.get("scribe_admin")
    assert cookie_val is not None
    assert state._terminal_cookie_signer.verify(cookie_val)

    # Sign-in opened WAN egress for the caller's IP.
    assert added, "authorize must add the caller IP to ms-allowed-admins (egress trigger)"


def _authed_client(admin_app):
    from meeting_scribe.runtime import state

    client = TestClient(admin_app)
    client.cookies.set("scribe_admin", state._terminal_cookie_signer.issue(session_id="sys-test"))
    return client


class _FakeResp:
    def __init__(self, status: int, data: dict) -> None:
        self.status_code = status
        self._data = data

    def json(self) -> dict:
        return self._data


def _patch_httpx(monkeypatch, *, status: int | None = None, data=None, raise_exc=None):
    import httpx

    class _FakeClient:
        def __init__(self, *a, **k) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, headers=None):
            if raise_exc is not None:
                raise raise_exc
            return _FakeResp(status, data or {})

    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)


def test_system_status_requires_admin(admin_app) -> None:
    """The aggregator is admin-gated (403 unauth)."""
    resp = TestClient(admin_app).get("/api/admin/system/status")
    assert resp.status_code == 403


def test_system_status_aggregates_main_when_reachable(admin_app, monkeypatch) -> None:
    """Authed + main :443 returns 200 → main=reachable with backends +
    meeting + audio fields surfaced. The caller cookie is forwarded."""
    _patch_httpx(
        monkeypatch,
        status=200,
        data={
            "backend_details": {"asr": {"ready": True, "status": "active"}},
            "meeting": {"id": "m1", "state": "idle"},
            "audio_route_status": "ok",
            "server_mic_active_live": True,
        },
    )
    resp = _authed_client(admin_app).get("/api/admin/system/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["main"] == "reachable"
    assert body["backends"]["asr"]["ready"] is True
    assert body["meeting"]["state"] == "idle"
    assert body["audio_route_status"] == "ok"
    assert body["server_mic_active_live"] is True


def test_system_status_warming_when_probe_fails(admin_app, monkeypatch) -> None:
    """Main :443 unreachable (connection refused) → main=warming, not an
    error - the operator watches the system come up."""
    _patch_httpx(monkeypatch, raise_exc=OSError("connection refused"))
    resp = _authed_client(admin_app).get("/api/admin/system/status")
    assert resp.status_code == 200
    assert resp.json()["main"] == "warming"


def test_system_status_surfaces_warp_degraded(admin_app, monkeypatch) -> None:
    """The net-daemon-local WARP-degraded flag is surfaced even while
    :443 is still warming."""
    from meeting_scribe.runtime import state

    monkeypatch.setattr(state, "warp_boot_teardown_degraded", True, raising=False)
    _patch_httpx(monkeypatch, raise_exc=OSError("refused"))
    body = _authed_client(admin_app).get("/api/admin/system/status").json()
    assert body["warp_degraded"] is True


def test_no_meetings_routes_leaked(admin_app) -> None:
    """Architectural guarantee: the daemon's surface is WAN/WARP/auth
    only - no accidental imports drag in /api/meetings, /api/asr,
    /api/tts, etc. (those depend on state.config + backends that the
    daemon doesn't initialise)."""
    client = TestClient(admin_app)
    for path in ("/api/meetings", "/api/asr/status", "/api/tts/status"):
        resp = client.get(path)
        assert resp.status_code == 404, (
            f"unexpected route reachable from daemon: {path} (got {resp.status_code})"
        )


def test_network_admin_grant_revoke_endpoints(monkeypatch) -> None:
    """The loopback :4480 wan-ops app grants/revokes the ms-allowed-admins
    ipset for the IP the :4443 console forwards, so proving admin on the
    console grants NAT + SSH for that client (and logout/rotation drops it)."""
    from meeting_scribe.net_daemon.admin_app import build_wan_ops_app
    from meeting_scribe.server_support import firewall_allowlist

    granted: list[str] = []
    revoked: list[str] = []

    async def _fake_add(ip: str) -> bool:
        granted.append(ip)
        return True

    async def _fake_remove(ip: str) -> bool:
        revoked.append(ip)
        return True

    async def _fake_list() -> set[str]:
        return {"10.42.0.7", "10.42.0.8"}

    monkeypatch.setattr(firewall_allowlist, "add_admin", _fake_add)
    monkeypatch.setattr(firewall_allowlist, "remove_admin", _fake_remove)
    monkeypatch.setattr(firewall_allowlist, "list_admins", _fake_list)

    client = TestClient(build_wan_ops_app())

    resp = client.post("/api/admin/network-admin/grant", json={"ip": "10.42.0.42"})
    assert resp.status_code == 200 and resp.json()["ok"] is True
    assert granted == ["10.42.0.42"]

    # Missing IP is a 400, not a silent grant.
    assert client.post("/api/admin/network-admin/grant", json={}).status_code == 400

    resp = client.post("/api/admin/network-admin/revoke", json={"ip": "10.42.0.42"})
    assert resp.status_code == 200 and resp.json()["ok"] is True
    assert revoked == ["10.42.0.42"]

    # revoke-all (password rotation) drops every grant; no body required.
    resp = client.post("/api/admin/network-admin/revoke-all")
    assert resp.status_code == 200 and resp.json()["revoked"] == 2
    assert set(revoked[1:]) == {"10.42.0.7", "10.42.0.8"}
