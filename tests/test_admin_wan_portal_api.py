"""``/api/admin/wan/portal-creds`` + ``/portal-login`` REST surface.

Validates the write-only credential contract (no plaintext ever returned),
profile-id keying, tombstone delete, and strategy-aware sign-in dispatch.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.testclient import TestClient

from meeting_scribe.server_support import secret_store

_UUID = "12345678-1234-4567-8901-123456789abc"
_SSID = "DellEfficiency_Guest"
_UKEY = "DELLEFFICIENCY_GUEST_USERNAME"
_PKEY = "DELLEFFICIENCY_GUEST_PASSWORD"

requires_age = pytest.mark.skipif(
    not secret_store.age_available(), reason="age / age-keygen not installed"
)


def _build_app(monkeypatch, *, admin_ok: bool = True) -> FastAPI:
    """Admin gate stubbed through monkeypatch, so the stub dies with the test
    instead of following the production module into whatever runs next."""
    from meeting_scribe.routes import admin_wan as mod

    monkeypatch.setattr(
        mod,
        "_require_admin_response",
        (lambda req: None)
        if admin_ok
        else (lambda req: JSONResponse({"error": "admin required"}, status_code=403)),
    )
    app = FastAPI()
    app.include_router(mod.router)
    return app


@pytest.fixture
def portal_app(tmp_path: Path, monkeypatch, appliance_capabilities):
    """Admin-OK app, tmp settings store + tmp secret store, one saved profile.

    ``appliance_capabilities``: ``/portal-login`` is NetworkManager-gated, so
    without it the dispatch tests get a 503 on any host without NM running.
    """
    import meeting_scribe.server_support.settings_store as store

    monkeypatch.setattr(store, "SETTINGS_OVERRIDE_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(store, "_settings_cache", None)
    monkeypatch.setattr(store, "_settings_cache_mtime", 0.0)
    monkeypatch.setattr(store, "_legacy_migration_attempted", False)
    monkeypatch.setattr(secret_store, "LOCAL_STORE_DIR", tmp_path / "secrets")
    # No legacy fallback in this test.
    from meeting_scribe.server_support import secrets

    monkeypatch.setattr(secrets, "DECRYPT_SCRIPT_PATH", tmp_path / "no-decrypt.sh")

    store._save_wan_profile(
        {
            "id": _UUID,
            "ssid": _SSID,
            "bssid": None,
            "band": "auto",
            "security": "open",
            "psk_ref": None,
            "channel": None,
            "regdomain": None,
            "last_seen": None,
        }
    )
    return _build_app(monkeypatch), store


# ── presence-only GET ────────────────────────────────────────────


def test_get_portal_creds_not_stored(portal_app):
    app, _ = portal_app
    with TestClient(app, base_url="http://test") as client:
        r = client.get("/api/admin/wan/portal-creds", params={"id": _UUID})
    assert r.status_code == 200
    body = r.json()
    assert body["stored"] is False
    assert body["portal_type"] == "cisco_ise"
    # Contract: no plaintext fields ever.
    assert "username" not in body and "password" not in body


def test_get_portal_creds_bad_id(portal_app):
    app, _ = portal_app
    with TestClient(app, base_url="http://test") as client:
        assert client.get("/api/admin/wan/portal-creds", params={"id": "nope"}).status_code == 400
        miss = client.get("/api/admin/wan/portal-creds", params={"id": _UUID[:-1] + "0"})
        assert miss.status_code == 404


# ── PUT stores creds + strategy (write-only) ─────────────────────


@requires_age
def test_put_portal_creds_stores_without_echo(portal_app):
    app, store = portal_app
    with TestClient(app, base_url="http://test") as client:
        r = client.put(
            "/api/admin/wan/portal-creds",
            json={
                "id": _UUID,
                "username": "alice",
                "password": "S3kret!",
                "portal_type": "generic_form",
                "portal_origin": "captive.corp.example",
            },
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body == {
            "id": _UUID,
            "stored": True,
            "username_set": True,
            "password_set": True,
            "portal_type": "generic_form",
            "portal_origin": "captive.corp.example",
        }
        # Plaintext never echoed.
        assert "alice" not in r.text and "S3kret!" not in r.text

        # Persisted to the store + strategy on the profile.
        assert secret_store.get_secret(_UKEY) == "alice"
        assert secret_store.get_secret(_PKEY) == "S3kret!"
        prof = store._find_wan_profile_by_id(_UUID)
        assert prof["portal_type"] == "generic_form"
        assert prof["portal_origin"] == "captive.corp.example"

        g = client.get("/api/admin/wan/portal-creds", params={"id": _UUID}).json()
        assert g["stored"] is True and g["username_set"] and g["password_set"]


def test_put_portal_creds_validation(portal_app):
    app, _ = portal_app
    with TestClient(app, base_url="http://test") as client:
        # missing password
        assert (
            client.put(
                "/api/admin/wan/portal-creds", json={"id": _UUID, "username": "a"}
            ).status_code
            == 400
        )
        # bad portal_type
        assert (
            client.put(
                "/api/admin/wan/portal-creds",
                json={"id": _UUID, "username": "a", "password": "b", "portal_type": "bogus"},
            ).status_code
            == 400
        )
        # bad portal_origin (scheme not allowed)
        assert (
            client.put(
                "/api/admin/wan/portal-creds",
                json={
                    "id": _UUID,
                    "username": "a",
                    "password": "b",
                    "portal_origin": "https://x/y",
                },
            ).status_code
            == 400
        )
        # unknown id
        assert (
            client.put(
                "/api/admin/wan/portal-creds",
                json={"id": _UUID[:-1] + "0", "username": "a", "password": "b"},
            ).status_code
            == 404
        )


# ── DELETE tombstones ────────────────────────────────────────────


@requires_age
def test_delete_portal_creds(portal_app):
    app, _ = portal_app
    with TestClient(app, base_url="http://test") as client:
        client.put(
            "/api/admin/wan/portal-creds",
            json={"id": _UUID, "username": "a", "password": "b"},
        )
        d = client.delete("/api/admin/wan/portal-creds", params={"id": _UUID})
        assert d.status_code == 200
        assert d.json()["deleted_local"] is True
        g = client.get("/api/admin/wan/portal-creds", params={"id": _UUID}).json()
        assert g["stored"] is False


# ── portal-login dispatch ────────────────────────────────────────


def test_portal_login_uses_profile_strategy(portal_app):
    app, store = portal_app
    prof = store._find_wan_profile_by_id(_UUID)
    prof["portal_type"] = "generic_form"
    prof["portal_origin"] = "captive.corp.example"
    store._save_wan_profile(prof)

    mock = AsyncMock(return_value=(True, "authenticated"))
    with (
        patch("meeting_scribe.wifi_wan.portal_login", mock),
        TestClient(app, base_url="http://test") as client,
    ):
        r = client.post("/api/admin/wan/portal-login", json={"id": _UUID})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "message": "authenticated"}
    mock.assert_awaited_once_with(
        _SSID, portal_type="generic_form", portal_origin="captive.corp.example"
    )


def test_portal_login_failure_is_422(portal_app):
    app, _ = portal_app
    mock = AsyncMock(return_value=(False, "STA link is down"))
    with (
        patch("meeting_scribe.wifi_wan.portal_login", mock),
        TestClient(app, base_url="http://test") as client,
    ):
        r = client.post("/api/admin/wan/portal-login", json={"id": _UUID})
    assert r.status_code == 422
    assert r.json()["ok"] is False


# ── admin gating ─────────────────────────────────────────────────


def test_portal_routes_require_admin(monkeypatch):
    app = _build_app(monkeypatch, admin_ok=False)
    with TestClient(app, base_url="http://test") as client:
        assert client.get("/api/admin/wan/portal-creds", params={"id": _UUID}).status_code == 403
        assert client.put("/api/admin/wan/portal-creds", json={"id": _UUID}).status_code == 403
        assert client.delete("/api/admin/wan/portal-creds", params={"id": _UUID}).status_code == 403
        assert client.post("/api/admin/wan/portal-login", json={"id": _UUID}).status_code == 403
