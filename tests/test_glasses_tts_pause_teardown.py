"""Capability B teardown verification: pausing glasses TTS through the real
``POST /api/admin/audio/tts/track`` path must UNREGISTER the glasses A2DP
local-sink listener, not merely demand-gate it.

The CLAUDE.md "TTS stalled despite disabling outputs" footgun is a reconcile
that returns early and leaves an already-present listener in
``state._audio_out_clients`` / ``_audio_out_prefs``: ``_listener_tts_demand``
then stays non-empty and the TTS producer keeps enqueueing segments that have
no sink to deliver to, so ``tts_in_flight`` accumulates and the health
evaluator fires "TTS stalled" while the UI shows glasses audio off.

``test_glasses_sink_listener.py`` proves the unregister at the gate level by
monkeypatching ``_effective_glasses_tts_enabled``. This file proves it on the
REAL pause path the control-panel button drives: persisted settings + the
endpoint's ``_reconcile_local_sink_after_gate_change`` reconcile, with no gate
stubbed. Pause is a clean stop (listener gone from both stores); resume is a
clean restore.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from meeting_scribe.audio.local_sink import (
    LOCAL_SINK_ROLE_GLASSES,
    LocalSinkListener,
    ensure_local_sink_listener_registered,
)
from meeting_scribe.runtime import state
from meeting_scribe.server_support.settings_store import _save_settings_override

# The real BlueZ A2DP sink node the GO3 glasses expose.
GLASSES_NODE = "bluez_output.0C_86_29_CB_0C_B0.1"


@pytest.fixture
def isolated_audio_out_state(monkeypatch, tmp_path):
    """Snapshot + clear the audio fan-out so a leaked listener from one test
    never bleeds into another, and restore the real registry afterward.

    This test drives the REAL ``_save_settings_override`` path (it is the point:
    prove the endpoint's persisted-settings reconcile), so it MUST redirect the
    settings file to a per-test path and reset the mtime cache. Otherwise
    ``glasses_tts_enabled=True`` leaks into the session-shared settings.json and
    an unrelated test (``test_local_sink_listener_purge``) then registers a
    glasses listener when none should exist.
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


def _glasses_listener() -> LocalSinkListener | None:
    return next(
        (
            c
            for c in state._audio_out_clients
            if isinstance(c, LocalSinkListener) and c.role == LOCAL_SINK_ROLE_GLASSES
        ),
        None,
    )


def _seed_active_glasses_tts() -> LocalSinkListener:
    """Persist a configured, opted-in glasses A2DP sink and register its
    listener the way a live meeting would, returning the listener."""
    _save_settings_override(
        {
            "tts_master_enabled": True,
            "audio_glasses_tts_sink_node": GLASSES_NODE,
            "glasses_tts_enabled": True,
        }
    )
    ensure_local_sink_listener_registered()
    listener = _glasses_listener()
    assert listener is not None, "glasses listener should register when opted in with a sink"
    assert listener in state._audio_out_clients
    assert listener in state._audio_out_prefs
    return listener


def test_glasses_track_pause_unregisters_listener_and_resume_restores(isolated_audio_out_state):
    listener = _seed_active_glasses_tts()

    app = _build_app()
    with TestClient(app, base_url="http://test") as client:
        pause = client.post(
            "/api/admin/audio/tts/track", json={"track": "glasses", "enabled": False}
        )
        assert pause.status_code == 200, pause.text
        # Clean stop: the paused listener is removed from BOTH the client set
        # and the prefs map, so _listener_tts_demand drops it. A leak here is
        # the "stalled despite disabled" regression.
        assert _glasses_listener() is None
        assert listener not in state._audio_out_clients
        assert listener not in state._audio_out_prefs

        resume = client.post(
            "/api/admin/audio/tts/track", json={"track": "glasses", "enabled": True}
        )
        assert resume.status_code == 200, resume.text
        restored = _glasses_listener()
        assert restored is not None
        assert restored in state._audio_out_prefs


def test_master_pause_tears_down_glasses_listener_and_resume_restores(isolated_audio_out_state):
    _seed_active_glasses_tts()

    app = _build_app()
    with TestClient(app, base_url="http://test") as client:
        pause = client.post("/api/admin/audio/tts/master", json={"enabled": False})
        assert pause.status_code == 200, pause.text
        # The all-TTS kill switch is global: the glasses listener is torn
        # down too, not left registered under the master gate.
        assert _glasses_listener() is None

        resume = client.post("/api/admin/audio/tts/master", json={"enabled": True})
        assert resume.status_code == 200, resume.text
        assert _glasses_listener() is not None
