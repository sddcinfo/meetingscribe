"""PR1.E: transactional ``POST /api/admin/audio/route/restore`` endpoint.

Two-phase commit on a snapshotted route bundle:

  * Phase 1 (dry-run): ``evaluate_route_dry_run(candidate)`` →
    byte-compare effective vs candidate. On drift → 422 with NO
    settings mutation, NO runtime-override mutation, NO live audio
    reconfiguration.
  * Phase 2 (commit): persist + clear runtime override + reconcile.
    Post-commit re-run dry-run; on TOCTOU divergence, snapshot live
    state, roll back persisted state to pre-call values, return 500.

Every assertion in this file pins one of those guarantees.
"""

from __future__ import annotations

from typing import Any

import pytest
from starlette.testclient import TestClient

from meeting_scribe.audio.audio_routing import (
    SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE,
    SETTINGS_AUDIO_GLASSES_TTS_SINK_NODE,
    SETTINGS_AUDIO_MEETING_MIC_ACTIVE,
    SETTINGS_AUDIO_MEETING_MIC_NODE,
    SETTINGS_AUDIO_ROOM_TTS_SINK_NODE,
)
from meeting_scribe.runtime import state as _state
from meeting_scribe.server_support import settings_store

# Reuse the auth-bypass app builder from the existing admin_audio tests.
from tests.test_admin_audio_api import _build_app  # type: ignore[import]


def _full_bundle(**overrides: Any) -> dict[str, Any]:
    """Build a route tuple dict in the shape ROUTE_BUNDLE_KEYS expects.

    Mirrors ROUTE_BUNDLE_KEYS exactly (mic + sinks + languages + the
    glasses opt-in, since the glasses lens is routing-relevant - which
    physical output the operator wired up - not a TTS-enablement flag).
    ``tts_master_enabled`` / ``admin_tts_enabled`` / ``room_tts_enabled``
    (Phase 4) are deliberately absent: those are TTS-control state, not
    part of the route bundle - see test_restore_leaves_tts_enablement_untouched.
    """
    base = {
        SETTINGS_AUDIO_MEETING_MIC_NODE: "alsa_input.poly",
        SETTINGS_AUDIO_MEETING_MIC_ACTIVE: True,
        "audio_meeting_mic_stable_id": "usb:poly",
        "audio_meeting_mic_discriminator": None,
        SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE: "",
        SETTINGS_AUDIO_ROOM_TTS_SINK_NODE: "alsa_output.poly",
        SETTINGS_AUDIO_GLASSES_TTS_SINK_NODE: "",
        "admin_tts_language": "en",
        "room_tts_language": "ja",
        "local_sink_language": "en",
        "glasses_tts_enabled": False,
        "glasses_tts_language": "en",
    }
    base.update(overrides)
    return base


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    settings_store._reset_for_tests()
    _state.audio_route_runtime_override = None
    yield tmp_path
    settings_store._reset_for_tests()
    _state.audio_route_runtime_override = None


def _seed_settings(home, payload):
    import json

    settings_dir = home / "meeting-scribe"
    settings_dir.mkdir(parents=True, exist_ok=True)
    (settings_dir / "settings.json").write_text(json.dumps(payload, indent=2) + "\n")


def test_restore_drift_returns_422_with_zero_mutation(isolated, monkeypatch) -> None:
    """If dry-run effective ≠ candidate, return 422 + zero state changes."""
    pre_state = _full_bundle(audio_admin_tts_sink_node="DIFFERENT-admin")
    _seed_settings(isolated, pre_state)
    snapshot_id = settings_store.snapshot_route_bundle(reason="test-drift")

    # Make the dry-run return a different route from the candidate
    # (simulating: device disappeared, collision now fires, etc.).
    drifted = dict(_full_bundle())
    drifted[SETTINGS_AUDIO_MEETING_MIC_NODE] = "alsa_input.GONE"

    async def fake_dry_run(candidate):
        return drifted

    monkeypatch.setattr(
        "meeting_scribe.audio.audio_routing.evaluate_route_dry_run",
        fake_dry_run,
    )

    pre_settings_text = (isolated / "meeting-scribe" / "settings.json").read_text()
    pre_override = _state.audio_route_runtime_override

    with TestClient(_build_app(admin_ok=True), base_url="http://test") as client:
        resp = client.post(
            "/api/admin/audio/route/restore",
            json={"snapshot_id": snapshot_id},
        )

    assert resp.status_code == 422, resp.text
    body = resp.json()
    assert body["applied"] is False
    assert body["errors"][0]["code"] == "restore_drift"
    assert "diff" in body["errors"][0]
    assert (
        body["errors"][0]["diff"][SETTINGS_AUDIO_MEETING_MIC_NODE]["expected"] == "alsa_input.poly"
    )

    # Settings file untouched.
    assert (isolated / "meeting-scribe" / "settings.json").read_text() == pre_settings_text
    # Runtime override untouched.
    assert _state.audio_route_runtime_override == pre_override


def test_restore_match_returns_200_persists_clears_override(isolated, monkeypatch) -> None:
    """Dry-run-clean restore: persists candidate, clears override, returns 200.

    Setup mirrors the recovery flow: seed a known-good route, snapshot
    it, mutate persisted state to something else, then restore the
    snapshot. After restore: persisted state matches the snapshot, the
    runtime override has been cleared.
    """
    candidate = _full_bundle()
    _seed_settings(isolated, candidate)  # known-good
    snapshot_id = settings_store.snapshot_route_bundle(reason="known-good")
    # Now mess things up so we can confirm restore brings them back.
    settings_store._save_settings_override(
        {SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE: "MUTATED-AFTER-SNAPSHOT"}
    )
    # TTS-enablement (Phase 4) is control state, not routing - it must
    # sit outside ROUTE_BUNDLE_KEYS, so a route restore leaves an
    # operator's deliberate mute/track choice alone. Set it here and
    # assert below that restore doesn't touch it.
    settings_store._save_settings_override(
        {"tts_master_enabled": False, "admin_tts_enabled": True, "room_tts_enabled": False}
    )

    # Pre-set a runtime override that the restore should clear.
    _state.audio_route_runtime_override = {"admin_sink_node": ""}

    async def fake_dry_run(c):
        return c  # always matches candidate (the happy path)

    async def fake_reconcile():
        return {"ok": True, "mic": {"ok": True}, "sink": {"ok": True}}

    monkeypatch.setattr(
        "meeting_scribe.audio.audio_routing.evaluate_route_dry_run",
        fake_dry_run,
    )
    monkeypatch.setattr(
        "meeting_scribe.audio.audio_routing.reconcile_audio_routing",
        fake_reconcile,
    )

    with TestClient(_build_app(admin_ok=True), base_url="http://test") as client:
        resp = client.post(
            "/api/admin/audio/route/restore",
            json={"snapshot_id": snapshot_id},
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["applied"] is True
    assert body["effective_route"] == candidate
    assert body["snapshot_id"]  # pre-commit snapshot id

    # Runtime override cleared.
    assert _state.audio_route_runtime_override is None
    # Settings now reflect the candidate route exactly.
    persisted = settings_store._load_settings_override()
    for key, value in candidate.items():
        assert persisted.get(key) == value, f"key {key} mismatch: {persisted.get(key)} != {value}"

    # TTS-enablement keys are outside the route bundle - restore must
    # leave them exactly as they were before the call, not reset them
    # to whatever the snapshot's era happened to have (the snapshot
    # never captured them in the first place).
    assert persisted.get("tts_master_enabled") is False
    assert persisted.get("admin_tts_enabled") is True
    assert persisted.get("room_tts_enabled") is False


def test_restore_unknown_snapshot_id_returns_404(isolated) -> None:
    with TestClient(_build_app(admin_ok=True), base_url="http://test") as client:
        resp = client.post(
            "/api/admin/audio/route/restore",
            json={"snapshot_id": "nonexistent-id"},
        )
    assert resp.status_code == 404
    assert resp.json()["errors"][0]["code"] == "snapshot_not_found"


def test_restore_explicit_route_must_match_expected(isolated) -> None:
    """The {route, expected_route} body shape requires byte equality at the API edge."""
    a = _full_bundle()
    b = _full_bundle(audio_room_tts_sink_node="DIFFERENT")
    with TestClient(_build_app(admin_ok=True), base_url="http://test") as client:
        resp = client.post(
            "/api/admin/audio/route/restore",
            json={"route": a, "expected_route": b},
        )
    assert resp.status_code == 400
    assert "byte-equal" in resp.json()["error"]


def test_restore_post_commit_race_rolls_back_and_returns_500(isolated, monkeypatch) -> None:
    """If post-commit re-check disagrees, persisted state rolls back to pre-call snapshot."""
    pre_settings = _full_bundle(audio_admin_tts_sink_node="OLD-ADMIN")
    _seed_settings(isolated, pre_settings)
    snapshot_id = settings_store.snapshot_route_bundle(reason="test-race")

    candidate = _full_bundle()  # has admin_sink=""
    call_count = {"n": 0}
    raced = _full_bundle(audio_room_tts_sink_node="DEVICE-DISAPPEARED")

    async def fake_dry_run(c):
        # First call (Phase 1) returns the candidate verbatim → match.
        # Second call (post-commit) returns something different → race.
        call_count["n"] += 1
        if call_count["n"] == 1:
            return c
        return raced

    async def fake_reconcile():
        return {"ok": True, "mic": {"ok": True}, "sink": {"ok": True}}

    monkeypatch.setattr(
        "meeting_scribe.audio.audio_routing.evaluate_route_dry_run",
        fake_dry_run,
    )
    monkeypatch.setattr(
        "meeting_scribe.audio.audio_routing.reconcile_audio_routing",
        fake_reconcile,
    )

    with TestClient(_build_app(admin_ok=True), base_url="http://test") as client:
        resp = client.post(
            "/api/admin/audio/route/restore",
            json={"snapshot_id": snapshot_id},
        )

    assert resp.status_code == 500
    body = resp.json()
    assert body["applied"] is False
    assert body["errors"][0]["code"] == "restore_race"
    assert body["errors"][0]["race_snapshot_id"]  # snapshot of the live divergent state
    assert body["errors"][0]["rolled_back_to_snapshot_id"]

    # Persisted state rolled back to pre-call values.
    persisted = settings_store._load_settings_override()
    assert persisted.get(SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE) == "OLD-ADMIN"


def test_snapshots_get_lists_newest_first(isolated) -> None:
    _seed_settings(isolated, _full_bundle())
    first = settings_store.snapshot_route_bundle(reason="first")
    second = settings_store.snapshot_route_bundle(reason="second")
    third = settings_store.snapshot_route_bundle(reason="third")

    with TestClient(_build_app(admin_ok=True), base_url="http://test") as client:
        resp = client.get("/api/admin/audio/route/snapshots")
    assert resp.status_code == 200
    snaps = resp.json()["snapshots"]
    ids_in_order = [s["id"] for s in snaps]
    assert ids_in_order == [third, second, first]


def test_runtime_override_endpoint_reflects_state(isolated) -> None:
    _state.audio_route_runtime_override = {"admin_sink_node": ""}
    with TestClient(_build_app(admin_ok=True), base_url="http://test") as client:
        resp = client.get("/api/admin/audio/route/runtime-override")
    assert resp.status_code == 200
    assert resp.json()["runtime_override"] == {"admin_sink_node": ""}
