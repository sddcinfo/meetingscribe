"""``/api/float/config`` + ``/api/admin/float/config`` REST surface.

Validates:

* ``GET`` is public and returns the effective config (defaults when
  nothing is persisted).
* ``PUT`` is admin-gated (403 when the guard refuses).
* A valid ``PUT`` persists and a subsequent ``GET`` reflects it.
* Validation: unknown keys, out-of-range values, and bad types are
  rejected with 400; ``x``/``y`` accept ``null`` (auto) but reject junk.
* ``effective_float_config`` bounds-checks hand-edited settings back to
  the per-key default rather than leaking an out-of-range value.

Persistence is redirected to a tmp settings.json so the suite never
touches a real ~/.config file.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.testclient import TestClient

from meeting_scribe.server_support import float_config as float_cfg_mod
from meeting_scribe.server_support import settings_store


@pytest.fixture
def tmp_settings(tmp_path, monkeypatch):
    """Redirect settings persistence to a tmp file + reset the cache."""
    target = tmp_path / "settings.json"
    monkeypatch.setattr(settings_store, "SETTINGS_OVERRIDE_FILE", target)
    settings_store._reset_for_tests()
    monkeypatch.setattr(settings_store, "SETTINGS_OVERRIDE_FILE", target)
    yield target
    settings_store._reset_for_tests()


def _build_app(*, admin_ok: bool) -> FastAPI:
    from meeting_scribe.routes import float_config as route_mod

    if admin_ok:
        route_mod._require_admin_response = lambda req: None
    else:
        route_mod._require_admin_response = lambda req: JSONResponse(
            {"error": "forbidden"}, status_code=403
        )
    app = FastAPI()
    app.include_router(route_mod.router)
    return app


def test_get_returns_defaults(tmp_settings) -> None:
    app = _build_app(admin_ok=True)
    with TestClient(app, base_url="http://test") as client:
        resp = client.get("/api/float/config")
        assert resp.status_code == 200
        body = resp.json()
        assert body["float_opacity"] == 0.92
        assert body["float_panes"] == "both"
        assert body["float_transparent"] is True
        assert body["float_show_chrome"] is False
        assert body["float_x"] is None
        assert body["float_y"] is None
        # Portrait default (tall, narrow caption column).
        assert body["float_width"] == 360
        assert body["float_height"] == 680


def test_put_requires_admin(tmp_settings) -> None:
    app = _build_app(admin_ok=False)
    with TestClient(app, base_url="http://test") as client:
        resp = client.put("/api/admin/float/config", json={"float_opacity": 0.5})
        assert resp.status_code == 403
    # Nothing persisted.
    assert not tmp_settings.exists() or "float_opacity" not in tmp_settings.read_text()


def test_put_persists_and_get_reflects(tmp_settings) -> None:
    app = _build_app(admin_ok=True)
    with TestClient(app, base_url="http://test") as client:
        put = client.put(
            "/api/admin/float/config",
            json={
                "float_opacity": 0.5,
                "float_panes": "translation",
                "float_show_chrome": True,
                "float_x": 120,
                "float_y": 0,
            },
        )
        assert put.status_code == 200
        echoed = put.json()
        assert echoed["float_opacity"] == 0.5
        assert echoed["float_panes"] == "translation"
        assert echoed["float_show_chrome"] is True
        assert echoed["float_x"] == 120

        got = client.get("/api/float/config").json()
        assert got["float_opacity"] == 0.5
        assert got["float_panes"] == "translation"
        assert got["float_x"] == 120
        # Untouched keys keep their defaults.
        assert got["float_font_scale"] == 1.0


def test_put_rejects_unknown_key(tmp_settings) -> None:
    app = _build_app(admin_ok=True)
    with TestClient(app, base_url="http://test") as client:
        resp = client.put("/api/admin/float/config", json={"float_bogus": 1})
        assert resp.status_code == 400
        assert "unknown" in resp.json()["error"].lower()


@pytest.mark.parametrize(
    "payload",
    [
        {"float_opacity": 5},  # > 1.0
        {"float_opacity": 0},  # < 0.1
        {"float_panes": "sideways"},  # not in enum
        {"float_font_scale": 9},  # > 2.5
        {"float_width": 10},  # < 200
        {"float_height": 99999},  # > 2160
        {"float_always_on_top": "yes"},  # not a bool
        {"float_x": "left"},  # not int|null
        {},  # empty body
    ],
)
def test_put_rejects_bad_values(tmp_settings, payload) -> None:
    app = _build_app(admin_ok=True)
    with TestClient(app, base_url="http://test") as client:
        resp = client.put("/api/admin/float/config", json=payload)
        assert resp.status_code == 400


def test_put_accepts_null_coordinates(tmp_settings) -> None:
    app = _build_app(admin_ok=True)
    with TestClient(app, base_url="http://test") as client:
        # Seed a coordinate, then clear it back to auto with null.
        client.put("/api/admin/float/config", json={"float_x": 200})
        assert client.get("/api/float/config").json()["float_x"] == 200
        resp = client.put("/api/admin/float/config", json={"float_x": None})
        assert resp.status_code == 200
        assert resp.json()["float_x"] is None


def test_non_object_body_rejected(tmp_settings) -> None:
    app = _build_app(admin_ok=True)
    with TestClient(app, base_url="http://test") as client:
        resp = client.put("/api/admin/float/config", json=[1, 2, 3])
        assert resp.status_code == 400


def test_effective_config_clamps_hand_edited_garbage(tmp_settings) -> None:
    """A hand-edited / legacy settings.json with an out-of-range value
    must not leak it: the reader falls back to the per-key default."""
    settings_store._save_settings_override(
        {
            "float_opacity": 42,  # nonsense
            "float_panes": "diagonal",  # nonsense
            "float_font_scale": 1.5,  # valid, should survive
        }
    )
    cfg = float_cfg_mod.effective_float_config()
    assert cfg["float_opacity"] == 0.92  # default, garbage rejected
    assert cfg["float_panes"] == "both"  # default, garbage rejected
    assert cfg["float_font_scale"] == 1.5  # valid override survives


def test_styling_keys_roundtrip_and_validate(tmp_settings) -> None:
    """The new colors/fonts/readability keys persist and bounds-check."""
    app = _build_app(admin_ok=True)
    with TestClient(app, base_url="http://test") as client:
        ok = {
            "float_text_color": "#ffcc00",
            "float_font_family": "serif",
            "float_font_weight": 700,
            "float_line_height": 1.5,
            "float_text_align": "center",
            "float_outline": True,
            "float_outline_width": 2.5,
            "float_bg_mode": "per_line",
            "float_bg_opacity": 0.4,
            "float_shadow_strength": 2.0,
        }
        resp = client.put("/api/admin/float/config", json=ok)
        assert resp.status_code == 200, resp.text
        got = client.get("/api/float/config").json()
        for k, v in ok.items():
            assert got[k] == v

        # Out-of-range / wrong-enum / non-hex are rejected (400).
        for bad in (
            {"float_text_color": "red"},  # not hex
            {"float_font_family": "comic-sans"},  # not in allow-list
            {"float_font_weight": 550},  # not a 100-step
            {"float_bg_mode": "blur"},  # bad enum
            {"float_shadow_strength": 9},  # over max
            {"float_outline_width": -1},  # under min
        ):
            assert client.put("/api/admin/float/config", json=bad).status_code == 400, bad

    # Hand-edited garbage clamps back to the default on read.
    settings_store._save_settings_override({"float_bg_opacity": 5, "float_text_color": "nope"})
    cfg = float_cfg_mod.effective_float_config()
    assert cfg["float_bg_opacity"] == 0.55
    assert cfg["float_text_color"] == "#ffffff"


def test_writing_mode_defaults_to_auto_and_validates(tmp_settings) -> None:
    """float_writing_mode defaults to 'auto', accepts the three enum
    values, and rejects anything else (and clamps hand-edited garbage)."""
    app = _build_app(admin_ok=True)
    with TestClient(app, base_url="http://test") as client:
        assert client.get("/api/float/config").json()["float_writing_mode"] == "auto"

        for good in ("horizontal", "vertical", "auto"):
            r = client.put("/api/admin/float/config", json={"float_writing_mode": good})
            assert r.status_code == 200, r.text
            assert r.json()["float_writing_mode"] == good

        for bad in ("sideways", "vertical-lr", "", 1, True):
            assert (
                client.put("/api/admin/float/config", json={"float_writing_mode": bad}).status_code
                == 400
            ), bad

    # Hand-edited garbage clamps back to the default on read.
    settings_store._save_settings_override({"float_writing_mode": "diagonal"})
    assert float_cfg_mod.effective_float_config()["float_writing_mode"] == "auto"


def test_ja_font_defaults_to_gothic_and_validates(tmp_settings) -> None:
    """float_ja_font defaults to 'gothic', accepts gothic|mincho, rejects else."""
    app = _build_app(admin_ok=True)
    with TestClient(app, base_url="http://test") as client:
        assert client.get("/api/float/config").json()["float_ja_font"] == "gothic"
        for good in ("mincho", "gothic"):
            r = client.put("/api/admin/float/config", json={"float_ja_font": good})
            assert r.status_code == 200, r.text
            assert r.json()["float_ja_font"] == good
        for bad in ("serif", "noto", "", 1):
            assert (
                client.put("/api/admin/float/config", json={"float_ja_font": bad}).status_code
                == 400
            ), bad
    settings_store._save_settings_override({"float_ja_font": "comic"})
    assert float_cfg_mod.effective_float_config()["float_ja_font"] == "gothic"


def test_dropped_electron_routes_are_gone(tmp_settings) -> None:
    """The Electron Float-app delivery was dropped (Document PiP only), so the
    app-zip download and cert-fingerprint endpoints no longer exist."""
    app = _build_app(admin_ok=True)
    with TestClient(app, base_url="http://test") as client:
        assert client.get("/api/float/app.zip").status_code == 404
        assert client.get("/api/float/fingerprint").status_code == 404
