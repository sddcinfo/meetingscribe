"""``/api/admin/settings`` is admin-only; public appliance-info is open.

Regression for the review finding that ``PUT /api/admin/settings`` was
guest-writable. Both GET and PUT now require an admin session; the few
public fields (appliance PIN + SSID) moved to an unauthenticated
``GET /api/public/appliance-info`` that is allowlisted in
``hotspot_guard``.
"""

from __future__ import annotations

import inspect

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.testclient import TestClient


@pytest.fixture
def admin_routes_app(monkeypatch):
    """App with the admin router; admin gate is denied by default."""
    from meeting_scribe.server_support import admin_guard

    monkeypatch.setattr(
        admin_guard,
        "_require_admin_response",
        lambda req: JSONResponse({"error": "admin required"}, status_code=403),
    )
    from meeting_scribe.routes import admin as admin_mod

    app = FastAPI()
    app.include_router(admin_mod.router)
    return app


def test_get_settings_requires_admin(admin_routes_app) -> None:
    with TestClient(admin_routes_app, base_url="http://test") as client:
        assert client.get("/api/admin/settings").status_code == 403


def test_put_settings_requires_admin(admin_routes_app) -> None:
    with TestClient(admin_routes_app, base_url="http://test") as client:
        resp = client.put("/api/admin/settings", json={"timezone": "Asia/Tokyo"})
        assert resp.status_code == 403


def test_settings_accessible_when_admin(monkeypatch) -> None:
    from meeting_scribe.server_support import admin_guard

    monkeypatch.setattr(admin_guard, "_require_admin_response", lambda req: None)
    from meeting_scribe.routes import admin as admin_mod

    app = FastAPI()
    app.include_router(admin_mod.router)
    with TestClient(app, base_url="http://test") as client:
        assert client.get("/api/admin/settings").status_code == 200


def test_settings_get_advertises_studio_only_voice_mode(monkeypatch) -> None:
    """Studio is the only supported TTS voice mode - cloned per-speaker
    voices retired. The options list the settings panel renders from
    must never include "cloned" again."""
    from meeting_scribe.server_support import admin_guard

    monkeypatch.setattr(admin_guard, "_require_admin_response", lambda req: None)
    from meeting_scribe.routes import admin as admin_mod

    app = FastAPI()
    app.include_router(admin_mod.router)
    with TestClient(app, base_url="http://test") as client:
        resp = client.get("/api/admin/settings")
    assert resp.status_code == 200
    body = resp.json()
    assert body["tts_voice_mode"] == "studio"
    codes = {opt["code"] for opt in body["tts_voice_mode_options"]}
    assert codes == {"studio"}


def test_put_settings_rejects_cloned_tts_voice_mode(monkeypatch) -> None:
    """``cloned`` must be rejected outright, not silently coerced - a
    stale client should see a visible 400, not a false "saved" 200."""
    from meeting_scribe.server_support import admin_guard

    monkeypatch.setattr(admin_guard, "_require_admin_response", lambda req: None)
    from meeting_scribe.routes import admin as admin_mod

    app = FastAPI()
    app.include_router(admin_mod.router)
    with TestClient(app, base_url="http://test") as client:
        resp = client.put("/api/admin/settings", json={"tts_voice_mode": "cloned"})
    assert resp.status_code == 400


def test_public_appliance_info_open_and_returns_pin() -> None:
    """No auth required; returns the (public) appliance PIN + SSID."""
    from meeting_scribe.hotspot import captive_portal

    app = FastAPI()
    app.include_router(captive_portal.router)
    with TestClient(app, base_url="http://test") as client:
        resp = client.get("/api/public/appliance-info")
    assert resp.status_code == 200
    body = resp.json()
    assert "appliance_pin" in body
    assert "admin_ssid" in body


def test_public_appliance_info_allowlisted_in_hotspot_guard() -> None:
    """The endpoint must be exempt from the post-setup auth gate, else the
    repointed guest surfaces (QR/PIN) would 302 to /auth."""
    from meeting_scribe import middlewares

    src = inspect.getsource(middlewares.register_middlewares)
    assert "/api/public/appliance-info" in src
