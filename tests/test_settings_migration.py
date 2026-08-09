"""One-shot legacy-key migration in settings_store.

Covers the rollout pattern: a settings.json file written by a build that
predates the routing-card era carries ``audio_meeting_sink_node``. On
load, ``settings_store`` rewrites that key to
``audio_admin_tts_sink_node`` and drops the legacy key. The migration
is single-shot per process and never re-runs once the legacy key is
gone. (The earlier ``..._legacy_backup`` breadcrumb was retired -
no live caller ever read it.)
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest


@pytest.fixture
def fresh_settings_store(tmp_path, monkeypatch):
    """Yield a freshly-imported settings_store pinned to ``tmp_path``.

    settings_store caches the loaded dict at module level and tracks
    whether migration has already run; each test wants a clean slate.
    Patching the override file path is more honest than monkeypatching
    the home directory.
    """
    settings_path = tmp_path / "settings.json"
    import meeting_scribe.server_support.settings_store as store

    monkeypatch.setattr(store, "SETTINGS_OVERRIDE_FILE", settings_path)
    monkeypatch.setattr(store, "_settings_cache", None)
    monkeypatch.setattr(store, "_settings_cache_mtime", 0.0)
    monkeypatch.setattr(store, "_legacy_migration_attempted", False)
    return store, settings_path


def _write_settings(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2))


def test_migration_moves_legacy_when_new_key_empty(fresh_settings_store) -> None:
    store, path = fresh_settings_store
    _write_settings(path, {"audio_meeting_sink_node": "bluez_output.42"})

    result = store._load_settings_override()

    assert result["audio_admin_tts_sink_node"] == "bluez_output.42"
    assert "audio_meeting_sink_node" not in result
    # Backup breadcrumb has been retired - no live caller read it.
    assert "audio_admin_tts_sink_node_legacy_backup" not in result

    # And it's persisted, not just in-memory:
    on_disk = json.loads(path.read_text())
    assert on_disk["audio_admin_tts_sink_node"] == "bluez_output.42"
    assert "audio_meeting_sink_node" not in on_disk


def test_migration_keeps_new_key_when_both_present(fresh_settings_store) -> None:
    store, path = fresh_settings_store
    _write_settings(
        path,
        {
            "audio_meeting_sink_node": "bluez_output.OLD",
            "audio_admin_tts_sink_node": "bluez_output.NEW",
        },
    )

    result = store._load_settings_override()

    assert result["audio_admin_tts_sink_node"] == "bluez_output.NEW"
    assert "audio_meeting_sink_node" not in result
    assert "audio_admin_tts_sink_node_legacy_backup" not in result


def test_legacy_key_migration_is_noop_without_legacy_key(fresh_settings_store) -> None:
    """Legacy sink-key migration doesn't fire without the legacy key.

    Note (PR1.I): the ``tts_enabled`` migration DOES fire here because
    a sink is configured and ``tts_enabled`` is missing - the upgrade
    path preserves auto-engage behavior. This test pins both
    properties: legacy key untouched + tts_enabled set to True.
    """
    store, path = fresh_settings_store
    _write_settings(path, {"audio_admin_tts_sink_node": "alsa_output.poly"})

    result = store._load_settings_override()

    assert result["audio_admin_tts_sink_node"] == "alsa_output.poly"
    assert "audio_admin_tts_sink_node_legacy_backup" not in result
    # PR1.I: tts_enabled migration fires (sink present, no opt-in yet).
    assert result["tts_enabled"] is True
    # File reflects the migration write:
    on_disk = json.loads(path.read_text())
    assert on_disk == {
        "audio_admin_tts_sink_node": "alsa_output.poly",
        "tts_enabled": True,
    }


def test_migration_is_idempotent_within_process(fresh_settings_store) -> None:
    store, path = fresh_settings_store
    _write_settings(path, {"audio_meeting_sink_node": "alsa_output.legacy"})

    first = store._load_settings_override()
    # Force cache miss so we re-enter the load path. The migration flag
    # at module level should prevent a second migration pass.
    store._settings_cache_mtime = -1.0
    second = store._load_settings_override()

    assert first == second
    assert "audio_meeting_sink_node" not in second


def test_migration_preserves_existing_backup_data(fresh_settings_store) -> None:
    """A pre-existing backup key from an earlier release stays put.

    Older settings.json files may carry the (now-retired) breadcrumb.
    Migration should not touch it - only the active legacy sink key
    is the migration target.
    """
    store, path = fresh_settings_store
    _write_settings(
        path,
        {
            "audio_admin_tts_sink_node": "alsa_output.current",
            "audio_admin_tts_sink_node_legacy_backup": "alsa_output.first_legacy",
        },
    )

    result = store._load_settings_override()

    assert result["audio_admin_tts_sink_node"] == "alsa_output.current"
    # The pre-existing backup is preserved as-is (we don't actively
    # clean it up; rollback artifact, harmless).
    assert result["audio_admin_tts_sink_node_legacy_backup"] == "alsa_output.first_legacy"


def test_migration_handles_empty_legacy_value(fresh_settings_store) -> None:
    """An empty legacy value carries no information; just drop the key."""
    store, path = fresh_settings_store
    _write_settings(path, {"audio_meeting_sink_node": ""})

    result = store._load_settings_override()

    assert "audio_meeting_sink_node" not in result
    assert "audio_admin_tts_sink_node_legacy_backup" not in result
