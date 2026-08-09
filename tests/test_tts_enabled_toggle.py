"""PR1.I: explicit ``tts_enabled`` opt-in toggle.

Pre-PR1.I: ``audio.local_sink.should_enable_local_sink()`` returned
True whenever any sink was configured. That made it impossible to set
``audio_room_tts_sink_node`` for room mic capture without ALSO getting
unsolicited TTS playback. Brad explicitly asked: "by default don't
start TTS. this has to be enabled specifically."

Post-PR1.I:
  * ``should_enable_local_sink()`` reads ``tts_enabled`` first;
    returns False if the operator hasn't opted in, regardless of
    sink config.
  * ``POST /api/admin/audio/tts/enabled`` is the canonical writer.
  * Settings migration sets ``tts_enabled=True`` on first read for
    existing installs that already had a sink configured (preserves
    upgrade behavior); fresh installs default to ``False``.
"""

from __future__ import annotations

import pytest

from meeting_scribe.audio.local_sink import (
    SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE,
    SETTINGS_AUDIO_ROOM_TTS_SINK_NODE,
    SETTINGS_TTS_ENABLED,
    should_enable_local_sink,
)
from meeting_scribe.server_support import settings_store


@pytest.fixture
def isolated_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    settings_store._reset_for_tests()
    yield tmp_path
    settings_store._reset_for_tests()


def _seed(home, payload):
    import json

    settings_dir = home / "meeting-scribe"
    settings_dir.mkdir(parents=True, exist_ok=True)
    (settings_dir / "settings.json").write_text(json.dumps(payload, indent=2) + "\n")


def test_tts_disabled_returns_false_even_with_admin_sink(isolated_settings):
    """``tts_enabled=False`` → False even when admin sink is configured."""
    _seed(
        isolated_settings,
        {
            SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE: "alsa_output.poly",
            SETTINGS_TTS_ENABLED: False,
        },
    )
    assert should_enable_local_sink() is False


def test_tts_disabled_returns_false_even_with_room_sink(isolated_settings):
    """Same for room sink."""
    _seed(
        isolated_settings,
        {
            SETTINGS_AUDIO_ROOM_TTS_SINK_NODE: "alsa_output.poly",
            "audio_meeting_mic_node": "alsa_input.poly",
            "audio_meeting_mic_active": True,
            SETTINGS_TTS_ENABLED: False,
        },
    )
    assert should_enable_local_sink() is False


def test_tts_enabled_with_admin_sink_returns_true(isolated_settings):
    _seed(
        isolated_settings,
        {
            SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE: "alsa_output.headset",
            SETTINGS_TTS_ENABLED: True,
        },
    )
    assert should_enable_local_sink() is True


def test_tts_enabled_without_any_sink_still_returns_false(isolated_settings):
    """Opt-in alone isn't enough - there must be a sink to play to."""
    _seed(isolated_settings, {SETTINGS_TTS_ENABLED: True})
    assert should_enable_local_sink() is False


def test_default_when_settings_missing_is_false(isolated_settings):
    """Fresh install (no settings.json at all) → False."""
    assert should_enable_local_sink() is False


# ── migration ────────────────────────────────────────────────────────


def test_migration_sets_true_for_existing_install_with_sink(isolated_settings):
    """Upgrade path: an install with a sink already configured but no
    ``tts_enabled`` key → migration sets it to True so behavior is
    preserved on first boot post-upgrade."""
    import json

    _seed(
        isolated_settings,
        {
            SETTINGS_AUDIO_ROOM_TTS_SINK_NODE: "alsa_output.poly",
            "audio_meeting_mic_node": "alsa_input.poly",
            "audio_meeting_mic_active": True,
        },
    )
    settings = settings_store._load_settings_override()
    assert settings.get(SETTINGS_TTS_ENABLED) is True
    # And the migration persisted the new key, so a second load (or a
    # fresh process) sees the same value without re-migrating.
    on_disk = json.loads((isolated_settings / "meeting-scribe" / "settings.json").read_text())
    assert on_disk.get(SETTINGS_TTS_ENABLED) is True


def test_migration_sets_false_for_fresh_install_without_sink(isolated_settings):
    """No sink configured → migration sets tts_enabled=False (opt-out by default)."""
    _seed(isolated_settings, {"some_other_key": "value"})
    settings = settings_store._load_settings_override()
    assert settings.get(SETTINGS_TTS_ENABLED) is False


def test_migration_is_idempotent(isolated_settings):
    """Second call after the key is set is a no-op (no settings.json mtime bump)."""
    _seed(
        isolated_settings,
        {SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE: "alsa_output.headset"},
    )
    settings_store._load_settings_override()  # first call migrates
    settings_path = isolated_settings / "meeting-scribe" / "settings.json"
    mtime_after_first = settings_path.stat().st_mtime

    settings_store._reset_for_tests()
    settings_store._load_settings_override()  # second call should not re-write
    mtime_after_second = settings_path.stat().st_mtime
    assert mtime_after_first == mtime_after_second


def test_migration_does_not_overwrite_explicit_false(isolated_settings):
    """If the operator explicitly set tts_enabled=False, the migration
    must NOT helpfully flip it back to True even when a sink exists."""
    _seed(
        isolated_settings,
        {
            SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE: "alsa_output.headset",
            SETTINGS_TTS_ENABLED: False,
        },
    )
    settings = settings_store._load_settings_override()
    assert settings.get(SETTINGS_TTS_ENABLED) is False
