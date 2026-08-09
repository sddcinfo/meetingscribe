"""Same-network dedupe on ``POST /api/admin/wan/profiles``.

Split out of test_admin_wan_api.py (that file sits at the size
ceiling). Re-submitting an (ssid, security) that is already saved must
update the existing profile in place - the UI's "Add & Connect" is
retried after every failed join, and each retry used to append another
duplicate profile for the same network.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient


def _build_app() -> FastAPI:
    from meeting_scribe.routes import admin_wan as admin_wan_mod

    admin_wan_mod._require_admin_response = lambda req: None
    app = FastAPI()
    app.include_router(admin_wan_mod.router)
    return app


@pytest.fixture
def admin_app(tmp_path: Path, monkeypatch):
    """Admin-OK app + per-test settings_store pinned to tmp_path."""
    import meeting_scribe.server_support.settings_store as store

    settings_path = tmp_path / "settings.json"
    monkeypatch.setattr(store, "SETTINGS_OVERRIDE_FILE", settings_path)
    monkeypatch.setattr(store, "_settings_cache", None)
    monkeypatch.setattr(store, "_settings_cache_mtime", 0.0)
    monkeypatch.setattr(store, "_legacy_migration_attempted", False)
    return _build_app(), store


def test_profiles_create_dedupes_same_network(admin_app) -> None:
    """Second POST of the same (ssid, security) → 200 {existing: true},
    same id, fields updated in place, and still exactly one profile."""
    app, store = admin_app
    vault: dict[str, str] = {}
    with (
        patch(
            "meeting_scribe.server_support.secret_store.set_secret",
            lambda key, value: vault.__setitem__(key, value),
        ),
        TestClient(app, base_url="http://test") as client,
    ):
        first = client.post(
            "/api/admin/wan/profiles",
            json={"ssid": "VenueGuest", "security": "wpa2-psk", "psk": "hunter2hunter2"},
        )
        assert first.status_code == 201, first.text
        pid = first.json()["profile"]["id"]
        ref = first.json()["profile"]["psk_ref"]
        second = client.post(
            "/api/admin/wan/profiles",
            json={
                "ssid": "VenueGuest",
                "security": "wpa2-psk",
                "psk": "rotated-pass-99",
                "band": "bg",
            },
        )
        assert second.status_code == 200, second.text
        body = second.json()
        assert body["existing"] is True
        assert body["profile"]["id"] == pid
        assert body["profile"]["band"] == "bg"
        # The generated ref is reused; the secret rotates in place so the
        # store doesn't accumulate orphan WAN_PSK_* keys.
        assert body["profile"]["psk_ref"] == ref
        assert vault[ref] == "rotated-pass-99"
    assert len(store._find_wan_profiles_by_ssid("VenueGuest")) == 1


def test_profiles_create_same_ssid_different_security_not_deduped(admin_app) -> None:
    """An open and a wpa2-psk profile for one SSID are distinct networks
    (e.g. during a security rotation) - both are kept."""
    app, store = admin_app
    vault: dict[str, str] = {}
    with (
        patch(
            "meeting_scribe.server_support.secret_store.set_secret",
            lambda key, value: vault.__setitem__(key, value),
        ),
        TestClient(app, base_url="http://test") as client,
    ):
        r1 = client.post("/api/admin/wan/profiles", json={"ssid": "Dual", "security": "open"})
        r2 = client.post(
            "/api/admin/wan/profiles",
            json={"ssid": "Dual", "security": "wpa2-psk", "psk": "hunter2hunter2"},
        )
    assert r1.status_code == 201, r1.text
    assert r2.status_code == 201, r2.text
    assert len(store._find_wan_profiles_by_ssid("Dual")) == 2


def test_profiles_create_open_dedupe_keeps_existing_id_and_stamps(admin_app) -> None:
    """Open-network dedupe path: the saved channel/last_seen stamps and
    the sticky weak-signal opt-in survive a re-add (the update must not
    wipe fields the join path stamped onto the profile)."""
    app, store = admin_app
    with TestClient(app, base_url="http://test") as client:
        first = client.post(
            "/api/admin/wan/profiles",
            json={"ssid": "DellEfficiency_Guest", "security": "open"},
        )
        assert first.status_code == 201, first.text
        pid = first.json()["profile"]["id"]
        # Simulate what a successful wan_up stamps onto the profile.
        prof = store._find_wan_profile_by_id(pid)
        prof["channel"] = 11
        prof["last_seen"] = "2026-07-02T00:00:00+00:00"
        prof["allow_weak_signal"] = True
        store._save_wan_profile(prof)

        second = client.post(
            "/api/admin/wan/profiles",
            json={"ssid": "DellEfficiency_Guest", "security": "open"},
        )
        assert second.status_code == 200, second.text
        body = second.json()["profile"]
        assert body["id"] == pid
        assert body["channel"] == 11
        assert body["allow_weak_signal"] is True
