"""Phase E - ``/api/admin/wan/...`` REST surface.

Validates admin gating, profile CRUD shape, PSK secrecy (never returned
in any response), per-iface status passthrough.

Scan / up / down / prefer-sta pass ``capability_gate`` before they touch
NetworkManager, and that gate answers from the host: with no /run/NetworkManager
the scan returns a 200 degraded envelope and every mutation returns 503. The
``admin_app`` fixture takes ``appliance_capabilities`` (tests/conftest.py) so
these tests pin the route contract instead of the machine they run on.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.testclient import TestClient

_VALID_UUID = "12345678-1234-4567-8901-123456789abc"
_VALID_UUID_2 = "abcdef01-2345-4789-89ab-cdef01234567"


def _build_app(monkeypatch, *, admin_ok: bool) -> FastAPI:
    """FastAPI app with admin_wan routes registered + admin gate stubbed.

    The stub goes on through monkeypatch so it is undone at teardown; a bare
    module assignment stays on the production module for every later test in
    the same worker.
    """
    from meeting_scribe.routes import admin_wan as admin_wan_mod

    if admin_ok:
        monkeypatch.setattr(admin_wan_mod, "_require_admin_response", lambda req: None)
    else:
        monkeypatch.setattr(
            admin_wan_mod,
            "_require_admin_response",
            lambda req: JSONResponse({"error": "admin required"}, status_code=403),
        )
    app = FastAPI()
    app.include_router(admin_wan_mod.router)
    return app


@pytest.fixture
def admin_app(tmp_path: Path, monkeypatch, appliance_capabilities):
    """Admin-OK app + per-test settings_store pinned to tmp_path, on a host
    posture where the NetworkManager capability is present and live."""
    import meeting_scribe.server_support.settings_store as store

    settings_path = tmp_path / "settings.json"
    monkeypatch.setattr(store, "SETTINGS_OVERRIDE_FILE", settings_path)
    monkeypatch.setattr(store, "_settings_cache", None)
    monkeypatch.setattr(store, "_settings_cache_mtime", 0.0)
    monkeypatch.setattr(store, "_legacy_migration_attempted", False)
    return _build_app(monkeypatch, admin_ok=True), store


# ─── Admin gating ─────────────────────────────────────────────


def test_all_routes_require_admin(monkeypatch) -> None:
    app = _build_app(monkeypatch, admin_ok=False)
    with TestClient(app, base_url="http://test") as client:
        for verb, path in (
            ("get", "/api/admin/wan/status"),
            ("get", "/api/admin/wan/profiles"),
            ("get", "/api/admin/wan/scan"),
            ("post", "/api/admin/wan/up"),
            ("post", "/api/admin/wan/down"),
            ("delete", f"/api/admin/wan/profiles/{_VALID_UUID}"),
            ("post", f"/api/admin/wan/profiles/{_VALID_UUID}/set-active"),
        ):
            fn = getattr(client, verb)
            resp = fn(path) if verb in ("get", "delete") else fn(path, json={})
            assert resp.status_code == 403, f"{verb.upper()} {path} not gated"


# ─── status / scan ────────────────────────────────────────────


def test_status_calls_wifi_wan(admin_app) -> None:
    app, _ = admin_app
    sample = {"wired": {"up": True}, "wifi": {"connectivity": "full"}}
    with (
        patch("meeting_scribe.wifi_wan.wan_status", new=AsyncMock(return_value=sample)),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.get("/api/admin/wan/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["wired"]["up"] is True
    assert body["wifi"]["connectivity"] == "full"


# Scan coverage (DFS filter, consolidated + raw views, ap_channel,
# creatable) lives in tests/test_admin_wan_scan_api.py (this file is at
# the size ceiling).


# ─── profiles CRUD ────────────────────────────────────────────


def test_profiles_create_returns_full_id_no_psk_field(admin_app) -> None:
    """The PSK plaintext must NEVER appear in any response."""
    app, store = admin_app
    with (
        patch("meeting_scribe.server_support.secrets.psk_ref_exists", lambda ref: True),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post(
            "/api/admin/wan/profiles",
            json={"ssid": "TestSSID", "psk_ref": "UPSTREAM_WIFI_PSK"},
        )
    assert resp.status_code == 201, resp.text
    profile = resp.json()["profile"]
    assert profile["ssid"] == "TestSSID"
    assert profile["psk_ref"] == "UPSTREAM_WIFI_PSK"
    assert "psk" not in profile  # never plaintext
    # Full id round-trips.
    assert len(profile["id"]) == 36
    # Persisted.
    assert store._find_wan_profile_by_id(profile["id"]) is not None


def test_profiles_create_rejects_invalid_ssid(admin_app) -> None:
    app, _ = admin_app
    with (
        patch("meeting_scribe.server_support.secrets.psk_ref_exists", lambda ref: True),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post(
            "/api/admin/wan/profiles",
            json={"ssid": "", "psk_ref": "UPSTREAM_WIFI_PSK"},
        )
    assert resp.status_code == 400
    assert "ssid" in resp.json()["error"]


def test_profiles_create_rejects_invalid_psk_ref(admin_app) -> None:
    app, _ = admin_app
    with (
        patch("meeting_scribe.server_support.secrets.psk_ref_exists", lambda ref: True),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post(
            "/api/admin/wan/profiles",
            json={"ssid": "Y", "psk_ref": "lower_case_invalid"},
        )
    assert resp.status_code == 400
    assert "psk_ref" in resp.json()["error"]


def test_profiles_create_validates_psk_ref_exists(admin_app) -> None:
    """422 when psk_ref looks syntactically valid but isn't in the age store."""
    app, _ = admin_app
    with (
        patch(
            "meeting_scribe.server_support.secrets.psk_ref_exists",
            lambda ref: False,
        ),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post(
            "/api/admin/wan/profiles",
            json={"ssid": "Y", "psk_ref": "GENUINE_LOOKING_PSK"},
        )
    assert resp.status_code == 422
    assert resp.json()["psk_ref"] == "GENUINE_LOOKING_PSK"


# ─── The path a real operator takes: type a Wi-Fi password ──────
#
# Regression: the add-network form historically demanded a pre-provisioned
# ``psk_ref`` (SCREAMING_SNAKE age-store key). An operator who typed an
# actual Wi-Fi password got a 400 "invalid psk_ref" - i.e. you could not
# add a normal WPA2 network from the UI at all. These tests exercise the
# only flow that matters end-to-end: SSID + plaintext passphrase → a
# usable, resolvable profile.


def test_profiles_create_with_plaintext_psk_stores_and_resolves(admin_app) -> None:
    """SSID + plaintext passphrase → 201, PSK stored under a generated ref,
    plaintext never echoed, and ``resolve_psk`` returns it (so ``wan_up``
    can actually associate)."""
    app, store = admin_app
    vault: dict[str, str] = {}
    with (
        patch(
            "meeting_scribe.server_support.secret_store.set_secret",
            lambda key, value: vault.__setitem__(key, value),
        ),
        patch(
            "meeting_scribe.server_support.secret_store.get_secret",
            lambda key: vault.get(key),
        ),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post(
            "/api/admin/wan/profiles",
            json={"ssid": "VenueGuest", "security": "wpa2-psk", "psk": "hunter2hunter2"},
        )
        assert resp.status_code == 201, resp.text
        profile = resp.json()["profile"]
        # Never echo the plaintext.
        assert "psk" not in profile
        ref = profile["psk_ref"]
        assert ref.startswith("WAN_PSK_"), ref
        # The passphrase was stored under that ref…
        assert vault[ref] == "hunter2hunter2"
        # …and resolves back through the same path wan_up uses.
        from meeting_scribe.server_support import secrets as _secrets

        assert _secrets.resolve_psk(ref) == "hunter2hunter2"
    assert store._find_wan_profile_by_id(profile["id"]) is not None


def test_profiles_create_rejects_too_short_psk(admin_app) -> None:
    app, _ = admin_app
    with TestClient(app, base_url="http://test") as client:
        resp = client.post(
            "/api/admin/wan/profiles",
            json={"ssid": "VenueGuest", "security": "wpa2-psk", "psk": "short"},
        )
    assert resp.status_code == 400
    assert "psk" in resp.json()["error"].lower()


def test_profiles_create_rejects_both_psk_and_psk_ref(admin_app) -> None:
    app, _ = admin_app
    with TestClient(app, base_url="http://test") as client:
        resp = client.post(
            "/api/admin/wan/profiles",
            json={
                "ssid": "VenueGuest",
                "security": "wpa2-psk",
                "psk": "hunter2hunter2",
                "psk_ref": "SOME_REF",
            },
        )
    assert resp.status_code == 400


def test_profiles_create_open_network_no_credentials(admin_app) -> None:
    """An OPEN network needs neither psk nor psk_ref."""
    app, _ = admin_app
    with TestClient(app, base_url="http://test") as client:
        resp = client.post(
            "/api/admin/wan/profiles",
            json={"ssid": "FreeWiFi", "security": "open"},
        )
    assert resp.status_code == 201, resp.text
    assert resp.json()["profile"]["security"] == "open"


# Same-network dedupe coverage for POST /api/admin/wan/profiles lives in
# tests/test_admin_wan_profiles_dedupe.py (this file is at the size ceiling).


def test_profiles_list_omits_psk_field_always(admin_app) -> None:
    """No PSK leakage even if settings.json was hand-edited with a `psk` key."""
    app, _store = admin_app
    profile = {
        "id": _VALID_UUID,
        "ssid": "TestSSID",
        "bssid": None,
        "psk_ref": "UPSTREAM_WIFI_PSK",
        "regdomain": None,
        "last_seen": None,
        # An attacker writes plaintext here; the public projection must omit it.
        "psk": "should-never-be-returned",
    }
    # Bypass the validator's strictness - write directly.
    from meeting_scribe.server_support.settings_store import (
        SETTINGS_WAN_PROFILES,
        _save_settings_override,
    )

    _save_settings_override({SETTINGS_WAN_PROFILES: [profile]})

    with TestClient(app, base_url="http://test") as client:
        resp = client.get("/api/admin/wan/profiles")
    assert resp.status_code == 200
    body_str = resp.text
    assert "should-never-be-returned" not in body_str


def test_profiles_delete_by_uuid(admin_app) -> None:
    app, store = admin_app
    store._save_wan_profile(
        {
            "id": _VALID_UUID,
            "ssid": "Y",
            "bssid": None,
            "psk_ref": "Y_PSK",
            "regdomain": None,
            "last_seen": None,
        }
    )
    with TestClient(app, base_url="http://test") as client:
        resp = client.delete(f"/api/admin/wan/profiles/{_VALID_UUID}")
    assert resp.status_code == 200
    assert resp.json()["deleted"] == _VALID_UUID
    assert store._find_wan_profile_by_id(_VALID_UUID) is None


def test_profiles_delete_unknown_404(admin_app) -> None:
    app, _ = admin_app
    with TestClient(app, base_url="http://test") as client:
        resp = client.delete(f"/api/admin/wan/profiles/{_VALID_UUID}")
    assert resp.status_code == 404


def test_profiles_delete_rejects_non_uuid(admin_app) -> None:
    app, _ = admin_app
    with TestClient(app, base_url="http://test") as client:
        resp = client.delete("/api/admin/wan/profiles/not-a-uuid")
    assert resp.status_code == 400


def test_set_active_round_trip(admin_app) -> None:
    app, store = admin_app
    store._save_wan_profile(
        {
            "id": _VALID_UUID,
            "ssid": "Y",
            "bssid": None,
            "psk_ref": "Y_PSK",
            "regdomain": None,
            "last_seen": None,
        }
    )
    with TestClient(app, base_url="http://test") as client:
        resp = client.post(f"/api/admin/wan/profiles/{_VALID_UUID}/set-active")
    assert resp.status_code == 200
    assert resp.json()["active_id"] == _VALID_UUID
    assert store._effective_wan_active_profile_id() == _VALID_UUID


def test_set_active_unknown_id_404(admin_app) -> None:
    app, _ = admin_app
    with TestClient(app, base_url="http://test") as client:
        resp = client.post(f"/api/admin/wan/profiles/{_VALID_UUID}/set-active")
    assert resp.status_code == 404


# ─── up / down ────────────────────────────────────────────────


def test_wan_up_calls_wifi_wan(admin_app) -> None:
    app, store = admin_app
    store._save_wan_profile(
        {
            "id": _VALID_UUID,
            "ssid": "Y",
            "bssid": None,
            "psk_ref": "Y_PSK",
            "regdomain": None,
            "last_seen": None,
        }
    )
    # Phase 3 wan_up signature: returns {retune, associated_bss}; takes
    # retune_ap + force_retune kwargs. The REST endpoint normalises the
    # response into the JSON body.
    fake_up = AsyncMock(return_value={"retune": None, "associated_bss": "aa:bb:cc:00:00:01"})
    with (
        patch("meeting_scribe.wifi_wan.wan_up", new=fake_up),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/wan/up", json={"id": _VALID_UUID})
    assert resp.status_code == 200
    body = resp.json()
    assert body["active_id"] == _VALID_UUID
    assert body["associated_bss"] == "aa:bb:cc:00:00:01"
    fake_up.assert_awaited_once_with(
        _VALID_UUID, retune_ap=True, force_retune=True, allow_weak_signal=False
    )


def test_wan_up_passes_retune_ap_and_force_flags(admin_app) -> None:
    """``--retune-ap=False`` and ``--force`` plumb through the REST body."""
    app, store = admin_app
    store._save_wan_profile(
        {
            "id": _VALID_UUID,
            "ssid": "Y",
            "bssid": None,
            "psk_ref": "Y_PSK",
            "regdomain": None,
            "last_seen": None,
        }
    )
    fake_up = AsyncMock(return_value={"retune": None, "associated_bss": "aa:bb:cc:00:00:01"})
    with (
        patch("meeting_scribe.wifi_wan.wan_up", new=fake_up),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post(
            "/api/admin/wan/up",
            json={"id": _VALID_UUID, "retune_ap": False, "force": True},
        )
    assert resp.status_code == 200
    fake_up.assert_awaited_once_with(
        _VALID_UUID, retune_ap=False, force_retune=True, allow_weak_signal=False
    )


def test_wan_up_guests_connected_returns_409(admin_app) -> None:
    """Retune would bounce guests → 409 with structured detail so the
    UI can render a confirm dialog naming the channel transition.
    """
    app, store = admin_app
    store._save_wan_profile(
        {
            "id": _VALID_UUID,
            "ssid": "Y",
            "bssid": None,
            "psk_ref": "Y_PSK",
            "regdomain": None,
            "last_seen": None,
        }
    )
    from meeting_scribe.wifi_wan import WanUpError

    async def _refuse(*args, **kwargs):
        raise WanUpError(
            "guests_connected",
            clients=3,
            target_channel=44,
            target_band="a",
            current_channel=36,
        )

    with (
        patch("meeting_scribe.wifi_wan.wan_up", new=_refuse),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/wan/up", json={"id": _VALID_UUID})
    assert resp.status_code == 409
    body = resp.json()
    assert body.get("error_code") == "guests_connected"
    assert body.get("clients") == 3
    assert body.get("target_channel") == 44
    assert body.get("current_channel") == 36


def test_wan_up_ssid_not_visible_returns_422(admin_app) -> None:
    app, store = admin_app
    store._save_wan_profile(
        {
            "id": _VALID_UUID,
            "ssid": "Y",
            "bssid": None,
            "psk_ref": "Y_PSK",
            "regdomain": None,
            "last_seen": None,
        }
    )
    from meeting_scribe.wifi_wan import WanUpError

    async def _missing(*args, **kwargs):
        raise WanUpError("ssid_not_visible", scanned=5)

    with (
        patch("meeting_scribe.wifi_wan.wan_up", new=_missing),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/wan/up", json={"id": _VALID_UUID})
    assert resp.status_code == 422
    assert resp.json().get("error_code") == "ssid_not_visible"


def test_wan_up_bss_drift_returns_422(admin_app) -> None:
    app, store = admin_app
    store._save_wan_profile(
        {
            "id": _VALID_UUID,
            "ssid": "Y",
            "bssid": None,
            "psk_ref": "Y_PSK",
            "regdomain": None,
            "last_seen": None,
        }
    )
    from meeting_scribe.wifi_wan import WanUpError

    async def _drift(*args, **kwargs):
        raise WanUpError(
            "bss_drift",
            expected_bssid="aa:00:00:00:00:01",
            expected_channel=44,
            actual_bssid="aa:00:00:00:00:02",
            actual_channel=6,
        )

    with (
        patch("meeting_scribe.wifi_wan.wan_up", new=_drift),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/wan/up", json={"id": _VALID_UUID})
    assert resp.status_code == 422
    body = resp.json()
    assert body.get("error_code") == "bss_drift"
    assert body.get("actual_bssid") == "aa:00:00:00:00:02"


def test_wan_status_exposes_ap_channel_and_station_count(admin_app) -> None:
    """Phase 3 - the UI gets live AP channel + station count without a
    second round-trip. ``wan_status`` sources these from
    ``wifi.runtime_ap_channel`` / ``runtime_ap_station_count``.
    """
    app, _ = admin_app
    sample = {
        "wired": {"up": True},
        "wifi": {"connectivity": "full"},
        "ap": {"iface": "wlP9s9", "channel": 44, "station_count": 2},
    }
    with (
        patch("meeting_scribe.wifi_wan.wan_status", new=AsyncMock(return_value=sample)),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.get("/api/admin/wan/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["ap"]["channel"] == 44
    assert body["ap"]["station_count"] == 2


def test_wan_up_rejects_invalid_id(admin_app) -> None:
    app, _ = admin_app
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/wan/up", json={"id": "not-a-uuid"})
    assert resp.status_code == 400


def test_wan_up_translates_psk_decrypt_error_to_422(admin_app) -> None:
    app, _ = admin_app
    from meeting_scribe.server_support.secrets import SecretDecryptError

    async def _fail(*args, **kwargs) -> None:
        raise SecretDecryptError("decrypt failed in test")

    with (
        patch("meeting_scribe.wifi_wan.wan_up", new=_fail),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/wan/up", json={"id": _VALID_UUID})
    assert resp.status_code == 422
    # Don't leak the underlying exception text.
    assert "decrypt failed in test" not in resp.text


def test_wan_down_calls_wifi_wan(admin_app) -> None:
    app, _ = admin_app
    fake_down = AsyncMock()
    with (
        patch("meeting_scribe.wifi_wan.wan_down", new=fake_down),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/wan/down")
    assert resp.status_code == 200
    fake_down.assert_awaited_once()


# ─── Band preference ─────────────────────────────────────────


def test_profiles_create_accepts_band(admin_app) -> None:
    app, store = admin_app
    with (
        patch("meeting_scribe.server_support.secrets.psk_ref_exists", lambda ref: True),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post(
            "/api/admin/wan/profiles",
            json={"ssid": "TestSSID", "psk_ref": "UPSTREAM_WIFI_PSK", "band": "a"},
        )
    assert resp.status_code == 201, resp.text
    profile = resp.json()["profile"]
    assert profile["band"] == "a"
    persisted = store._load_wan_profiles()[0]
    assert persisted["band"] == "a"


def test_profiles_create_default_band_is_auto(admin_app) -> None:
    app, _store = admin_app
    with (
        patch("meeting_scribe.server_support.secrets.psk_ref_exists", lambda ref: True),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post(
            "/api/admin/wan/profiles",
            json={"ssid": "TestSSID", "psk_ref": "UPSTREAM_WIFI_PSK"},
        )
    assert resp.status_code == 201
    assert resp.json()["profile"]["band"] == "auto"


def test_profiles_create_rejects_invalid_band(admin_app) -> None:
    app, _ = admin_app
    with (
        patch("meeting_scribe.server_support.secrets.psk_ref_exists", lambda ref: True),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post(
            "/api/admin/wan/profiles",
            json={"ssid": "Y", "psk_ref": "X_PSK", "band": "garbage"},
        )
    assert resp.status_code == 400
    assert "band" in resp.json()["error"]


# ─── Open networks via REST ───────────────────────────────────


def test_profiles_create_open_network_with_flag(admin_app) -> None:
    """``open: true`` lets the operator create an OPEN profile without a psk_ref."""
    app, store = admin_app
    with TestClient(app, base_url="http://test") as client:
        resp = client.post(
            "/api/admin/wan/profiles",
            json={"ssid": "DellEfficiency_Guest", "open": True},
        )
    assert resp.status_code == 201, resp.text
    profile = resp.json()["profile"]
    assert profile["psk_ref"] is None
    assert profile["ssid"] == "DellEfficiency_Guest"
    assert store._load_wan_profiles()[0]["psk_ref"] is None


def test_profiles_create_rejects_open_with_psk_ref(admin_app) -> None:
    app, _ = admin_app
    with TestClient(app, base_url="http://test") as client:
        resp = client.post(
            "/api/admin/wan/profiles",
            json={
                "ssid": "Foo",
                "open": True,
                "psk_ref": "Y_PSK",
            },
        )
    assert resp.status_code == 400
    assert "open" in resp.json()["error"]


def test_profiles_create_rejects_neither_open_nor_psk_ref(admin_app) -> None:
    app, _ = admin_app
    with TestClient(app, base_url="http://test") as client:
        resp = client.post(
            "/api/admin/wan/profiles",
            json={"ssid": "Foo"},
        )
    assert resp.status_code == 400
    err = resp.json()["error"]
    assert "security" in err or "psk_ref" in err or "open" in err


# ─── Phase 2 security enum ─────────────────────────────────────


def test_profiles_create_with_explicit_security_open(admin_app) -> None:
    """Canonical Phase-2 body - ``security: "open"`` - succeeds and the
    persisted profile carries the enum field."""
    app, store = admin_app
    with TestClient(app, base_url="http://test") as client:
        resp = client.post(
            "/api/admin/wan/profiles",
            json={"ssid": "GuestNet", "security": "open"},
        )
    assert resp.status_code == 201, resp.text
    profile = resp.json()["profile"]
    assert profile["security"] == "open"
    assert profile["psk_ref"] is None
    saved = store._load_wan_profiles()[0]
    assert saved["security"] == "open"
    # Dual-write: legacy ``open`` field present too.
    assert saved["open"] is True


def test_profiles_create_with_explicit_security_wpa2_psk(admin_app, monkeypatch) -> None:
    app, _store = admin_app
    # Bypass the age-store dry-decrypt check via monkeypatch (scoped
    # to this test only - no leakage into the secrets test suite).
    from meeting_scribe.server_support import secrets

    monkeypatch.setattr(secrets, "psk_ref_exists", lambda ref: True)
    with TestClient(app, base_url="http://test") as client:
        resp = client.post(
            "/api/admin/wan/profiles",
            json={
                "ssid": "HomeNet",
                "security": "wpa2-psk",
                "psk_ref": "HOME_PSK",
            },
        )
    assert resp.status_code == 201, resp.text
    profile = resp.json()["profile"]
    assert profile["security"] == "wpa2-psk"
    assert profile["psk_ref"] == "HOME_PSK"


@pytest.mark.parametrize("security", ["owe", "wpa3-sae"])
def test_profiles_create_rejects_deferred_security_with_422(admin_app, security: str) -> None:
    """OWE and wpa3-sae are recognised in scans but not create-able in
    Phase 2 (deferred to Phase 5 so the dual-write rollback contract
    stays faithful)."""
    app, _ = admin_app
    with TestClient(app, base_url="http://test") as client:
        resp = client.post(
            "/api/admin/wan/profiles",
            json={"ssid": "FutureNet", "security": security},
        )
    assert resp.status_code == 422, resp.text
    body = resp.json()
    assert body.get("error_code") == "deferred_to_phase_5"
    assert body.get("security") == security


def test_profiles_create_rejects_wpa_eap_with_422(admin_app) -> None:
    """WPA-Enterprise - no EAP credential model in v1."""
    app, _ = admin_app
    with TestClient(app, base_url="http://test") as client:
        resp = client.post(
            "/api/admin/wan/profiles",
            json={"ssid": "CorpWiFi", "security": "wpa-eap"},
        )
    assert resp.status_code == 422, resp.text
    assert resp.json().get("error_code") == "not_supported_v1"


def test_profiles_create_rejects_unknown_security(admin_app) -> None:
    """``unknown`` is a scan-time fallback, never a valid create input."""
    app, _ = admin_app
    with TestClient(app, base_url="http://test") as client:
        resp = client.post(
            "/api/admin/wan/profiles",
            json={"ssid": "Net", "security": "unknown"},
        )
    assert resp.status_code == 422


def test_profiles_create_rejects_garbage_security_with_400(admin_app) -> None:
    """A garbage enum value is a 400 shape error, not a 422 policy
    deferral. Distinct contract for the UI."""
    app, _ = admin_app
    with TestClient(app, base_url="http://test") as client:
        resp = client.post(
            "/api/admin/wan/profiles",
            json={"ssid": "Net", "security": "wpa42-quantum"},
        )
    assert resp.status_code == 400
    assert "security" in resp.json()["error"]


# ─── prefer-STA endpoint ──────────────────────────────────────


def test_prefer_sta_requires_admin(monkeypatch) -> None:
    app = _build_app(monkeypatch, admin_ok=False)
    with TestClient(app, base_url="http://test") as client:
        assert client.post("/api/admin/wan/prefer-sta", json={"enable": True}).status_code == 403


def test_prefer_sta_calls_apply_and_returns_state(monkeypatch, appliance_capabilities) -> None:
    """POST /prefer-sta calls wifi_wan.apply_prefer_sta and echoes its state."""
    app = _build_app(monkeypatch, admin_ok=True)

    captured = {}

    async def _fake_apply(enable):
        captured["enable"] = enable
        return {
            "prefer_sta": enable,
            "sta_metric": 50,
            "applied": True,
            "default_route": "wlan_sta",
        }

    import meeting_scribe.wifi_wan as ww

    monkeypatch.setattr(ww, "apply_prefer_sta", _fake_apply)

    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/wan/prefer-sta", json={"enable": True})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["prefer_sta"] is True
    assert body["sta_metric"] == 50
    assert captured["enable"] is True


def test_prefer_sta_rejects_missing_enable(monkeypatch, appliance_capabilities) -> None:
    app = _build_app(monkeypatch, admin_ok=True)
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/wan/prefer-sta", json={})
    assert resp.status_code == 400


def test_wan_up_off_channel_maps_409(admin_app) -> None:
    """uplink_not_co_channel => 409 with channel detail (auto is co-channel-only)."""
    app, _store = admin_app
    from meeting_scribe.wifi_wan import WanUpError

    with (
        patch(
            "meeting_scribe.wifi_wan.wan_up",
            AsyncMock(
                side_effect=WanUpError(
                    "uplink_not_co_channel", current_channel=36, target_channel=48
                )
            ),
        ),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/wan/up", json={"id": _VALID_UUID})
    assert resp.status_code == 409, resp.text
    body = resp.json()
    assert body.get("error_code") == "uplink_not_co_channel"
    assert body.get("current_channel") == 36
    assert body.get("target_channel") == 48


def test_wan_up_too_weak_maps_422(admin_app) -> None:
    """uplink_too_weak => 422 with the signal detail."""
    app, _store = admin_app
    from meeting_scribe.wifi_wan import WanUpError

    with (
        patch(
            "meeting_scribe.wifi_wan.wan_up",
            AsyncMock(side_effect=WanUpError("uplink_too_weak", floor_dbm=-75.0, best_dbm=-90.0)),
        ),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post(
            "/api/admin/wan/up", json={"id": _VALID_UUID, "allow_weak_signal": False}
        )
    assert resp.status_code == 422, resp.text
    assert resp.json().get("error_code") == "uplink_too_weak"


def test_wan_up_dfs_only_maps_409(admin_app) -> None:
    """uplink_dfs_only => 409 with a human error message + channel detail."""
    app, _store = admin_app
    from meeting_scribe.wifi_wan import WanUpError

    err = WanUpError("uplink_dfs_only", current_channel=36, target_channel=52)
    with (
        patch("meeting_scribe.wifi_wan.wan_up", AsyncMock(side_effect=err)),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/wan/up", json={"id": _VALID_UUID})
    assert resp.status_code == 409, resp.text
    body = resp.json()
    assert body.get("error_code") == "uplink_dfs_only"
    # The human message (body["error"]) is what the UI surfaces.
    assert "DFS" in body.get("error", "")
    assert (body.get("current_channel"), body.get("target_channel")) == (36, 52)
