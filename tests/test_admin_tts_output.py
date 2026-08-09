"""Tests for the Phase 4 master + per-track TTS-output control surface.

Covers the four control-model guarantees:
  1. the master gate off suppresses TTS demand for every track,
  2. per-track enables toggle independently (and gate the local sink),
  3. the per-track playing signal reflects the sink layer's last delivery,
  4. the status payload maps each track to its configured sink node's volume.

Hermetic: TestClient + monkeypatch, no real wpctl / PipeWire (device
enumeration + set_device_volume are stubbed). Builds ON the existing
glasses local-sink track (role glasses_tts, glasses_tts_enabled); it does
not re-create it. Glasses-specific gate/register behavior is covered by
test_glasses_sink_listener.py and is not duplicated here.
"""

from __future__ import annotations

import time
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.testclient import TestClient

# The Phase-4 endpoints live in admin_audio_tts (split out of admin_audio
# for the file-size ceiling); the status payload is assembled in
# admin_audio_helpers. Tests patch symbols in the module that actually
# resolves them at call time.


@pytest.fixture(autouse=True)
def restore_audio_state():
    from meeting_scribe.routes import admin_audio_tts as tts_mod
    from meeting_scribe.runtime import state

    clients = set(state._audio_out_clients)
    prefs = dict(state._audio_out_prefs)
    saved_guard = tts_mod._require_admin_response
    yield
    state._audio_out_clients = clients
    state._audio_out_prefs = prefs
    # Restore the module-level guard so a permissive stub set by
    # _build_app never leaks into another test file's real admin gate.
    tts_mod._require_admin_response = saved_guard


def _build_app(*, admin_ok: bool = True) -> FastAPI:
    from meeting_scribe.routes import admin_audio_tts as tts_mod

    if admin_ok:
        tts_mod._require_admin_response = lambda req: None
    else:
        tts_mod._require_admin_response = lambda req: JSONResponse(
            {"error": "admin required"}, status_code=403
        )
    app = FastAPI()
    app.include_router(tts_mod.router)
    return app


# ── 1. master gate suppresses all-track TTS demand ──────────────────


def test_master_gate_off_suppresses_listener_demand() -> None:
    """With the master gate off, ``_listener_tts_demand`` returns nothing
    for a listener that would otherwise want studio TTS in the target
    language - this is the single lever both TTS producers honor."""
    from meeting_scribe.runtime import state
    from meeting_scribe.server_support.sessions import ClientSession
    from meeting_scribe.server_support.translation_demand import _listener_tts_demand

    listener = object()
    state._audio_out_clients.add(listener)
    state._audio_out_prefs[listener] = ClientSession(
        preferred_language="en", voice_mode="studio", delivery_mode="simultaneous"
    )

    with patch(
        "meeting_scribe.server_support.settings_store._load_settings_override",
        return_value={"tts_master_enabled": False},
    ):
        assert _listener_tts_demand("en") == set()

    # Master absent defaults ON: the same listener now wants studio TTS.
    with patch(
        "meeting_scribe.server_support.settings_store._load_settings_override",
        return_value={},
    ):
        assert _listener_tts_demand("en") == {"studio"}


def test_master_gate_off_disables_local_sink() -> None:
    """A configured, per-track-enabled admin sink still yields no local
    sink while the master is off."""
    from meeting_scribe.audio import local_sink

    base = {
        "audio_admin_tts_sink_node": "alsa_output.headset",
        "admin_tts_enabled": True,
    }
    with patch(
        "meeting_scribe.audio.local_sink._load_settings_override",
        return_value={**base, "tts_master_enabled": True},
    ):
        assert local_sink.should_enable_local_sink() is True
    with patch(
        "meeting_scribe.audio.local_sink._load_settings_override",
        return_value={**base, "tts_master_enabled": False},
    ):
        assert local_sink.should_enable_local_sink() is False


# ── 2. per-track enables toggle independently ───────────────────────


def test_track_enable_is_independent_per_track() -> None:
    from meeting_scribe.audio import local_sink

    settings = {
        "tts_master_enabled": True,
        "admin_tts_enabled": True,
        "room_tts_enabled": False,
        "glasses_tts_enabled": True,
    }
    assert local_sink._track_enabled(settings, local_sink.LOCAL_SINK_ROLE_ADMIN) is True
    assert local_sink._track_enabled(settings, local_sink.LOCAL_SINK_ROLE_ROOM) is False
    assert local_sink._track_enabled(settings, local_sink.LOCAL_SINK_ROLE_GLASSES) is True


def test_admin_room_tracks_fall_back_to_legacy_tts_enabled() -> None:
    """Upgrade path: an install that opted in via the legacy ``tts_enabled``
    (no per-track keys) keeps admin + room enabled; glasses stays off."""
    from meeting_scribe.audio import local_sink

    settings = {"tts_enabled": True}
    assert local_sink._track_own_enabled(settings, local_sink.LOCAL_SINK_ROLE_ADMIN) is True
    assert local_sink._track_own_enabled(settings, local_sink.LOCAL_SINK_ROLE_ROOM) is True
    assert local_sink._track_own_enabled(settings, local_sink.LOCAL_SINK_ROLE_GLASSES) is False


def test_track_post_persists_only_that_track_key() -> None:
    captured: dict[str, Any] = {}

    def fake_save(overrides: dict[str, Any]) -> None:
        captured.update(overrides)

    app = _build_app()
    with (
        patch("meeting_scribe.routes.admin_audio_tts._save_settings_override", fake_save),
        patch(
            "meeting_scribe.audio.local_sink.ensure_local_sink_listener_registered",
            return_value=None,
        ) as ensure,
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/audio/tts/track", json={"track": "glasses", "enabled": True})

    assert resp.status_code == 200, resp.text
    # Reuses the pre-existing glasses enable key; no new glasses setting.
    assert captured == {"glasses_tts_enabled": True}
    assert resp.json() == {"applied": True, "track": "glasses", "enabled": True}
    ensure.assert_called_once()


def test_track_post_rejects_unknown_track() -> None:
    app = _build_app()
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/audio/tts/track", json={"track": "web", "enabled": True})
    assert resp.status_code == 400


def test_track_post_rejects_non_bool_enabled() -> None:
    app = _build_app()
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/audio/tts/track", json={"track": "room", "enabled": "yes"})
    assert resp.status_code == 400


# ── POST /api/admin/audio/tts/track/toggle ───────────────────────────
#
# Atomic flip so a glasses-button dispatcher never has to read the current
# state over one request and write the negation over a second - a
# concurrent admin change in between would otherwise race it.


def test_track_toggle_flips_glasses_from_true_to_false() -> None:
    captured: dict[str, Any] = {}

    def fake_save(overrides: dict[str, Any]) -> None:
        captured.update(overrides)

    app = _build_app()
    with (
        patch("meeting_scribe.routes.admin_audio_tts._save_settings_override", fake_save),
        patch(
            "meeting_scribe.routes.admin_audio_tts._load_settings_override",
            return_value={"glasses_tts_enabled": True},
        ),
        patch(
            "meeting_scribe.audio.local_sink.ensure_local_sink_listener_registered",
            return_value=None,
        ) as ensure,
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/audio/tts/track/toggle", json={"track": "glasses"})

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"track": "glasses", "enabled": False}
    assert captured == {"glasses_tts_enabled": False}
    ensure.assert_called_once()


def test_track_toggle_flips_glasses_from_false_to_true_when_unset() -> None:
    captured: dict[str, Any] = {}

    def fake_save(overrides: dict[str, Any]) -> None:
        captured.update(overrides)

    app = _build_app()
    with (
        patch("meeting_scribe.routes.admin_audio_tts._save_settings_override", fake_save),
        patch(
            "meeting_scribe.routes.admin_audio_tts._load_settings_override",
            return_value={},
        ),
        patch(
            "meeting_scribe.audio.local_sink.ensure_local_sink_listener_registered",
            return_value=None,
        ),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/audio/tts/track/toggle", json={"track": "glasses"})

    assert resp.status_code == 200
    assert resp.json() == {"track": "glasses", "enabled": True}
    assert captured == {"glasses_tts_enabled": True}


def test_track_toggle_is_idempotent_under_repeat_calls_reflecting_persisted_state() -> None:
    """Each call reads whatever is currently persisted, not client-supplied
    state, so two toggles back to back return to the original value - the
    atomic behavior a glasses button dispatcher relies on."""
    settings: dict[str, Any] = {"glasses_tts_enabled": False}

    def fake_save(overrides: dict[str, Any]) -> None:
        settings.update(overrides)

    app = _build_app()
    with (
        patch("meeting_scribe.routes.admin_audio_tts._save_settings_override", fake_save),
        patch(
            "meeting_scribe.routes.admin_audio_tts._load_settings_override",
            lambda: dict(settings),
        ),
        patch(
            "meeting_scribe.audio.local_sink.ensure_local_sink_listener_registered",
            return_value=None,
        ),
        TestClient(app, base_url="http://test") as client,
    ):
        first = client.post("/api/admin/audio/tts/track/toggle", json={"track": "glasses"})
        second = client.post("/api/admin/audio/tts/track/toggle", json={"track": "glasses"})

    assert first.json() == {"track": "glasses", "enabled": True}
    assert second.json() == {"track": "glasses", "enabled": False}
    assert settings["glasses_tts_enabled"] is False


def test_track_toggle_reconciles_local_sink() -> None:
    app = _build_app()
    with (
        patch("meeting_scribe.routes.admin_audio_tts._save_settings_override", lambda _u: None),
        patch(
            "meeting_scribe.routes.admin_audio_tts._load_settings_override",
            return_value={},
        ),
        patch(
            "meeting_scribe.audio.local_sink.ensure_local_sink_listener_registered",
            return_value=None,
        ) as ensure,
        TestClient(app, base_url="http://test") as client,
    ):
        client.post("/api/admin/audio/tts/track/toggle", json={"track": "glasses"})

    ensure.assert_called_once()


def test_track_toggle_supports_room_and_admin_via_track_enable_key_map() -> None:
    app = _build_app()
    with (
        patch("meeting_scribe.routes.admin_audio_tts._save_settings_override", lambda _u: None),
        patch(
            "meeting_scribe.routes.admin_audio_tts._load_settings_override",
            return_value={"admin_tts_enabled": True, "room_tts_enabled": False},
        ),
        patch(
            "meeting_scribe.audio.local_sink.ensure_local_sink_listener_registered",
            return_value=None,
        ),
        TestClient(app, base_url="http://test") as client,
    ):
        admin_resp = client.post("/api/admin/audio/tts/track/toggle", json={"track": "admin"})
        room_resp = client.post("/api/admin/audio/tts/track/toggle", json={"track": "room"})

    assert admin_resp.json() == {"track": "admin", "enabled": False}
    assert room_resp.json() == {"track": "room", "enabled": True}


def test_track_toggle_rejects_unknown_track() -> None:
    app = _build_app()
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/audio/tts/track/toggle", json={"track": "web"})
    assert resp.status_code == 400


def test_track_toggle_rejects_invalid_json() -> None:
    app = _build_app()
    with TestClient(app, base_url="http://test") as client:
        resp = client.post(
            "/api/admin/audio/tts/track/toggle",
            content=b"not json",
            headers={"content-type": "application/json"},
        )
    assert resp.status_code == 400


def test_track_toggle_requires_admin() -> None:
    app = _build_app(admin_ok=False)
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/audio/tts/track/toggle", json={"track": "glasses"})
    assert resp.status_code == 403


# ── master endpoint ─────────────────────────────────────────────────


def test_master_post_persists_and_reconciles() -> None:
    captured: dict[str, Any] = {}

    def fake_save(overrides: dict[str, Any]) -> None:
        captured.update(overrides)

    app = _build_app()
    with (
        patch("meeting_scribe.routes.admin_audio_tts._save_settings_override", fake_save),
        patch(
            "meeting_scribe.audio.local_sink.ensure_local_sink_listener_registered",
            return_value=None,
        ) as ensure,
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/audio/tts/master", json={"enabled": False})

    assert resp.status_code == 200, resp.text
    assert captured == {"tts_master_enabled": False}
    assert resp.json() == {"applied": True, "master_enabled": False}
    ensure.assert_called_once()


def test_master_get_defaults_on() -> None:
    app = _build_app()
    with (
        patch("meeting_scribe.routes.admin_audio_tts._load_settings_override", return_value={}),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.get("/api/admin/audio/tts/master")
    assert resp.status_code == 200
    assert resp.json() == {"master_enabled": True}


def test_master_and_status_require_admin() -> None:
    app = _build_app(admin_ok=False)
    with TestClient(app, base_url="http://test") as client:
        assert client.get("/api/admin/audio/tts/master").status_code == 403
        assert client.get("/api/admin/audio/tts/status").status_code == 403
        assert (
            client.post(
                "/api/admin/audio/tts/track", json={"track": "room", "enabled": True}
            ).status_code
            == 403
        )


# ── 3. playing signal + 4. volume maps to the track's sink node ─────


def _sink_devices(node_name: str, volume: float) -> dict[str, Any]:
    return {
        "sources": [],
        "sinks": [
            {
                "node_id": 7,
                "node_name": node_name,
                "description": "Room speaker",
                "kind": "sink",
                "device_class": "usb",
                "is_default": True,
                "volume": volume,
                "muted": False,
            }
        ],
    }


def test_status_playing_reflects_recent_last_delivery() -> None:
    """A registered room listener whose ``last_delivery_at`` is recent reads
    as playing; once it ages past the window it reads as idle. The status
    also maps the room track to its configured sink node's volume."""
    from meeting_scribe.audio import local_sink
    from meeting_scribe.audio.local_sink import LocalSinkListener
    from meeting_scribe.runtime import state

    sink_node = "alsa_output.usb-room-speaker.analog-stereo"
    settings = {
        "tts_master_enabled": True,
        "room_tts_enabled": True,
        "audio_room_tts_sink_node": sink_node,
    }
    room = LocalSinkListener(target_node=sink_node, role=local_sink.LOCAL_SINK_ROLE_ROOM)
    state._audio_out_clients.add(room)

    app = _build_app()
    try:
        with (
            patch(
                "meeting_scribe.routes.admin_audio_helpers._load_settings_override",
                return_value=settings,
            ),
            patch(
                "meeting_scribe.audio.audio_routing.enumerate_audio_devices",
                new=AsyncMock(return_value=_sink_devices(sink_node, 0.6)),
            ),
            TestClient(app, base_url="http://test") as client,
        ):
            room.last_delivery_at = time.monotonic()
            playing_body = client.get("/api/admin/audio/tts/status").json()

            room.last_delivery_at = time.monotonic() - 100.0
            idle_body = client.get("/api/admin/audio/tts/status").json()
    finally:
        room.shutdown()
        state._audio_out_clients.discard(room)

    assert playing_body["master_enabled"] is True
    room_track = playing_body["tracks"]["room"]
    assert room_track["enabled"] is True
    assert room_track["playing"] is True
    assert room_track["sink_node"] == sink_node
    assert room_track["volume"] == 0.6  # mapped from the configured sink node
    assert room_track["muted"] is False

    assert idle_body["tracks"]["room"]["playing"] is False
    # Glasses / admin have no sink configured here: no volume, not playing.
    assert idle_body["tracks"]["glasses"]["sink_node"] == ""
    assert idle_body["tracks"]["glasses"]["volume"] is None
    assert idle_body["tracks"]["admin"]["playing"] is False


def test_status_track_volume_maps_to_configured_sink_only() -> None:
    """Only the track whose sink_node matches an enumerated device gets a
    volume; a track pointed at an absent node reports volume None."""
    from meeting_scribe.audio import local_sink  # noqa: F401

    present = "alsa_output.present.analog-stereo"
    settings = {
        "tts_master_enabled": True,
        "audio_room_tts_sink_node": present,
        "audio_admin_tts_sink_node": "alsa_output.absent.analog-stereo",
    }
    app = _build_app()
    with (
        patch(
            "meeting_scribe.routes.admin_audio_helpers._load_settings_override",
            return_value=settings,
        ),
        patch(
            "meeting_scribe.audio.audio_routing.enumerate_audio_devices",
            new=AsyncMock(return_value=_sink_devices(present, 0.9)),
        ),
        TestClient(app, base_url="http://test") as client,
    ):
        body = client.get("/api/admin/audio/tts/status").json()

    assert body["tracks"]["room"]["sink_node"] == present
    assert body["tracks"]["room"]["volume"] == 0.9
    assert body["tracks"]["admin"]["sink_node"] == "alsa_output.absent.analog-stereo"
    assert body["tracks"]["admin"]["volume"] is None
