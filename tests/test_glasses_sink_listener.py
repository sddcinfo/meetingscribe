"""Glasses A2DP TTS output is a third local-sink role, gated independently
of the admin/room pair.

The glasses (Bluetooth A2DP sink `bluez_output.0C_86_29_CB_0C_B0.1`) are a
distinct physical device from the SP325 room mic/speaker, so their toggle,
sink node, and language live on their own settings keys and must not
require `tts_enabled` (the admin/room gate) to be on, and must not be
purged when `tts_enabled` is off. See ``test_local_sink_listener_purge.py``
for the admin/room purge regression this mirrors.
"""

from __future__ import annotations

import pytest

import meeting_scribe.audio.local_sink as local_sink
from meeting_scribe.audio.local_sink import (
    LOCAL_SINK_ROLE_ADMIN,
    LOCAL_SINK_ROLE_GLASSES,
    LOCAL_SINK_ROLE_ROOM,
    LocalSinkListener,
)
from meeting_scribe.runtime import state

GLASSES_NODE = "bluez_output.0C_86_29_CB_0C_B0.1"


@pytest.fixture
def isolated_audio_out_state():
    old_clients = set(state._audio_out_clients)
    old_prefs = dict(state._audio_out_prefs)
    state._audio_out_clients.clear()
    state._audio_out_prefs.clear()
    yield
    state._audio_out_clients = old_clients
    state._audio_out_prefs = old_prefs


def _listener_for_role(role: str) -> LocalSinkListener:
    return next(
        c for c in state._audio_out_clients if isinstance(c, LocalSinkListener) and c.role == role
    )


def test_should_enable_glasses_sink_requires_toggle_and_sink(monkeypatch):
    monkeypatch.setattr(local_sink, "_load_settings_override", lambda: {})
    monkeypatch.setattr(local_sink, "_effective_glasses_tts_enabled", lambda: False)
    assert local_sink.should_enable_glasses_sink() is False

    # Enabled but no sink node configured yet - still off.
    monkeypatch.setattr(local_sink, "_effective_glasses_tts_enabled", lambda: True)
    assert local_sink.should_enable_glasses_sink() is False

    monkeypatch.setattr(
        local_sink,
        "_load_settings_override",
        lambda: {"audio_glasses_tts_sink_node": GLASSES_NODE},
    )
    assert local_sink.should_enable_glasses_sink() is True


def test_glasses_registers_while_room_and_admin_are_off(monkeypatch, isolated_audio_out_state):
    settings = {
        "tts_enabled": False,  # admin/room gate OFF
        "audio_glasses_tts_sink_node": GLASSES_NODE,
        "glasses_tts_language": "ja",
    }
    monkeypatch.setattr(local_sink, "_load_settings_override", lambda: settings)
    monkeypatch.setattr(local_sink, "_effective_glasses_tts_enabled", lambda: True)

    listener = local_sink.ensure_local_sink_listener_registered()

    assert isinstance(listener, LocalSinkListener)
    assert listener.role == LOCAL_SINK_ROLE_GLASSES
    assert listener._target_node == GLASSES_NODE
    pref = state._audio_out_prefs[listener]
    assert pref.transport == "glasses_sink"
    assert pref.preferred_language == "ja"
    # Proves independence: nothing was gated on tts_enabled=False.
    assert not any(
        isinstance(c, LocalSinkListener) and c.role in (LOCAL_SINK_ROLE_ADMIN, LOCAL_SINK_ROLE_ROOM)
        for c in state._audio_out_clients
    )


def test_disabling_glasses_unregisters_only_glasses(monkeypatch, isolated_audio_out_state):
    admin_node = "alsa_output.admin-headset"
    settings = {
        "tts_enabled": True,
        "audio_admin_tts_sink_node": admin_node,
        "audio_glasses_tts_sink_node": GLASSES_NODE,
    }
    monkeypatch.setattr(local_sink, "_load_settings_override", lambda: settings)
    monkeypatch.setattr(local_sink, "_effective_glasses_tts_enabled", lambda: True)

    local_sink.ensure_local_sink_listener_registered()
    admin_listener = _listener_for_role(LOCAL_SINK_ROLE_ADMIN)
    glasses_listener = _listener_for_role(LOCAL_SINK_ROLE_GLASSES)
    assert admin_listener in state._audio_out_prefs
    assert glasses_listener in state._audio_out_prefs

    # Operator turns glasses off; admin sink stays configured and enabled.
    monkeypatch.setattr(local_sink, "_effective_glasses_tts_enabled", lambda: False)
    local_sink.ensure_local_sink_listener_registered()

    assert glasses_listener not in state._audio_out_clients
    assert glasses_listener not in state._audio_out_prefs
    assert admin_listener in state._audio_out_clients
    assert admin_listener in state._audio_out_prefs


def test_room_and_glasses_coexist_with_different_languages(monkeypatch, isolated_audio_out_state):
    room_node = "alsa_output.room-poly"
    settings = {
        "tts_enabled": True,
        "audio_room_tts_sink_node": room_node,
        "room_tts_language": "ja",
        "audio_glasses_tts_sink_node": GLASSES_NODE,
        "glasses_tts_language": "en",
    }
    monkeypatch.setattr(local_sink, "_load_settings_override", lambda: settings)
    monkeypatch.setattr(local_sink, "_effective_glasses_tts_enabled", lambda: True)
    # Room-sink mic collocation is exercised by test_local_sink_listener_purge.py;
    # stub it here so this test stays focused on the room/glasses coexistence.
    monkeypatch.setattr(local_sink, "_resolve_safe_room_sink_target", lambda _settings: room_node)

    listener = local_sink.ensure_local_sink_listener_registered()
    assert listener is not None

    room_listener = _listener_for_role(LOCAL_SINK_ROLE_ROOM)
    glasses_listener = _listener_for_role(LOCAL_SINK_ROLE_GLASSES)
    room_pref = state._audio_out_prefs[room_listener]
    glasses_pref = state._audio_out_prefs[glasses_listener]

    assert room_pref.preferred_language == "ja"
    assert glasses_pref.preferred_language == "en"
    assert room_pref.preferred_language != glasses_pref.preferred_language
