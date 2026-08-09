"""Presentation-mode setting: the ``glasses_display`` core, the admin SET
endpoint, and the ``presentation_mode_changed`` broadcast event.

Mirrors ``tests/test_glasses_brightness_volume_endpoint.py``'s shape: the
canonical persist+broadcast core lives in ``glasses_display.py`` and the
endpoint (``routes/admin_audio_glasses_controls.py``) is a thin admin-gated
wrapper around it. Presentation mode differs from every sibling control in
one way: it's a pure explicit SET (never a toggle, never a read-then-write of
the boolean), so the tests here also cover the monotonic version counter and
the module-level ``asyncio.Lock`` that serializes two opposing concurrent
SETs.

Settings persistence and the broadcast fan-out are mocked so no real
settings file / websocket IO happens.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.testclient import TestClient

# ── glasses_display.set_presentation_mode core ──────────────────────────


async def test_effective_presentation_mode_defaults_false() -> None:
    from meeting_scribe import glasses_display

    with patch.object(glasses_display, "_load_settings_override", return_value={}):
        assert glasses_display._effective_presentation_mode() is False


async def test_effective_presentation_version_defaults_zero() -> None:
    from meeting_scribe import glasses_display

    with patch.object(glasses_display, "_load_settings_override", return_value={}):
        assert glasses_display._effective_presentation_version() == 0


async def test_set_presentation_mode_persists_and_broadcasts(monkeypatch) -> None:
    from meeting_scribe import glasses_display
    from meeting_scribe.server_support import broadcast as broadcast_mod

    saved: dict[str, Any] = {}
    sent: list[dict] = []

    async def fake_broadcast(data: dict) -> None:
        sent.append(data)

    monkeypatch.setattr(glasses_display, "_load_settings_override", lambda: {})
    monkeypatch.setattr(glasses_display, "_save_settings_override", lambda u: saved.update(u))
    monkeypatch.setattr(broadcast_mod, "_broadcast_json", fake_broadcast)

    result = await glasses_display.set_presentation_mode(True)

    assert result == {"presentation_mode": True, "version": 1}
    assert saved == {"presentation_mode": True, "presentation_version": 1}
    assert sent == [
        {
            "type": "presentation_mode_changed",
            "presentation_mode": True,
            "version": 1,
            "meeting_id": None,
        }
    ]


async def test_set_presentation_mode_broadcast_carries_live_meeting_id(monkeypatch) -> None:
    from meeting_scribe import glasses_display
    from meeting_scribe.runtime import state
    from meeting_scribe.server_support import broadcast as broadcast_mod

    sent: list[dict] = []

    async def fake_broadcast(data: dict) -> None:
        sent.append(data)

    monkeypatch.setattr(glasses_display, "_load_settings_override", lambda: {})
    monkeypatch.setattr(glasses_display, "_save_settings_override", lambda u: None)
    monkeypatch.setattr(broadcast_mod, "_broadcast_json", fake_broadcast)
    monkeypatch.setattr(
        state, "current_meeting", SimpleNamespace(meeting_id="mtg-live"), raising=False
    )

    await glasses_display.set_presentation_mode(False)

    assert sent[0]["meeting_id"] == "mtg-live"
    assert sent[0]["presentation_mode"] is False


async def test_set_presentation_mode_broadcast_failure_is_not_fatal(monkeypatch) -> None:
    from meeting_scribe import glasses_display
    from meeting_scribe.server_support import broadcast as broadcast_mod

    saved: dict[str, Any] = {}

    async def boom(_data: dict) -> None:
        raise RuntimeError("ws fan-out down")

    monkeypatch.setattr(glasses_display, "_load_settings_override", lambda: {})
    monkeypatch.setattr(glasses_display, "_save_settings_override", lambda u: saved.update(u))
    monkeypatch.setattr(broadcast_mod, "_broadcast_json", boom)

    # The persisted setting is the source of truth, so a broadcast hiccup
    # must not raise: the change still returns and persists.
    result = await glasses_display.set_presentation_mode(True)
    assert result == {"presentation_mode": True, "version": 1}
    assert saved == {"presentation_mode": True, "presentation_version": 1}


async def test_set_presentation_mode_value_idempotent_version_monotonic(monkeypatch) -> None:
    from meeting_scribe import glasses_display
    from meeting_scribe.server_support import broadcast as broadcast_mod

    settings: dict[str, Any] = {}
    monkeypatch.setattr(glasses_display, "_load_settings_override", lambda: dict(settings))
    monkeypatch.setattr(glasses_display, "_save_settings_override", settings.update)
    monkeypatch.setattr(broadcast_mod, "_broadcast_json", AsyncMock())

    first = await glasses_display.set_presentation_mode(True)
    second = await glasses_display.set_presentation_mode(True)

    assert first == {"presentation_mode": True, "version": 1}
    assert second == {"presentation_mode": True, "version": 2}  # same value, higher version


async def test_concurrent_opposing_core_calls_serialize_without_interleaving(monkeypatch) -> None:
    """Direct test of the module-level lock, independent of the HTTP layer.

    The broadcast spy asserts the persisted state matches the frame it is
    broadcasting AT THE MOMENT it fires (still inside the lock). If the lock
    let the two calls interleave, the second caller's save could land between
    the first caller's save and its broadcast, and this assertion would catch
    it.
    """
    from meeting_scribe import glasses_display
    from meeting_scribe.server_support import broadcast as broadcast_mod

    settings: dict[str, Any] = {}

    async def fake_broadcast(data: dict) -> None:
        assert settings["presentation_mode"] == data["presentation_mode"]
        assert settings["presentation_version"] == data["version"]

    monkeypatch.setattr(glasses_display, "_load_settings_override", lambda: dict(settings))
    monkeypatch.setattr(glasses_display, "_save_settings_override", settings.update)
    monkeypatch.setattr(broadcast_mod, "_broadcast_json", fake_broadcast)

    result_true, result_false = await asyncio.gather(
        glasses_display.set_presentation_mode(True),
        glasses_display.set_presentation_mode(False),
    )

    versions = {result_true["version"], result_false["version"]}
    assert len(versions) == 2
    assert sorted(versions) == [1, 2]


# ── POST /api/admin/audio/glasses/presentation ───────────────────────────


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


@pytest.fixture(autouse=True)
def _restore_admin_guard():
    from meeting_scribe.routes import admin_audio_glasses_controls as mod

    saved = mod._require_admin_response
    yield
    mod._require_admin_response = saved


def test_presentation_endpoint_requires_admin() -> None:
    app = _build_app(admin_ok=False)
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/audio/glasses/presentation", json={"enabled": True})
    assert resp.status_code == 403


def test_presentation_endpoint_sets_true_persists_broadcasts_and_returns_version() -> None:
    saved: dict[str, Any] = {}
    sent: list[dict] = []

    async def fake_broadcast(data: dict) -> None:
        sent.append(data)

    app = _build_app(admin_ok=True)
    with (
        patch("meeting_scribe.glasses_display._load_settings_override", return_value={}),
        patch("meeting_scribe.glasses_display._save_settings_override", saved.update),
        patch("meeting_scribe.server_support.broadcast._broadcast_json", fake_broadcast),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/audio/glasses/presentation", json={"enabled": True})

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"presentation_mode": True, "version": 1}
    assert saved == {"presentation_mode": True, "presentation_version": 1}
    assert sent == [
        {
            "type": "presentation_mode_changed",
            "presentation_mode": True,
            "version": 1,
            "meeting_id": None,
        }
    ]


def test_presentation_endpoint_true_twice_is_idempotent_value_monotonic_version() -> None:
    settings: dict[str, Any] = {}

    def fake_load() -> dict:
        return dict(settings)

    def fake_save(updates: dict) -> None:
        settings.update(updates)

    app = _build_app(admin_ok=True)
    with (
        patch("meeting_scribe.glasses_display._load_settings_override", fake_load),
        patch("meeting_scribe.glasses_display._save_settings_override", fake_save),
        patch("meeting_scribe.server_support.broadcast._broadcast_json", new=AsyncMock()),
        TestClient(app, base_url="http://test") as client,
    ):
        first = client.post("/api/admin/audio/glasses/presentation", json={"enabled": True})
        second = client.post("/api/admin/audio/glasses/presentation", json={"enabled": True})

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert first.json() == {"presentation_mode": True, "version": 1}
    assert second.json() == {"presentation_mode": True, "version": 2}
    assert settings == {"presentation_mode": True, "presentation_version": 2}


def test_presentation_endpoint_rejects_missing_enabled() -> None:
    app = _build_app(admin_ok=True)
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/audio/glasses/presentation", json={})
    assert resp.status_code == 400


def test_presentation_endpoint_rejects_non_bool_enabled() -> None:
    app = _build_app(admin_ok=True)
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/audio/glasses/presentation", json={"enabled": "yes"})
    assert resp.status_code == 400


def test_presentation_endpoint_rejects_invalid_json() -> None:
    app = _build_app(admin_ok=True)
    with TestClient(app, base_url="http://test") as client:
        resp = client.post(
            "/api/admin/audio/glasses/presentation",
            content=b"not json",
            headers={"content-type": "application/json"},
        )
    assert resp.status_code == 400


async def test_concurrent_opposing_sets_through_the_endpoint_stay_consistent() -> None:
    """The concurrency guarantee, exercised through the real HTTP route
    (admin gate + JSON validation included), not just the core function.

    Fires ``enabled=True`` and ``enabled=False`` at the same time via
    ``httpx.AsyncClient`` over an in-process ASGI transport (no real socket,
    no event-loop-blocking sync TestClient serialization masking the race).
    Both must complete, land on distinct strictly-increasing versions, and
    the final persisted ``(presentation_mode, version)`` pair must match
    whichever request carried the higher version - proof the module-level
    lock, not request ordering luck, is what keeps the two writes coherent.
    """
    import httpx

    settings: dict[str, Any] = {}

    def fake_load() -> dict:
        return dict(settings)

    def fake_save(updates: dict) -> None:
        settings.update(updates)

    broadcasts: list[dict] = []

    async def fake_broadcast(data: dict) -> None:
        broadcasts.append(data)
        # Still inside the lock: an interleaved second write would show up
        # here as a mismatch against what was just broadcast.
        assert settings["presentation_mode"] == data["presentation_mode"]
        assert settings["presentation_version"] == data["version"]

    app = _build_app(admin_ok=True)
    with (
        patch("meeting_scribe.glasses_display._load_settings_override", fake_load),
        patch("meeting_scribe.glasses_display._save_settings_override", fake_save),
        patch("meeting_scribe.server_support.broadcast._broadcast_json", fake_broadcast),
    ):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp_true, resp_false = await asyncio.gather(
                client.post("/api/admin/audio/glasses/presentation", json={"enabled": True}),
                client.post("/api/admin/audio/glasses/presentation", json={"enabled": False}),
            )

    assert resp_true.status_code == 200, resp_true.text
    assert resp_false.status_code == 200, resp_false.text
    body_true, body_false = resp_true.json(), resp_false.json()

    versions = {body_true["version"], body_false["version"]}
    assert len(versions) == 2  # distinct
    assert sorted(versions) == [1, 2]  # strictly increasing from a fresh start
    assert len(broadcasts) == 2

    winner = body_true if body_true["version"] > body_false["version"] else body_false
    assert settings == {
        "presentation_mode": winner["presentation_mode"],
        "presentation_version": winner["version"],
    }


# ── presentation_mode_changed event registry + kiosk exclusion ───────────


def test_presentation_mode_changed_is_registered() -> None:
    from meeting_scribe.ws.event_types import WS_EVENT_TYPES, WsEventType

    assert WsEventType.PRESENTATION_MODE_CHANGED == "presentation_mode_changed"
    assert "presentation_mode_changed" in WS_EVENT_TYPES


def test_presentation_mode_changed_is_not_kiosk_allowed() -> None:
    """Operator-only signal: kiosk/guest sockets must never receive it."""
    from meeting_scribe.ws.event_types import KIOSK_ALLOWED_EVENT_TYPES, WsEventType

    assert WsEventType.PRESENTATION_MODE_CHANGED.value not in KIOSK_ALLOWED_EVENT_TYPES


# ── meeting_meta bootstrap snapshot ───────────────────────────────────────


def _view_meta_frame(monkeypatch, *, live_meeting) -> dict:
    """Connect an admin view WS and return the meeting_meta snapshot frame.

    Mirrors ``tests/test_slide_state_identity.py``'s helper of the same name.
    """
    from meeting_scribe.runtime import state
    from meeting_scribe.terminal.auth import COOKIE_NAME, CookieSigner
    from meeting_scribe.ws.view_broadcast import router as view_router

    signer = CookieSigner(secret=b"a" * 32)
    monkeypatch.setattr(state, "_terminal_cookie_signer", signer, raising=False)
    monkeypatch.setattr(state, "_kiosk_cookie_signer", None, raising=False)
    monkeypatch.setattr(state, "current_meeting", live_meeting, raising=False)
    monkeypatch.setattr(state, "slide_job_runner", None, raising=False)
    monkeypatch.setattr(
        state,
        "storage",
        SimpleNamespace(read_journal_raw=lambda _mid, max_lines=5000: []),
        raising=False,
    )
    app = FastAPI()
    app.include_router(view_router)
    header = {"cookie": f"{COOKIE_NAME}={signer.issue()}"}
    with (
        TestClient(app, base_url="http://test") as client,
        client.websocket_connect("/api/ws/view", headers=header) as ws,
    ):
        return json.loads(ws.receive_text())


def test_meeting_meta_snapshot_carries_presentation_fields_with_live_meeting(monkeypatch) -> None:
    from meeting_scribe import glasses_display

    monkeypatch.setattr(
        glasses_display,
        "_load_settings_override",
        lambda: {"presentation_mode": True, "presentation_version": 4},
    )
    meeting = SimpleNamespace(meeting_id="mtg-live", language_pair=["ja", "en"])

    meta = _view_meta_frame(monkeypatch, live_meeting=meeting)

    assert meta["meeting_id"] == "mtg-live"
    assert meta["presentation_mode"] is True
    assert meta["presentation_version"] == 4


def test_meeting_meta_snapshot_carries_presentation_fields_without_live_meeting(
    monkeypatch,
) -> None:
    from meeting_scribe import glasses_display

    monkeypatch.setattr(glasses_display, "_load_settings_override", lambda: {})

    meta = _view_meta_frame(monkeypatch, live_meeting=None)

    assert meta["meeting_id"] is None
    # Unlike the slide fields (only present for a live meeting), presentation
    # mode is ALWAYS included so an idle-server reconnect still learns it.
    assert meta["presentation_mode"] is False
    assert meta["presentation_version"] == 0
