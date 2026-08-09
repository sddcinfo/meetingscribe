"""Real-route teardown coverage for the admin/room TTS-output tracks.

``test_glasses_tts_pause_teardown.py`` proves the pause button's clean-stop
behavior on the REAL ``POST /api/admin/audio/tts/track`` and ``.../master``
routes, but only for the glasses role. ``test_admin_tts_output.py`` covers
those same routes for admin/room, but mocks
``ensure_local_sink_listener_registered`` away (it asserts the reconcile was
CALLED, not what it did). ``test_local_sink_listener_purge.py`` proves the
purge for the room role, but only at the internal-function level with
``should_enable_local_sink`` stubbed, not through the real settings-backed
gate.

Nothing here found a bug: this file exists to close that gap so every
local-sink role (not just glasses) has one test that drives the actual pause
button through persisted settings + the unmocked reconcile, and directly
checks the thing an operator cares about: ``_listener_tts_demand`` goes
empty, so the TTS producers stop enqueueing.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from meeting_scribe.audio.local_sink import (
    LOCAL_SINK_ROLE_ADMIN,
    LOCAL_SINK_ROLE_GLASSES,
    LOCAL_SINK_ROLE_ROOM,
    LocalSinkListener,
    ensure_local_sink_listener_registered,
)
from meeting_scribe.runtime import state
from meeting_scribe.server_support.settings_store import _save_settings_override
from meeting_scribe.server_support.translation_demand import _listener_tts_demand

ADMIN_NODE = "alsa_output.headset-usb-01.analog-stereo"
ROOM_SINK_NODE = "alsa_output.room-poly.analog-stereo"
ROOM_MIC_NODE = "alsa_input.room-poly.mono"
GLASSES_NODE = "bluez_output.0C_86_29_CB_0C_B0.1"


@pytest.fixture
def isolated_audio_out_state(monkeypatch, tmp_path):
    """Snapshot/clear the fan-out and point settings at a throwaway file.

    Mirrors ``test_glasses_tts_pause_teardown.py``: this drives the real
    ``_save_settings_override`` / ``_load_settings_override`` path (the
    point is proving the endpoint's persisted-settings reconcile), so the
    settings file and its mtime cache must be redirected per test.
    """
    from meeting_scribe.routes import admin_audio_tts as tts_mod
    from meeting_scribe.server_support import settings_store

    monkeypatch.setattr(settings_store, "SETTINGS_OVERRIDE_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(settings_store, "_settings_cache", None, raising=False)
    monkeypatch.setattr(settings_store, "_settings_cache_mtime", 0.0, raising=False)

    old_clients = set(state._audio_out_clients)
    old_prefs = dict(state._audio_out_prefs)
    saved_guard = tts_mod._require_admin_response
    state._audio_out_clients.clear()
    state._audio_out_prefs.clear()
    yield
    for client in list(state._audio_out_clients):
        if isinstance(client, LocalSinkListener):
            client.shutdown()
    state._audio_out_clients = old_clients
    state._audio_out_prefs = old_prefs
    tts_mod._require_admin_response = saved_guard


def _build_app() -> FastAPI:
    from meeting_scribe.routes import admin_audio_tts as tts_mod

    tts_mod._require_admin_response = lambda req: None
    app = FastAPI()
    app.include_router(tts_mod.router)
    return app


def _listener(role: str) -> LocalSinkListener | None:
    return next(
        (
            c
            for c in state._audio_out_clients
            if isinstance(c, LocalSinkListener) and c.role == role
        ),
        None,
    )


def _seed_admin_track() -> LocalSinkListener:
    _save_settings_override(
        {
            "tts_master_enabled": True,
            "audio_admin_tts_sink_node": ADMIN_NODE,
            "admin_tts_enabled": True,
        }
    )
    ensure_local_sink_listener_registered()
    listener = _listener(LOCAL_SINK_ROLE_ADMIN)
    assert listener is not None, "admin listener should register when opted in with a sink"
    return listener


def _seed_room_track() -> LocalSinkListener:
    # Room TTS additionally requires the mic to be active and collocated
    # with the sink (see ``local_sink._resolve_safe_room_sink_target``),
    # so an operator can't feed the room TTS back into the room mic.
    _save_settings_override(
        {
            "tts_master_enabled": True,
            "audio_room_tts_sink_node": ROOM_SINK_NODE,
            "audio_meeting_mic_node": ROOM_MIC_NODE,
            "audio_meeting_mic_active": True,
            "room_tts_enabled": True,
        }
    )
    ensure_local_sink_listener_registered()
    listener = _listener(LOCAL_SINK_ROLE_ROOM)
    assert listener is not None, "room listener should register when mic-collocated and opted in"
    return listener


def test_admin_track_pause_unregisters_listener_and_empties_demand(isolated_audio_out_state):
    listener = _seed_admin_track()
    assert _listener_tts_demand("en") == {"studio"}

    app = _build_app()
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/audio/tts/track", json={"track": "admin", "enabled": False})
        assert resp.status_code == 200, resp.text

    assert _listener(LOCAL_SINK_ROLE_ADMIN) is None
    assert listener not in state._audio_out_clients
    assert listener not in state._audio_out_prefs
    assert _listener_tts_demand("en") == set()


def test_room_track_pause_unregisters_listener_and_empties_demand(isolated_audio_out_state):
    listener = _seed_room_track()
    assert _listener_tts_demand("en") == {"studio"}

    app = _build_app()
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/audio/tts/track", json={"track": "room", "enabled": False})
        assert resp.status_code == 200, resp.text

    assert _listener(LOCAL_SINK_ROLE_ROOM) is None
    assert listener not in state._audio_out_clients
    assert listener not in state._audio_out_prefs
    assert _listener_tts_demand("en") == set()


def test_master_pause_tears_down_every_track_and_empties_demand(isolated_audio_out_state):
    _seed_admin_track()
    _save_settings_override(
        {
            "audio_room_tts_sink_node": ROOM_SINK_NODE,
            "audio_meeting_mic_node": ROOM_MIC_NODE,
            "audio_meeting_mic_active": True,
            "room_tts_enabled": True,
            "audio_glasses_tts_sink_node": GLASSES_NODE,
            "glasses_tts_enabled": True,
        }
    )
    ensure_local_sink_listener_registered()
    assert _listener(LOCAL_SINK_ROLE_ADMIN) is not None
    assert _listener(LOCAL_SINK_ROLE_ROOM) is not None
    assert _listener(LOCAL_SINK_ROLE_GLASSES) is not None
    assert _listener_tts_demand("en") == {"studio"}

    app = _build_app()
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/audio/tts/master", json={"enabled": False})
        assert resp.status_code == 200, resp.text

    # The master gate is a true kill switch: every track's listener is gone,
    # not just demand-suppressed while still registered.
    assert _listener(LOCAL_SINK_ROLE_ADMIN) is None
    assert _listener(LOCAL_SINK_ROLE_ROOM) is None
    assert _listener(LOCAL_SINK_ROLE_GLASSES) is None
    assert state._audio_out_clients == set()
    assert state._audio_out_prefs == {}
    assert _listener_tts_demand("en") == set()
    assert _listener_tts_demand("ja") == set()
