"""Tests for the runtime-override layering and dry-run reconcile evaluation
introduced in PR1.B.

Background: ``reconcile_audio_routing`` used to silently mutate
``settings.json`` when it detected a collision that would dual-render
the same language to one speaker. PR1.C will switch that path to a
runtime-only override; PR1.E uses ``evaluate_route_dry_run`` to make
``audio route restore`` transactional. Both depend on the primitives
this test suite covers:

  * ``get_routing_settings`` layers ``state.audio_route_runtime_override``
    over the persisted dict - without writing anything.
  * ``evaluate_route_dry_run(candidate)`` reports the post-reconcile
    effective route without any disk write, state mutation, or live
    audio reconfiguration.
"""

from __future__ import annotations

import pytest

from meeting_scribe.audio import audio_routing
from meeting_scribe.audio.audio_routing import (
    SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE,
    SETTINGS_AUDIO_MEETING_MIC_ACTIVE,
    SETTINGS_AUDIO_MEETING_MIC_DISCRIMINATOR,
    SETTINGS_AUDIO_MEETING_MIC_NODE,
    SETTINGS_AUDIO_MEETING_MIC_STABLE_ID,
    SETTINGS_AUDIO_ROOM_TTS_SINK_NODE,
)
from meeting_scribe.runtime import state as _state

# ── runtime override layering ──────────────────────────────────────


@pytest.fixture(autouse=True)
def _clear_runtime_override():
    """Each test starts with no override so previous test failures don't leak."""
    _state.audio_route_runtime_override = None
    yield
    _state.audio_route_runtime_override = None


def _persisted(**kw):
    """Convenience: build a settings dict using the SETTINGS_AUDIO_* keys."""
    base = {
        SETTINGS_AUDIO_MEETING_MIC_NODE: kw.pop("mic_node", "the-mic"),
        SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE: kw.pop("admin_sink", "admin-sink"),
        SETTINGS_AUDIO_ROOM_TTS_SINK_NODE: kw.pop("room_sink", "room-sink"),
        SETTINGS_AUDIO_MEETING_MIC_ACTIVE: kw.pop("mic_active", True),
        SETTINGS_AUDIO_MEETING_MIC_STABLE_ID: kw.pop("mic_stable_id", ""),
        SETTINGS_AUDIO_MEETING_MIC_DISCRIMINATOR: kw.pop("mic_discriminator", None),
    }
    base.update(kw)
    return base


def test_get_routing_settings_returns_persisted_when_no_override():
    """With no runtime override set, the projection equals the persisted dict."""
    settings = _persisted()
    out = audio_routing.get_routing_settings(settings)
    assert out["mic_node"] == "the-mic"
    assert out["admin_sink_node"] == "admin-sink"
    assert out["room_sink_node"] == "room-sink"
    assert out["mic_active"] is True


def test_runtime_override_masks_admin_sink():
    """The override sets admin_sink_node to "" without touching settings.json."""
    settings = _persisted(admin_sink="bt-poly-sink")
    _state.audio_route_runtime_override = {"admin_sink_node": ""}

    out = audio_routing.get_routing_settings(settings)
    assert out["admin_sink_node"] == ""
    # The persisted dict the caller passed in must NOT have been mutated.
    assert settings[SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE] == "bt-poly-sink"


def test_runtime_override_only_masks_overridable_keys():
    """Override entries for non-routing keys are ignored - guards against accidental scope creep."""
    settings = _persisted()
    _state.audio_route_runtime_override = {
        "admin_sink_node": "",
        "wifi_regdomain": "ZZ",  # not a routing key
        "made_up_key": "value",
    }

    out = audio_routing.get_routing_settings(settings)
    assert out["admin_sink_node"] == ""
    assert "wifi_regdomain" not in out
    assert "made_up_key" not in out


def test_get_routing_settings_does_not_write_anything(tmp_path, monkeypatch):
    """No XDG_CONFIG_HOME write happens during pure read."""
    from meeting_scribe.server_support import settings_store

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    settings_store._reset_for_tests()
    # Call the projection - no persist must happen.
    audio_routing.get_routing_settings(_persisted())
    assert not (tmp_path / "meeting-scribe" / "settings.json").exists()


# ── dry-run reconcile ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_dry_run_no_collision_returns_candidate_unchanged(monkeypatch):
    """A clean candidate (no collision, mic node present) round-trips byte-for-byte."""

    async def fake_enum():
        return {"sources": [{"node_name": "the-mic", "stable_id": "id"}], "sinks": []}

    monkeypatch.setattr(audio_routing, "enumerate_audio_devices", fake_enum)

    candidate = _persisted(
        admin_sink="device-a",
        room_sink="device-b",
        room_tts_language="ja",
        admin_tts_language="en",
    )
    out = await audio_routing.evaluate_route_dry_run(candidate)
    assert out == candidate


@pytest.mark.asyncio
async def test_dry_run_collision_blanks_admin_sink(monkeypatch):
    """Same physical device + room covers admin lang → admin sink blanks in returned dict."""

    async def fake_enum():
        return {"sources": [{"node_name": "the-mic", "stable_id": "id"}], "sinks": []}

    monkeypatch.setattr(audio_routing, "enumerate_audio_devices", fake_enum)

    # Same node name on admin + room, room language "all" → collide.
    candidate = _persisted(
        admin_sink="alsa_output.usb-foo",
        room_sink="alsa_output.usb-foo",
        room_tts_language="all",
        admin_tts_language="en",
    )
    out = await audio_routing.evaluate_route_dry_run(candidate)
    assert out[SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE] == ""
    assert out[SETTINGS_AUDIO_ROOM_TTS_SINK_NODE] == "alsa_output.usb-foo"
    # And the candidate the caller passed must not have been mutated.
    assert candidate[SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE] == "alsa_output.usb-foo"


@pytest.mark.asyncio
async def test_dry_run_collision_with_different_languages_does_not_blank(monkeypatch):
    """Same speaker + non-overlapping languages → intentional bilingual, no blank."""

    async def fake_enum():
        return {"sources": [{"node_name": "the-mic", "stable_id": "id"}], "sinks": []}

    monkeypatch.setattr(audio_routing, "enumerate_audio_devices", fake_enum)

    candidate = _persisted(
        admin_sink="alsa_output.usb-foo",
        room_sink="alsa_output.usb-foo",
        room_tts_language="ja",
        admin_tts_language="en",
    )
    out = await audio_routing.evaluate_route_dry_run(candidate)
    assert out == candidate


@pytest.mark.asyncio
async def test_dry_run_rebinds_mic_when_node_drifts(monkeypatch):
    """If persisted node name is gone but stable_id resolves uniquely, rebind in returned dict."""

    async def fake_enum():
        return {
            "sources": [
                {
                    "node_name": "alsa_input.usb-sp325-DRIFTED",
                    "stable_id": "usb:sp325",
                    "discriminator": None,
                }
            ],
            "sinks": [],
        }

    monkeypatch.setattr(audio_routing, "enumerate_audio_devices", fake_enum)

    candidate = _persisted(
        mic_node="alsa_input.usb-sp325-OLD",
        mic_stable_id="usb:sp325",
        admin_sink="x",
        room_sink="y",
    )
    out = await audio_routing.evaluate_route_dry_run(candidate)
    assert out[SETTINGS_AUDIO_MEETING_MIC_NODE] == "alsa_input.usb-sp325-DRIFTED"


@pytest.mark.asyncio
async def test_dry_run_does_not_rebind_when_mic_inactive(monkeypatch):
    """mic_active=False short-circuits the rebind step entirely (skips pw-dump)."""

    enum_calls = []

    async def fake_enum():
        enum_calls.append(1)
        return {"sources": [], "sinks": []}

    monkeypatch.setattr(audio_routing, "enumerate_audio_devices", fake_enum)

    candidate = _persisted(mic_node="some-mic", mic_active=False, admin_sink="", room_sink="")
    out = await audio_routing.evaluate_route_dry_run(candidate)
    assert out == candidate
    assert enum_calls == []


@pytest.mark.asyncio
async def test_dry_run_writes_nothing_to_disk(tmp_path, monkeypatch):
    """Even on the collision path, the settings.json file must not be created."""
    from meeting_scribe.server_support import settings_store

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    settings_store._reset_for_tests()

    async def fake_enum():
        return {"sources": [{"node_name": "the-mic", "stable_id": "id"}], "sinks": []}

    monkeypatch.setattr(audio_routing, "enumerate_audio_devices", fake_enum)

    candidate = _persisted(
        admin_sink="alsa_output.usb-foo",
        room_sink="alsa_output.usb-foo",
        room_tts_language="all",
    )
    await audio_routing.evaluate_route_dry_run(candidate)

    settings_path = tmp_path / "meeting-scribe" / "settings.json"
    assert not settings_path.exists(), "dry-run wrote to settings.json"
    snapshots = tmp_path / "meeting-scribe" / "route-snapshots"
    assert not snapshots.exists(), "dry-run created a snapshot"


@pytest.mark.asyncio
async def test_dry_run_does_not_touch_runtime_override(monkeypatch):
    """The override field is read-only from the dry-run's perspective."""

    async def fake_enum():
        return {"sources": [{"node_name": "the-mic", "stable_id": "id"}], "sinks": []}

    monkeypatch.setattr(audio_routing, "enumerate_audio_devices", fake_enum)

    _state.audio_route_runtime_override = {"admin_sink_node": "STAYS-PUT"}
    candidate = _persisted()
    await audio_routing.evaluate_route_dry_run(candidate)
    assert _state.audio_route_runtime_override == {"admin_sink_node": "STAYS-PUT"}


@pytest.mark.asyncio
async def test_dry_run_preserves_all_keys(monkeypatch):
    """The returned dict has exactly the same key set as the candidate - no additions, no deletions."""

    async def fake_enum():
        return {"sources": [{"node_name": "the-mic", "stable_id": "id"}], "sinks": []}

    monkeypatch.setattr(audio_routing, "enumerate_audio_devices", fake_enum)

    candidate = _persisted(custom_key="custom-value", admin_sink="x", room_sink="y")
    out = await audio_routing.evaluate_route_dry_run(candidate)
    assert set(out.keys()) == set(candidate.keys())
    assert out["custom_key"] == "custom-value"
