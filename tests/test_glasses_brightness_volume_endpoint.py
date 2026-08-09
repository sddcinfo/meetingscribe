"""Glasses lens brightness/volume (0-100): the server-side core + admin endpoints.

Mirrors tests/test_glasses_admin_endpoint.py's shape for the two simpler
0-100 integer controls (no meeting-pair validation, no enum):

* ``set_glasses_brightness``/``set_glasses_volume``: validate, persist,
  broadcast (a broadcast failure is not fatal);
* the dedicated ``POST /api/admin/audio/glasses/brightness`` and
  ``.../volume`` endpoints (routes/admin_audio_glasses_controls.py): admin-
  gated, reject non-int/bool/out-of-range input with a 400, return the
  applied value, and do NOT reconcile audio routing;
* ``_glasses_status_payload`` surfacing ``lens_brightness``/``lens_volume``
  (default 50, write-only device state with no read-back).

Settings persistence and the broadcast fan-out are mocked so no real
settings file / websocket IO happens.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.testclient import TestClient

# ── set_glasses_brightness / set_glasses_volume core ────────────────────


async def test_set_glasses_brightness_persists_and_broadcasts(monkeypatch) -> None:
    from meeting_scribe import glasses_display
    from meeting_scribe.server_support import broadcast as broadcast_mod

    saved: dict[str, Any] = {}
    sent: list[dict] = []

    async def fake_broadcast(data: dict) -> None:
        sent.append(data)

    monkeypatch.setattr(glasses_display, "_save_settings_override", lambda u: saved.update(u))
    monkeypatch.setattr(broadcast_mod, "_broadcast_json", fake_broadcast)

    applied = await glasses_display.set_glasses_brightness(75)

    assert applied == 75
    assert saved == {"glasses_lens_brightness": 75}
    assert sent == [{"type": "glasses_brightness_changed", "brightness": 75}]


async def test_set_glasses_volume_persists_and_broadcasts(monkeypatch) -> None:
    from meeting_scribe import glasses_display
    from meeting_scribe.server_support import broadcast as broadcast_mod

    saved: dict[str, Any] = {}
    sent: list[dict] = []

    async def fake_broadcast(data: dict) -> None:
        sent.append(data)

    monkeypatch.setattr(glasses_display, "_save_settings_override", lambda u: saved.update(u))
    monkeypatch.setattr(broadcast_mod, "_broadcast_json", fake_broadcast)

    applied = await glasses_display.set_glasses_volume(10)

    assert applied == 10
    assert saved == {"glasses_lens_volume": 10}
    assert sent == [{"type": "glasses_volume_changed", "volume": 10}]


@pytest.mark.parametrize("bad", [-1, 101, "50", 50.0, True, False, None])
async def test_set_glasses_brightness_rejects_invalid_level(monkeypatch, bad) -> None:
    from meeting_scribe import glasses_display

    persisted: list = []
    monkeypatch.setattr(glasses_display, "_save_settings_override", lambda u: persisted.append(u))

    with pytest.raises(ValueError):
        await glasses_display.set_glasses_brightness(bad)
    assert persisted == []  # rejected before any write


@pytest.mark.parametrize("bad", [-1, 101, "50", 50.0, True, False, None])
async def test_set_glasses_volume_rejects_invalid_level(monkeypatch, bad) -> None:
    from meeting_scribe import glasses_display

    persisted: list = []
    monkeypatch.setattr(glasses_display, "_save_settings_override", lambda u: persisted.append(u))

    with pytest.raises(ValueError):
        await glasses_display.set_glasses_volume(bad)
    assert persisted == []


async def test_set_glasses_brightness_accepts_the_boundary_values(monkeypatch) -> None:
    from meeting_scribe import glasses_display
    from meeting_scribe.server_support import broadcast as broadcast_mod

    monkeypatch.setattr(glasses_display, "_save_settings_override", lambda _u: None)
    monkeypatch.setattr(broadcast_mod, "_broadcast_json", AsyncMock())

    assert await glasses_display.set_glasses_brightness(0) == 0
    assert await glasses_display.set_glasses_brightness(100) == 100


async def test_set_glasses_brightness_broadcast_failure_is_not_fatal(monkeypatch) -> None:
    from meeting_scribe import glasses_display
    from meeting_scribe.server_support import broadcast as broadcast_mod

    saved: dict[str, Any] = {}

    async def boom(_data: dict) -> None:
        raise RuntimeError("ws fan-out down")

    monkeypatch.setattr(glasses_display, "_save_settings_override", lambda u: saved.update(u))
    monkeypatch.setattr(broadcast_mod, "_broadcast_json", boom)

    # The persisted setting is the source of truth, so a broadcast hiccup
    # must not raise: the change still returns and persists.
    applied = await glasses_display.set_glasses_brightness(50)
    assert applied == 50
    assert saved == {"glasses_lens_brightness": 50}


# ── POST /api/admin/audio/glasses/brightness & /volume ──────────────────


def _build_app(*, admin_ok: bool = True) -> FastAPI:
    from meeting_scribe.routes import admin_audio_glasses_controls as mod

    if admin_ok:
        mod._require_admin_response = lambda req: None
    else:
        mod._require_admin_response = lambda req: JSONResponse(
            {"error": "admin required"}, status_code=403
        )
    app = FastAPI()
    app.include_router(mod.router)
    return app


def test_brightness_endpoint_requires_admin() -> None:
    app = _build_app(admin_ok=False)
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/audio/glasses/brightness", json={"level": 50})
    assert resp.status_code == 403


def test_volume_endpoint_requires_admin() -> None:
    app = _build_app(admin_ok=False)
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/audio/glasses/volume", json={"level": 50})
    assert resp.status_code == 403


def test_brightness_endpoint_returns_applied_level() -> None:
    saved: dict[str, Any] = {}
    app = _build_app(admin_ok=True)
    with (
        patch("meeting_scribe.glasses_display._save_settings_override", saved.update),
        patch("meeting_scribe.server_support.broadcast._broadcast_json", new=AsyncMock()),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/audio/glasses/brightness", json={"level": 80})

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"brightness": 80}
    assert saved == {"glasses_lens_brightness": 80}


def test_volume_endpoint_returns_applied_level() -> None:
    saved: dict[str, Any] = {}
    app = _build_app(admin_ok=True)
    with (
        patch("meeting_scribe.glasses_display._save_settings_override", saved.update),
        patch("meeting_scribe.server_support.broadcast._broadcast_json", new=AsyncMock()),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/audio/glasses/volume", json={"level": 5})

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"volume": 5}
    assert saved == {"glasses_lens_volume": 5}


def test_brightness_endpoint_does_not_reconcile_audio() -> None:
    """A control-only change must never route through audio reconcile / unit
    restart, so an unrelated audio-routing failure can't fail it."""
    reconcile = AsyncMock()
    ensure_display = AsyncMock()
    app = _build_app(admin_ok=True)
    with (
        patch("meeting_scribe.glasses_display._save_settings_override", lambda _u: None),
        patch("meeting_scribe.server_support.broadcast._broadcast_json", new=AsyncMock()),
        patch("meeting_scribe.audio.audio_routing.reconcile_audio_routing", reconcile),
        patch("meeting_scribe.glasses_display.ensure_glasses_display_registered", ensure_display),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/audio/glasses/brightness", json={"level": 33})

    assert resp.status_code == 200
    reconcile.assert_not_awaited()
    ensure_display.assert_not_awaited()


def test_brightness_endpoint_rejects_out_of_range() -> None:
    app = _build_app(admin_ok=True)
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/audio/glasses/brightness", json={"level": 101})
    assert resp.status_code == 400


def test_volume_endpoint_rejects_negative() -> None:
    app = _build_app(admin_ok=True)
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/audio/glasses/volume", json={"level": -1})
    assert resp.status_code == 400


def test_brightness_endpoint_rejects_missing_level() -> None:
    app = _build_app(admin_ok=True)
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/audio/glasses/brightness", json={})
    assert resp.status_code == 400


def test_brightness_endpoint_rejects_non_int_level() -> None:
    app = _build_app(admin_ok=True)
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/audio/glasses/brightness", json={"level": "80"})
    assert resp.status_code == 400


def test_brightness_endpoint_rejects_bool_level() -> None:
    """A JSON boolean is a Python int subtype: reject it explicitly rather
    than silently coercing True/False to 1/0."""
    app = _build_app(admin_ok=True)
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/audio/glasses/brightness", json={"level": True})
    assert resp.status_code == 400


def test_brightness_endpoint_rejects_invalid_json() -> None:
    app = _build_app(admin_ok=True)
    with TestClient(app, base_url="http://test") as client:
        resp = client.post(
            "/api/admin/audio/glasses/brightness",
            content=b"not json",
            headers={"content-type": "application/json"},
        )
    assert resp.status_code == 400


# ── adjust_glasses_brightness / adjust_glasses_volume core ──────────────


async def test_adjust_glasses_brightness_steps_up_and_persists(monkeypatch) -> None:
    from meeting_scribe import glasses_display
    from meeting_scribe.server_support import broadcast as broadcast_mod
    from meeting_scribe.server_support import settings_store

    saved: dict[str, Any] = {}
    monkeypatch.setattr(glasses_display, "_save_settings_override", lambda u: saved.update(u))
    monkeypatch.setattr(broadcast_mod, "_broadcast_json", AsyncMock())
    monkeypatch.setattr(
        settings_store, "_load_settings_override", lambda: {"glasses_lens_brightness": 30}
    )

    applied = await glasses_display.adjust_glasses_brightness("up")

    assert applied == 40
    assert saved == {"glasses_lens_brightness": 40}


async def test_adjust_glasses_volume_steps_down_and_clamps_at_zero(monkeypatch) -> None:
    from meeting_scribe import glasses_display
    from meeting_scribe.server_support import broadcast as broadcast_mod
    from meeting_scribe.server_support import settings_store

    saved: dict[str, Any] = {}
    monkeypatch.setattr(glasses_display, "_save_settings_override", lambda u: saved.update(u))
    monkeypatch.setattr(broadcast_mod, "_broadcast_json", AsyncMock())
    monkeypatch.setattr(
        settings_store, "_load_settings_override", lambda: {"glasses_lens_volume": 5}
    )

    applied = await glasses_display.adjust_glasses_volume("down")

    assert applied == 0
    assert saved == {"glasses_lens_volume": 0}


async def test_adjust_glasses_brightness_defaults_from_unset_settings(monkeypatch) -> None:
    from meeting_scribe import glasses_display
    from meeting_scribe.server_support import broadcast as broadcast_mod
    from meeting_scribe.server_support import settings_store

    saved: dict[str, Any] = {}
    monkeypatch.setattr(glasses_display, "_save_settings_override", lambda u: saved.update(u))
    monkeypatch.setattr(broadcast_mod, "_broadcast_json", AsyncMock())
    monkeypatch.setattr(settings_store, "_load_settings_override", lambda: {})

    assert await glasses_display.adjust_glasses_brightness("down") == 40
    assert saved == {"glasses_lens_brightness": 40}


async def test_adjust_glasses_brightness_rejects_invalid_direction(monkeypatch) -> None:
    from meeting_scribe import glasses_display

    persisted: list = []
    monkeypatch.setattr(glasses_display, "_save_settings_override", lambda u: persisted.append(u))

    with pytest.raises(ValueError):
        await glasses_display.adjust_glasses_brightness("sideways")
    assert persisted == []


# ── POST /api/admin/audio/glasses/brightness/adjust & /volume/adjust ────
#
# Atomic server-side read-compute-write: a glasses button dispatcher never
# has to read the current level and write the nudged one across two
# requests.


def test_brightness_adjust_endpoint_requires_admin() -> None:
    app = _build_app(admin_ok=False)
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/audio/glasses/brightness/adjust", json={"direction": "up"})
    assert resp.status_code == 403


def test_volume_adjust_endpoint_requires_admin() -> None:
    app = _build_app(admin_ok=False)
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/audio/glasses/volume/adjust", json={"direction": "up"})
    assert resp.status_code == 403


def test_brightness_adjust_up_steps_from_default_level() -> None:
    saved: dict[str, Any] = {}
    app = _build_app(admin_ok=True)
    with (
        patch("meeting_scribe.glasses_display._save_settings_override", saved.update),
        patch(
            "meeting_scribe.server_support.settings_store._load_settings_override",
            return_value={},
        ),
        patch("meeting_scribe.server_support.broadcast._broadcast_json", new=AsyncMock()),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/audio/glasses/brightness/adjust", json={"direction": "up"})

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"level": 60}
    assert saved == {"glasses_lens_brightness": 60}


def test_brightness_adjust_down_steps_from_default_level() -> None:
    saved: dict[str, Any] = {}
    app = _build_app(admin_ok=True)
    with (
        patch("meeting_scribe.glasses_display._save_settings_override", saved.update),
        patch(
            "meeting_scribe.server_support.settings_store._load_settings_override",
            return_value={},
        ),
        patch("meeting_scribe.server_support.broadcast._broadcast_json", new=AsyncMock()),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/audio/glasses/brightness/adjust", json={"direction": "down"})

    assert resp.status_code == 200
    assert resp.json() == {"level": 40}
    assert saved == {"glasses_lens_brightness": 40}


def test_brightness_adjust_clamps_at_the_ceiling() -> None:
    saved: dict[str, Any] = {}
    app = _build_app(admin_ok=True)
    with (
        patch("meeting_scribe.glasses_display._save_settings_override", saved.update),
        patch(
            "meeting_scribe.server_support.settings_store._load_settings_override",
            return_value={"glasses_lens_brightness": 95},
        ),
        patch("meeting_scribe.server_support.broadcast._broadcast_json", new=AsyncMock()),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/audio/glasses/brightness/adjust", json={"direction": "up"})

    assert resp.json() == {"level": 100}
    assert saved == {"glasses_lens_brightness": 100}


def test_brightness_adjust_is_idempotent_once_at_the_ceiling() -> None:
    """A repeated "up" once already at 100 stays at 100 - the clamp makes
    the endpoint idempotent at the boundary."""
    saved: dict[str, Any] = {}
    app = _build_app(admin_ok=True)
    with (
        patch("meeting_scribe.glasses_display._save_settings_override", saved.update),
        patch(
            "meeting_scribe.server_support.settings_store._load_settings_override",
            return_value={"glasses_lens_brightness": 100},
        ),
        patch("meeting_scribe.server_support.broadcast._broadcast_json", new=AsyncMock()),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/audio/glasses/brightness/adjust", json={"direction": "up"})

    assert resp.json() == {"level": 100}
    assert saved == {"glasses_lens_brightness": 100}


def test_brightness_adjust_clamps_at_the_floor() -> None:
    saved: dict[str, Any] = {}
    app = _build_app(admin_ok=True)
    with (
        patch("meeting_scribe.glasses_display._save_settings_override", saved.update),
        patch(
            "meeting_scribe.server_support.settings_store._load_settings_override",
            return_value={"glasses_lens_brightness": 5},
        ),
        patch("meeting_scribe.server_support.broadcast._broadcast_json", new=AsyncMock()),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/audio/glasses/brightness/adjust", json={"direction": "down"})

    assert resp.json() == {"level": 0}
    assert saved == {"glasses_lens_brightness": 0}


def test_brightness_adjust_is_idempotent_once_at_the_floor() -> None:
    saved: dict[str, Any] = {}
    app = _build_app(admin_ok=True)
    with (
        patch("meeting_scribe.glasses_display._save_settings_override", saved.update),
        patch(
            "meeting_scribe.server_support.settings_store._load_settings_override",
            return_value={"glasses_lens_brightness": 0},
        ),
        patch("meeting_scribe.server_support.broadcast._broadcast_json", new=AsyncMock()),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/audio/glasses/brightness/adjust", json={"direction": "down"})

    assert resp.json() == {"level": 0}
    assert saved == {"glasses_lens_brightness": 0}


def test_volume_adjust_up_steps_and_clamps_at_the_ceiling() -> None:
    saved: dict[str, Any] = {}
    app = _build_app(admin_ok=True)
    with (
        patch("meeting_scribe.glasses_display._save_settings_override", saved.update),
        patch(
            "meeting_scribe.server_support.settings_store._load_settings_override",
            return_value={"glasses_lens_volume": 95},
        ),
        patch("meeting_scribe.server_support.broadcast._broadcast_json", new=AsyncMock()),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/audio/glasses/volume/adjust", json={"direction": "up"})

    assert resp.json() == {"level": 100}
    assert saved == {"glasses_lens_volume": 100}


def test_volume_adjust_down_steps_and_clamps_at_the_floor() -> None:
    saved: dict[str, Any] = {}
    app = _build_app(admin_ok=True)
    with (
        patch("meeting_scribe.glasses_display._save_settings_override", saved.update),
        patch(
            "meeting_scribe.server_support.settings_store._load_settings_override",
            return_value={"glasses_lens_volume": 5},
        ),
        patch("meeting_scribe.server_support.broadcast._broadcast_json", new=AsyncMock()),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/audio/glasses/volume/adjust", json={"direction": "down"})

    assert resp.json() == {"level": 0}
    assert saved == {"glasses_lens_volume": 0}


def test_volume_adjust_rejects_invalid_direction() -> None:
    app = _build_app(admin_ok=True)
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/audio/glasses/volume/adjust", json={"direction": "sideways"})
    assert resp.status_code == 400


def test_brightness_adjust_rejects_missing_direction() -> None:
    app = _build_app(admin_ok=True)
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/audio/glasses/brightness/adjust", json={})
    assert resp.status_code == 400


def test_brightness_adjust_rejects_invalid_json() -> None:
    app = _build_app(admin_ok=True)
    with TestClient(app, base_url="http://test") as client:
        resp = client.post(
            "/api/admin/audio/glasses/brightness/adjust",
            content=b"not json",
            headers={"content-type": "application/json"},
        )
    assert resp.status_code == 400


def test_brightness_adjust_does_not_reconcile_audio() -> None:
    """A control-only change must never route through audio reconcile / unit
    restart, so an unrelated audio-routing failure can't fail it."""
    reconcile = AsyncMock()
    ensure_display = AsyncMock()
    app = _build_app(admin_ok=True)
    with (
        patch("meeting_scribe.glasses_display._save_settings_override", lambda _u: None),
        patch(
            "meeting_scribe.server_support.settings_store._load_settings_override",
            return_value={},
        ),
        patch("meeting_scribe.server_support.broadcast._broadcast_json", new=AsyncMock()),
        patch("meeting_scribe.audio.audio_routing.reconcile_audio_routing", reconcile),
        patch("meeting_scribe.glasses_display.ensure_glasses_display_registered", ensure_display),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/audio/glasses/brightness/adjust", json={"direction": "up"})

    assert resp.status_code == 200
    reconcile.assert_not_awaited()
    ensure_display.assert_not_awaited()


# ── _glasses_status_payload surfaces lens_brightness / lens_volume ──────


def test_glasses_status_payload_defaults_lens_brightness_and_volume_to_50() -> None:
    import asyncio

    from meeting_scribe.routes.admin_audio_helpers import _glasses_status_payload

    with (
        patch(
            "meeting_scribe.routes.admin_audio_helpers._load_settings_override",
            return_value={},
        ),
        patch("meeting_scribe.glasses_display._resolve_glasses_mac", return_value=None),
        patch(
            "meeting_scribe.cli.install_service._systemctl_user",
            return_value=(3, "inactive", ""),
        ),
    ):
        payload = asyncio.run(_glasses_status_payload())

    assert payload["lens_brightness"] == 50
    assert payload["lens_volume"] == 50


def test_glasses_status_payload_surfaces_persisted_lens_brightness_and_volume() -> None:
    import asyncio

    from meeting_scribe.routes.admin_audio_helpers import _glasses_status_payload

    with (
        patch(
            "meeting_scribe.routes.admin_audio_helpers._load_settings_override",
            return_value={"glasses_lens_brightness": 20, "glasses_lens_volume": 90},
        ),
        patch("meeting_scribe.glasses_display._resolve_glasses_mac", return_value=None),
        patch(
            "meeting_scribe.cli.install_service._systemctl_user",
            return_value=(3, "inactive", ""),
        ),
    ):
        payload = asyncio.run(_glasses_status_payload())

    assert payload["lens_brightness"] == 20
    assert payload["lens_volume"] == 90


def test_glasses_status_payload_falls_back_to_50_on_out_of_range_persisted_value() -> None:
    import asyncio

    from meeting_scribe.routes.admin_audio_helpers import _glasses_status_payload

    with (
        patch(
            "meeting_scribe.routes.admin_audio_helpers._load_settings_override",
            return_value={"glasses_lens_brightness": 500, "glasses_lens_volume": "loud"},
        ),
        patch("meeting_scribe.glasses_display._resolve_glasses_mac", return_value=None),
        patch(
            "meeting_scribe.cli.install_service._systemctl_user",
            return_value=(3, "inactive", ""),
        ),
    ):
        payload = asyncio.run(_glasses_status_payload())

    assert payload["lens_brightness"] == 50
    assert payload["lens_volume"] == 50
