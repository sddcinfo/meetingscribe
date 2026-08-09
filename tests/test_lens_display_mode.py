"""Lens display mode (both / en / ja): the server-side core + admin endpoint.

Covers:

* the ``glasses_lens_display_mode`` settings getter + default;
* ``set_lens_display_mode``: validates the mode, validates a single-language
  choice against the active meeting pair, persists, and broadcasts the
  ``lens_display_mode_changed`` control frame (a broadcast failure is not fatal);
* the dedicated ``POST /api/admin/audio/glasses/display-mode`` endpoint: returns
  the applied mode, is admin-gated, rejects bad input, and does NOT reconcile
  audio routing (a display-only change must not fail on an audio error);
* ``_glasses_status_payload`` surfacing ``lens_display_mode``.

Settings persistence and the broadcast fan-out are mocked so no real settings
file / websocket IO happens.
"""

from __future__ import annotations

import types
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.testclient import TestClient

# ── settings getter ─────────────────────────────────────────────────────────


def test_effective_glasses_lens_display_mode_default_and_values(monkeypatch) -> None:
    from meeting_scribe.server_support import settings_store

    monkeypatch.setattr(settings_store, "_load_settings_override", lambda: {})
    assert settings_store._effective_glasses_lens_display_mode() == "both"

    monkeypatch.setattr(
        settings_store, "_load_settings_override", lambda: {"glasses_lens_display_mode": "ja"}
    )
    assert settings_store._effective_glasses_lens_display_mode() == "ja"

    # An unrecognized persisted value falls back to the "both" default.
    monkeypatch.setattr(
        settings_store, "_load_settings_override", lambda: {"glasses_lens_display_mode": "xx"}
    )
    assert settings_store._effective_glasses_lens_display_mode() == "both"


# ── set_lens_display_mode core ───────────────────────────────────────────────


async def test_set_lens_display_mode_persists_and_broadcasts(monkeypatch) -> None:
    from meeting_scribe import glasses_display
    from meeting_scribe.runtime import state
    from meeting_scribe.server_support import broadcast as broadcast_mod

    saved: dict[str, Any] = {}
    sent: list[dict] = []

    async def fake_broadcast(data: dict) -> None:
        sent.append(data)

    monkeypatch.setattr(glasses_display, "_save_settings_override", lambda u: saved.update(u))
    monkeypatch.setattr(broadcast_mod, "_broadcast_json", fake_broadcast)
    monkeypatch.setattr(state, "current_meeting", None)

    applied = await glasses_display.set_lens_display_mode("en")

    assert applied == "en"
    assert saved == {"glasses_lens_display_mode": "en"}
    assert sent == [{"type": "lens_display_mode_changed", "mode": "en"}]


async def test_set_lens_display_mode_rejects_invalid_mode(monkeypatch) -> None:
    from meeting_scribe import glasses_display

    persisted: list = []
    monkeypatch.setattr(glasses_display, "_save_settings_override", lambda u: persisted.append(u))

    with pytest.raises(ValueError):
        await glasses_display.set_lens_display_mode("fr")
    assert persisted == []  # rejected before any write


async def test_set_lens_display_mode_validates_single_language_against_pair(monkeypatch) -> None:
    from meeting_scribe import glasses_display
    from meeting_scribe.runtime import state

    persisted: list = []
    monkeypatch.setattr(glasses_display, "_save_settings_override", lambda u: persisted.append(u))
    monkeypatch.setattr(state, "current_meeting", types.SimpleNamespace(language_pair=["en", "zh"]))

    # "ja" is not in the en/zh pair: reject, never persist.
    with pytest.raises(ValueError):
        await glasses_display.set_lens_display_mode("ja")
    assert persisted == []


async def test_set_lens_display_mode_accepts_language_in_pair(monkeypatch) -> None:
    from meeting_scribe import glasses_display
    from meeting_scribe.runtime import state
    from meeting_scribe.server_support import broadcast as broadcast_mod

    saved: dict[str, Any] = {}
    monkeypatch.setattr(glasses_display, "_save_settings_override", lambda u: saved.update(u))
    monkeypatch.setattr(broadcast_mod, "_broadcast_json", AsyncMock())
    monkeypatch.setattr(state, "current_meeting", types.SimpleNamespace(language_pair=["ja", "en"]))

    applied = await glasses_display.set_lens_display_mode("ja")
    assert applied == "ja"
    assert saved == {"glasses_lens_display_mode": "ja"}


async def test_set_lens_display_mode_allows_single_language_when_no_meeting(monkeypatch) -> None:
    from meeting_scribe import glasses_display
    from meeting_scribe.runtime import state
    from meeting_scribe.server_support import broadcast as broadcast_mod

    saved: dict[str, Any] = {}
    monkeypatch.setattr(glasses_display, "_save_settings_override", lambda u: saved.update(u))
    monkeypatch.setattr(broadcast_mod, "_broadcast_json", AsyncMock())
    monkeypatch.setattr(state, "current_meeting", None)

    # No active meeting: no pair to validate against, so the choice persists and
    # self-heals for whatever meeting starts next.
    applied = await glasses_display.set_lens_display_mode("ja")
    assert applied == "ja"
    assert saved == {"glasses_lens_display_mode": "ja"}


async def test_set_lens_display_mode_broadcast_failure_is_not_fatal(monkeypatch) -> None:
    from meeting_scribe import glasses_display
    from meeting_scribe.runtime import state
    from meeting_scribe.server_support import broadcast as broadcast_mod

    saved: dict[str, Any] = {}

    async def boom(_data: dict) -> None:
        raise RuntimeError("ws fan-out down")

    monkeypatch.setattr(glasses_display, "_save_settings_override", lambda u: saved.update(u))
    monkeypatch.setattr(broadcast_mod, "_broadcast_json", boom)
    monkeypatch.setattr(state, "current_meeting", None)

    # The persisted setting + meeting_meta snapshot are the source of truth, so a
    # broadcast hiccup must not raise: the change still returns and persists.
    applied = await glasses_display.set_lens_display_mode("both")
    assert applied == "both"
    assert saved == {"glasses_lens_display_mode": "both"}


# ── POST /api/admin/audio/glasses/display-mode ───────────────────────────────


def _build_app(*, admin_ok: bool = True) -> FastAPI:
    from meeting_scribe.routes import admin_audio as admin_audio_mod

    if admin_ok:
        admin_audio_mod._require_admin_response = lambda req: None
    else:
        admin_audio_mod._require_admin_response = lambda req: JSONResponse(
            {"error": "admin required"}, status_code=403
        )
    app = FastAPI()
    app.include_router(admin_audio_mod.router)
    return app


def test_display_mode_endpoint_requires_admin() -> None:
    app = _build_app(admin_ok=False)
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/audio/glasses/display-mode", json={"mode": "en"})
    assert resp.status_code == 403


def test_display_mode_endpoint_returns_applied_mode() -> None:
    saved: dict[str, Any] = {}
    app = _build_app(admin_ok=True)
    with (
        patch("meeting_scribe.glasses_display._save_settings_override", saved.update),
        patch(
            "meeting_scribe.server_support.broadcast._broadcast_json",
            new=AsyncMock(),
        ),
        patch("meeting_scribe.runtime.state.current_meeting", None),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/audio/glasses/display-mode", json={"mode": "en"})

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"mode": "en"}
    assert saved == {"glasses_lens_display_mode": "en"}


def test_display_mode_endpoint_does_not_reconcile_audio() -> None:
    """A display-only change must never route through audio reconcile / unit
    restart, so an unrelated audio-routing failure can't fail it."""
    reconcile = AsyncMock()
    ensure_display = AsyncMock()
    app = _build_app(admin_ok=True)
    with (
        patch("meeting_scribe.glasses_display._save_settings_override", lambda _u: None),
        patch(
            "meeting_scribe.server_support.broadcast._broadcast_json",
            new=AsyncMock(),
        ),
        patch("meeting_scribe.runtime.state.current_meeting", None),
        patch("meeting_scribe.audio.audio_routing.reconcile_audio_routing", reconcile),
        patch("meeting_scribe.glasses_display.ensure_glasses_display_registered", ensure_display),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/audio/glasses/display-mode", json={"mode": "ja"})

    assert resp.status_code == 200
    reconcile.assert_not_awaited()
    ensure_display.assert_not_awaited()


def test_display_mode_endpoint_rejects_invalid_mode() -> None:
    app = _build_app(admin_ok=True)
    with (
        patch("meeting_scribe.runtime.state.current_meeting", None),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/audio/glasses/display-mode", json={"mode": "fr"})
    assert resp.status_code == 400


def test_display_mode_endpoint_rejects_missing_mode() -> None:
    app = _build_app(admin_ok=True)
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/audio/glasses/display-mode", json={})
    assert resp.status_code == 400


def test_display_mode_endpoint_rejects_non_string_mode() -> None:
    app = _build_app(admin_ok=True)
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/audio/glasses/display-mode", json={"mode": 3})
    assert resp.status_code == 400


def test_display_mode_endpoint_validates_against_pair() -> None:
    app = _build_app(admin_ok=True)
    with (
        patch(
            "meeting_scribe.runtime.state.current_meeting",
            types.SimpleNamespace(language_pair=["en", "zh"]),
        ),
        patch("meeting_scribe.glasses_display._save_settings_override", lambda _u: None),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/audio/glasses/display-mode", json={"mode": "ja"})
    assert resp.status_code == 400


# ── POST /api/admin/audio/glasses/display-mode/cycle ─────────────────────────
#
# Atomic server-side read-compute-write: a glasses button dispatcher never
# has to read the current mode and write the next one across two requests.


def test_display_mode_cycle_endpoint_requires_admin() -> None:
    app = _build_app(admin_ok=False)
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/audio/glasses/display-mode/cycle", json={})
    assert resp.status_code == 403


def test_display_mode_cycle_advances_both_to_en_to_ja_and_wraps() -> None:
    app = _build_app(admin_ok=True)
    settings: dict[str, Any] = {"glasses_lens_display_mode": "both"}

    def fake_save(overrides: dict[str, Any]) -> None:
        settings.update(overrides)

    with (
        patch("meeting_scribe.glasses_display._save_settings_override", fake_save),
        patch(
            "meeting_scribe.server_support.settings_store._load_settings_override",
            lambda: dict(settings),
        ),
        patch("meeting_scribe.server_support.broadcast._broadcast_json", new=AsyncMock()),
        patch("meeting_scribe.runtime.state.current_meeting", None),
        TestClient(app, base_url="http://test") as client,
    ):
        first = client.post("/api/admin/audio/glasses/display-mode/cycle", json={})
        second = client.post("/api/admin/audio/glasses/display-mode/cycle", json={})
        third = client.post("/api/admin/audio/glasses/display-mode/cycle", json={})

    assert first.json() == {"mode": "en"}
    assert second.json() == {"mode": "ja"}
    assert third.json() == {"mode": "both"}
    assert settings["glasses_lens_display_mode"] == "both"


def test_display_mode_cycle_skips_mode_invalid_for_meeting_pair() -> None:
    """Starting at "en" with a meeting pair that excludes "ja", the next
    candidate "ja" is rejected by set_lens_display_mode's own pair check;
    the cycle skips it and lands on "both" (always valid) instead."""
    app = _build_app(admin_ok=True)
    settings: dict[str, Any] = {"glasses_lens_display_mode": "en"}

    def fake_save(overrides: dict[str, Any]) -> None:
        settings.update(overrides)

    with (
        patch("meeting_scribe.glasses_display._save_settings_override", fake_save),
        patch(
            "meeting_scribe.server_support.settings_store._load_settings_override",
            lambda: dict(settings),
        ),
        patch("meeting_scribe.server_support.broadcast._broadcast_json", new=AsyncMock()),
        patch(
            "meeting_scribe.runtime.state.current_meeting",
            types.SimpleNamespace(language_pair=["en", "zh"]),
        ),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/audio/glasses/display-mode/cycle", json={})

    assert resp.status_code == 200
    assert resp.json() == {"mode": "both"}
    assert settings["glasses_lens_display_mode"] == "both"


def test_display_mode_cycle_does_not_reconcile_audio() -> None:
    """A display-only change must never route through audio reconcile / unit
    restart, so an unrelated audio-routing failure can't fail it."""
    reconcile = AsyncMock()
    ensure_display = AsyncMock()
    app = _build_app(admin_ok=True)
    with (
        patch("meeting_scribe.glasses_display._save_settings_override", lambda _u: None),
        patch(
            "meeting_scribe.server_support.settings_store._load_settings_override",
            return_value={"glasses_lens_display_mode": "both"},
        ),
        patch("meeting_scribe.server_support.broadcast._broadcast_json", new=AsyncMock()),
        patch("meeting_scribe.runtime.state.current_meeting", None),
        patch("meeting_scribe.audio.audio_routing.reconcile_audio_routing", reconcile),
        patch("meeting_scribe.glasses_display.ensure_glasses_display_registered", ensure_display),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/audio/glasses/display-mode/cycle", json={})

    assert resp.status_code == 200
    reconcile.assert_not_awaited()
    ensure_display.assert_not_awaited()


# ── cycle_lens_display_mode core ──────────────────────────────────────────────


async def test_cycle_lens_display_mode_defaults_from_unset_settings(monkeypatch) -> None:
    """No persisted mode reads as "both" (the settings-store default), so
    the first cycle from a fresh install advances to "en"."""
    from meeting_scribe import glasses_display
    from meeting_scribe.runtime import state
    from meeting_scribe.server_support import broadcast as broadcast_mod
    from meeting_scribe.server_support import settings_store

    monkeypatch.setattr(glasses_display, "_save_settings_override", lambda _u: None)
    monkeypatch.setattr(broadcast_mod, "_broadcast_json", AsyncMock())
    monkeypatch.setattr(settings_store, "_load_settings_override", lambda: {})
    monkeypatch.setattr(state, "current_meeting", None)

    assert await glasses_display.cycle_lens_display_mode() == "en"


# ── _glasses_status_payload surfaces the mode ────────────────────────────────


def test_glasses_status_payload_includes_lens_display_mode() -> None:
    import asyncio

    from meeting_scribe.routes.admin_audio_helpers import _glasses_status_payload

    with (
        patch(
            "meeting_scribe.routes.admin_audio_helpers._load_settings_override",
            return_value={"glasses_lens_display_mode": "ja"},
        ),
        patch(
            "meeting_scribe.glasses_display._resolve_glasses_mac",
            return_value=None,
        ),
        patch(
            "meeting_scribe.cli.install_service._systemctl_user",
            return_value=(3, "inactive", ""),
        ),
    ):
        payload = asyncio.run(_glasses_status_payload())

    assert payload["lens_display_mode"] == "ja"
