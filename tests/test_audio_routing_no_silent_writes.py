"""PR1.C contract tests: background reconcile paths NEVER mutate the route keys.

Background: the May-2026 audio-routing outage was caused by
``audio_routing.reconcile_audio_routing`` silently rewriting
``settings.json`` to blank ``audio_admin_tts_sink_node`` when it
detected a collision, plus ``bt.reconcile_connected_audio_outputs``
silently overwriting that same key with a BT-resolved sink. Both paths
ran without an operator action and without any UX surface, so the
operator's saved configuration could vanish between server restarts
with no warning.

After PR1.C:

  * The collision self-heal in ``reconcile_audio_routing`` snapshots
    the route bundle, sets a runtime override (in-memory only), emits
    an ``audio_route_runtime_overridden`` admin notification, and
    leaves the **route keys** in ``settings.json`` unchanged.
  * ``reconcile_connected_audio_outputs`` emits a
    ``bt_sink_suggestion`` notification per BT MAC and never writes
    to the route keys.

The contract is on the *route keys* (``ROUTE_BUNDLE_KEYS``), not the
whole file: the admin_notifications mechanism stores its rows under a
sibling key in settings.json, so emitting a notification does cause a
file write - but it must not touch ``audio_meeting_mic_*`` or
``audio_*_tts_sink_node``. These tests pin that key-level invariant
explicitly.
"""

from __future__ import annotations

import json

import pytest

from meeting_scribe.audio import audio_routing
from meeting_scribe.audio.audio_routing import (
    SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE,
    SETTINGS_AUDIO_ROOM_TTS_SINK_NODE,
)
from meeting_scribe.runtime import state as _state
from meeting_scribe.server_support import settings_store


@pytest.fixture
def isolated_settings(tmp_path, monkeypatch):
    """Per-test settings.json under a tmp XDG_CONFIG_HOME, with caches reset."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    settings_store._reset_for_tests()
    _state.audio_route_runtime_override = None
    _state.pending_admin_notifications = {}
    yield tmp_path
    _state.audio_route_runtime_override = None
    _state.pending_admin_notifications = {}
    settings_store._reset_for_tests()


def _seed(home, payload):
    settings_dir = home / "meeting-scribe"
    settings_dir.mkdir(parents=True, exist_ok=True)
    path = settings_dir / "settings.json"
    path.write_text(json.dumps(payload, indent=2) + "\n")
    return path


@pytest.mark.asyncio
async def test_reconcile_collision_does_not_mutate_settings_json(isolated_settings, monkeypatch):
    """Boot reconcile against a colliding route MUST leave settings.json untouched."""
    seed_payload = {
        "audio_meeting_mic_node": "alsa_input.usb-foo.input-0",
        "audio_meeting_mic_active": True,
        "audio_admin_tts_sink_node": "alsa_output.usb-foo.output-0",
        "audio_room_tts_sink_node": "alsa_output.usb-foo.output-0",
        "admin_tts_language": "en",
        "room_tts_language": "all",  # covers admin → collision
        "audio_meeting_mic_stable_id": "",
        "audio_meeting_mic_discriminator": None,
    }
    settings_path = _seed(isolated_settings, seed_payload)

    # Stub all the side-effecting reconcile dependencies so the test
    # exercises only the collision-self-heal branch.
    async def fake_enum():
        return {"sources": [], "sinks": []}

    monkeypatch.setattr(audio_routing, "enumerate_audio_devices", fake_enum)

    async def fake_reconcile_mic(**kw):
        return {"ok": True, "error_message": None, "status": "ok"}

    monkeypatch.setattr(audio_routing, "_reconcile_mic_with_stable_id", fake_reconcile_mic)
    monkeypatch.setattr(
        "meeting_scribe.audio.local_sink.ensure_local_sink_listener_registered",
        lambda: None,
    )

    await audio_routing.reconcile_audio_routing()

    # ── The contract ──────────────────────────────────────────────────
    # 1. Route keys byte-identical. The admin_notifications row is
    # expected to land in settings.json (that's its storage); what
    # must NOT happen is any write to a route key.
    after = json.loads(settings_path.read_text())
    for key, expected in seed_payload.items():
        assert after.get(key) == expected, f"route key {key} got mutated to {after.get(key)!r}"
    # 2. Runtime override set, masking admin sink only.
    assert _state.audio_route_runtime_override == {"admin_sink_node": ""}
    # 3. Admin notification emitted with the snapshot id.
    assert "audio_route_runtime_overridden" in _state.pending_admin_notifications
    note = _state.pending_admin_notifications["audio_route_runtime_overridden"]
    assert note["muted_field"] == "admin_sink_node"
    assert note["prior_value"] == "alsa_output.usb-foo.output-0"
    assert note["snapshot_id"]  # truthy ULID
    # 4. The snapshot bundle exists on disk under the per-instance dir.
    snapshot_path = (
        isolated_settings / "meeting-scribe" / "route-snapshots" / f"{note['snapshot_id']}.json"
    )
    assert snapshot_path.is_file()
    snapshot = json.loads(snapshot_path.read_text())
    assert snapshot["route"][SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE] == "alsa_output.usb-foo.output-0"
    assert snapshot["route"][SETTINGS_AUDIO_ROOM_TTS_SINK_NODE] == "alsa_output.usb-foo.output-0"


@pytest.mark.asyncio
async def test_reconcile_no_collision_does_not_set_runtime_override(isolated_settings, monkeypatch):
    """The override must NOT be set on a clean (non-colliding) route."""
    _seed(
        isolated_settings,
        {
            "audio_meeting_mic_node": "alsa_input.usb-foo.input-0",
            "audio_meeting_mic_active": True,
            "audio_admin_tts_sink_node": "device-A",
            "audio_room_tts_sink_node": "device-B",
            "audio_meeting_mic_stable_id": "",
        },
    )

    async def fake_reconcile_mic(**kw):
        return {"ok": True, "error_message": None, "status": "ok"}

    monkeypatch.setattr(audio_routing, "_reconcile_mic_with_stable_id", fake_reconcile_mic)
    monkeypatch.setattr(
        "meeting_scribe.audio.local_sink.ensure_local_sink_listener_registered",
        lambda: None,
    )

    await audio_routing.reconcile_audio_routing()

    assert _state.audio_route_runtime_override is None
    assert "audio_route_runtime_overridden" not in _state.pending_admin_notifications
    # And no snapshot should have been written.
    snapshot_dir = isolated_settings / "meeting-scribe" / "route-snapshots"
    assert not snapshot_dir.exists() or list(snapshot_dir.iterdir()) == []


@pytest.mark.asyncio
async def test_repeated_reconcile_does_not_spam_snapshots(isolated_settings, monkeypatch):
    """Re-running reconcile against the same colliding state still snapshots
    each time - the retention cap (PR1.A: 20 bundles) keeps disk bounded.

    This is the looser contract: we accept that each reconcile snapshots,
    but the retention prune (covered in test_snapshot_xdg_isolation.py)
    means the directory can't grow without bound. What we MUST guarantee
    here is that settings.json itself stays untouched across all those
    reconciles - the original outage was from accumulating disk writes.
    """
    seed_payload = {
        "audio_admin_tts_sink_node": "shared",
        "audio_room_tts_sink_node": "shared",
        "audio_meeting_mic_node": "x",
        "audio_meeting_mic_active": True,
        "room_tts_language": "all",
    }
    settings_path = _seed(isolated_settings, seed_payload)

    async def fake_reconcile_mic(**kw):
        return {"ok": True, "error_message": None, "status": "ok"}

    monkeypatch.setattr(audio_routing, "_reconcile_mic_with_stable_id", fake_reconcile_mic)
    monkeypatch.setattr(
        "meeting_scribe.audio.local_sink.ensure_local_sink_listener_registered",
        lambda: None,
    )

    for _ in range(5):
        await audio_routing.reconcile_audio_routing()

    # Route keys byte-identical across all 5 reconciles.
    after = json.loads(settings_path.read_text())
    for key, expected in seed_payload.items():
        assert after.get(key) == expected, f"route key {key} mutated after 5 reconciles"
