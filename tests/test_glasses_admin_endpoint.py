"""Tests for the glasses TTS control surface in routes/admin_audio.py -
POST/GET /api/admin/audio/glasses and apply_glasses_core.

Mirrors test_admin_audio_api.py's app-building + patch style: settings
persistence and reconcile are mocked so no real PipeWire/settings-file
IO happens.
"""

from __future__ import annotations

import json
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.testclient import TestClient


def _build_app(*, admin_ok: bool = True) -> FastAPI:
    from meeting_scribe.routes import admin_audio as admin_audio_mod

    if admin_ok:
        admin_audio_mod._require_admin_response = lambda req: None
    else:
        admin_audio_mod._require_admin_response = lambda req: JSONResponse(
            {"error": "admin required"}, status_code=403
        )
    app = FastAPI()
    app.include_router(admin_audio_mod.router)
    return app


def test_glasses_get_requires_admin() -> None:
    app = _build_app(admin_ok=False)
    with TestClient(app, base_url="http://test") as client:
        resp = client.get("/api/admin/audio/glasses")
    assert resp.status_code == 403


def test_glasses_post_requires_admin() -> None:
    app = _build_app(admin_ok=False)
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/audio/glasses", json={"enabled": True})
    assert resp.status_code == 403


def test_glasses_post_persists_all_three_fields_and_reconciles() -> None:
    captured: dict[str, Any] = {}

    def fake_save(overrides: dict[str, Any]) -> None:
        captured.update(overrides)

    fake_reconcile = AsyncMock(return_value={"ok": True})

    app = _build_app(admin_ok=True)
    with (
        patch("meeting_scribe.routes.admin_audio._save_settings_override", fake_save),
        # _load_settings_override is mocked, not a real store, so the
        # return value must already reflect what the fake save "persisted"
        # for _glasses_payload's post-save read to see it.
        patch(
            "meeting_scribe.routes.admin_audio_helpers._load_settings_override",
            return_value={
                "glasses_tts_enabled": True,
                "audio_glasses_tts_sink_node": "bluez_output.X",
                "glasses_tts_language": "en",
            },
        ),
        patch(
            "meeting_scribe.audio.audio_routing.reconcile_audio_routing",
            fake_reconcile,
        ),
        patch(
            "meeting_scribe.audio.local_sink.should_enable_glasses_sink",
            return_value=True,
        ),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post(
            "/api/admin/audio/glasses",
            json={"enabled": True, "sink_node": "bluez_output.X", "language": "en"},
        )

    assert resp.status_code == 200, resp.text
    assert captured["glasses_tts_enabled"] is True
    assert captured["audio_glasses_tts_sink_node"] == "bluez_output.X"
    assert captured["glasses_tts_language"] == "en"
    fake_reconcile.assert_awaited_once()

    body = resp.json()
    assert body["ok"] is True
    assert body["enabled"] is True
    assert body["sink_node"] == "bluez_output.X"
    assert body["language"] == "en"
    assert body["listener_active"] is True


def test_glasses_post_partial_patch_only_touches_provided_keys() -> None:
    captured: dict[str, Any] = {}

    def fake_save(overrides: dict[str, Any]) -> None:
        captured.update(overrides)

    app = _build_app(admin_ok=True)
    with (
        patch("meeting_scribe.routes.admin_audio._save_settings_override", fake_save),
        patch(
            "meeting_scribe.routes.admin_audio_helpers._load_settings_override",
            return_value={
                "glasses_tts_enabled": True,
                "audio_glasses_tts_sink_node": "bluez_output.X",
            },
        ),
        patch(
            "meeting_scribe.audio.audio_routing.reconcile_audio_routing",
            new=AsyncMock(return_value={"ok": True}),
        ),
        patch(
            "meeting_scribe.audio.local_sink.should_enable_glasses_sink",
            return_value=False,
        ),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/audio/glasses", json={"enabled": False})

    assert resp.status_code == 200
    assert captured == {"glasses_tts_enabled": False}


def test_glasses_post_rejects_invalid_language() -> None:
    app = _build_app(admin_ok=True)
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/audio/glasses", json={"language": "not-a-real-lang"})
    assert resp.status_code == 400
    assert "language" in resp.json()["error"]


def test_glasses_post_rejects_non_bool_enabled() -> None:
    app = _build_app(admin_ok=True)
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/audio/glasses", json={"enabled": "yes"})
    assert resp.status_code == 400


def test_glasses_post_rejects_non_string_sink_node() -> None:
    app = _build_app(admin_ok=True)
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/audio/glasses", json={"sink_node": 123})
    assert resp.status_code == 400


def test_glasses_post_rejects_empty_body() -> None:
    app = _build_app(admin_ok=True)
    with TestClient(app, base_url="http://test") as client:
        resp = client.post("/api/admin/audio/glasses", json={})
    assert resp.status_code == 400


def test_glasses_post_reports_500_when_reconcile_raises() -> None:
    async def boom() -> dict[str, Any]:
        raise RuntimeError("reconcile boom")

    app = _build_app(admin_ok=True)
    with (
        patch("meeting_scribe.routes.admin_audio._save_settings_override", lambda _u: None),
        patch(
            "meeting_scribe.routes.admin_audio_helpers._load_settings_override",
            return_value={},
        ),
        patch(
            "meeting_scribe.audio.audio_routing.reconcile_audio_routing",
            boom,
        ),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/audio/glasses", json={"enabled": True})

    assert resp.status_code == 500
    body = resp.json()
    assert body["error"] == "reconcile_audio_routing"
    assert "reconcile boom" not in str(body)


def test_glasses_get_returns_effective_state() -> None:
    app = _build_app(admin_ok=True)
    with (
        patch(
            "meeting_scribe.routes.admin_audio_helpers._load_settings_override",
            return_value={
                "glasses_tts_enabled": True,
                "audio_glasses_tts_sink_node": "bluez_output.Y",
                "glasses_tts_language": "ja",
            },
        ),
        patch(
            "meeting_scribe.audio.local_sink.should_enable_glasses_sink",
            return_value=True,
        ),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.get("/api/admin/audio/glasses")

    assert resp.status_code == 200
    body = resp.json()
    assert body == {
        "ok": True,
        "enabled": True,
        "sink_node": "bluez_output.Y",
        "language": "ja",
        "listener_active": True,
        "display_enabled": False,
    }


def test_glasses_get_defaults_when_unset() -> None:
    app = _build_app(admin_ok=True)
    with (
        patch(
            "meeting_scribe.routes.admin_audio_helpers._load_settings_override",
            return_value={},
        ),
        patch(
            "meeting_scribe.audio.local_sink.should_enable_glasses_sink",
            return_value=False,
        ),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.get("/api/admin/audio/glasses")

    assert resp.status_code == 200
    body = resp.json()
    assert body["enabled"] is False
    assert body["sink_node"] == ""
    assert body["language"] == "en"
    assert body["listener_active"] is False


def test_apply_glasses_core_rejects_non_dict_body() -> None:
    import asyncio

    from meeting_scribe.routes.admin_audio import apply_glasses_core

    resp = asyncio.run(apply_glasses_core(["not", "a", "dict"]))
    assert resp.status_code == 400


# ── GET /api/admin/audio/glasses/status ──────────────────────────────
#
# Truthful connection status: distinct from _glasses_payload's
# listener_active (settings-permit-registration only). Each probe is
# independently mocked here the way apply_glasses_core's tests mock
# settings/reconcile, so no real PipeWire/bluetoothctl/systemctl runs.


def test_glasses_status_requires_admin() -> None:
    app = _build_app(admin_ok=False)
    with TestClient(app, base_url="http://test") as client:
        resp = client.get("/api/admin/audio/glasses/status")
    assert resp.status_code == 403


def test_glasses_status_payload_shape_all_signals_true(monkeypatch) -> None:
    from meeting_scribe.runtime import state

    # No live meeting in this test - presentation_available must read False
    # regardless of what a contaminating prior test left behind.
    monkeypatch.setattr(state, "current_meeting", None)
    monkeypatch.setattr(state, "slide_job_runner", None)

    app = _build_app(admin_ok=True)
    with (
        patch(
            "meeting_scribe.routes.admin_audio_helpers._load_settings_override",
            return_value={"audio_glasses_tts_sink_node": "bluez_output.AA_BB_CC_DD_EE_FF.1"},
        ),
        patch(
            "meeting_scribe.audio.audio_routing.enumerate_audio_devices",
            new=AsyncMock(
                return_value={
                    "sources": [],
                    "sinks": [{"node_name": "bluez_output.AA_BB_CC_DD_EE_FF.1"}],
                }
            ),
        ),
        patch(
            "meeting_scribe.glasses_display._resolve_glasses_mac",
            return_value="AA:BB:CC:DD:EE:FF",
        ),
        patch(
            "meeting_scribe.routes.admin_audio_helpers._bt_glasses_connected",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "meeting_scribe.cli.install_service._systemctl_user",
            return_value=(0, "active", ""),
        ),
        patch("sovereignsight_hub.battery_status.read_status", return_value=None),
        patch("meeting_scribe.glasses_display._effective_presentation_mode", return_value=True),
        patch("meeting_scribe.glasses_display._effective_presentation_version", return_value=3),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.get("/api/admin/audio/glasses/status")

    assert resp.status_code == 200
    assert resp.json() == {
        "ok": True,
        "mac": "AA:BB:CC:DD:EE:FF",
        "sink_present": True,
        "bt_connected": True,
        "lens_service_active": True,
        "lens_display_mode": "both",
        "lens_brightness": 50,
        "lens_volume": 50,
        "presentation_mode": True,
        "presentation_version": 3,
        "presentation_available": False,
        "glasses": {"pct": None, "available": False, "stale": False, "age_s": None},
        "ring": {"pct": None, "available": False, "stale": False, "age_s": None},
    }


def test_glasses_status_sink_absent_from_live_pipewire() -> None:
    """A configured sink node that PipeWire no longer enumerates (unplugged
    or never paired) reads as not present, independent of the other two
    signals."""
    app = _build_app(admin_ok=True)
    with (
        patch(
            "meeting_scribe.routes.admin_audio_helpers._load_settings_override",
            return_value={"audio_glasses_tts_sink_node": "bluez_output.AA_BB_CC_DD_EE_FF.1"},
        ),
        patch(
            "meeting_scribe.audio.audio_routing.enumerate_audio_devices",
            new=AsyncMock(return_value={"sources": [], "sinks": []}),
        ),
        patch(
            "meeting_scribe.glasses_display._resolve_glasses_mac",
            return_value="AA:BB:CC:DD:EE:FF",
        ),
        patch(
            "meeting_scribe.routes.admin_audio_helpers._bt_glasses_connected",
            new=AsyncMock(return_value=False),
        ),
        patch(
            "meeting_scribe.cli.install_service._systemctl_user",
            return_value=(3, "inactive", ""),
        ),
        patch("sovereignsight_hub.battery_status.read_status", return_value=None),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.get("/api/admin/audio/glasses/status")

    body = resp.json()
    assert body["sink_present"] is False
    assert body["bt_connected"] is False
    assert body["lens_service_active"] is False


def test_glasses_status_best_effort_when_no_mac_and_probes_fail(monkeypatch) -> None:
    """No configured sink + no resolvable MAC + a systemctl failure must
    never 500 - every probe degrades to its own safe default."""
    from meeting_scribe.runtime import state

    monkeypatch.setattr(state, "current_meeting", None)
    monkeypatch.setattr(state, "slide_job_runner", None)

    app = _build_app(admin_ok=True)
    with (
        patch(
            "meeting_scribe.routes.admin_audio_helpers._load_settings_override",
            return_value={},
        ),
        patch(
            "meeting_scribe.glasses_display._resolve_glasses_mac",
            return_value=None,
        ),
        patch(
            "meeting_scribe.cli.install_service._systemctl_user",
            side_effect=RuntimeError("systemctl missing"),
        ),
        patch("sovereignsight_hub.battery_status.read_status", return_value=None),
        patch("meeting_scribe.glasses_display._effective_presentation_mode", return_value=False),
        patch("meeting_scribe.glasses_display._effective_presentation_version", return_value=0),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.get("/api/admin/audio/glasses/status")

    assert resp.status_code == 200
    body = resp.json()
    assert body == {
        "ok": True,
        "mac": None,
        "sink_present": False,
        "bt_connected": None,
        "lens_service_active": False,
        "lens_display_mode": "both",
        "lens_brightness": 50,
        "lens_volume": 50,
        "presentation_mode": False,
        "presentation_version": 0,
        "presentation_available": False,
        "glasses": {"pct": None, "available": False, "stale": False, "age_s": None},
        "ring": {"pct": None, "available": False, "stale": False, "age_s": None},
    }


def test_glasses_status_surfaces_battery_from_the_sidecar_file() -> None:
    """glasses/ring battery fields come straight from
    battery_status.describe_device, computed against a fabricated status
    record (no real sidecar, no real runtime file)."""
    app = _build_app(admin_ok=True)
    fabricated = {"glasses": {"pct": 76, "ts": 1000.0}, "ring": {"pct": 33, "ts": 1000.0}}
    with (
        patch(
            "meeting_scribe.routes.admin_audio_helpers._load_settings_override",
            return_value={},
        ),
        patch("meeting_scribe.glasses_display._resolve_glasses_mac", return_value=None),
        patch(
            "meeting_scribe.cli.install_service._systemctl_user",
            return_value=(3, "inactive", ""),
        ),
        patch("sovereignsight_hub.battery_status.read_status", return_value=fabricated),
        TestClient(app, base_url="http://test") as client,
    ):
        resp = client.get("/api/admin/audio/glasses/status")

    body = resp.json()
    assert body["glasses"]["pct"] == 76
    assert body["glasses"]["available"] is True
    assert body["ring"]["pct"] == 33
    assert body["ring"]["available"] is True


# ── presentation_available derivation ────────────────────────────────
#
# Best-effort: live meeting + active deck + (if readable) notes on that
# deck. Every case below patches the same non-presentation probes to inert
# defaults (they are not what's under test) and drives state.current_meeting
# / state.slide_job_runner via monkeypatch, which restores the real globals
# on teardown - the cross-test-contamination trap these globals are prone to.


def _fake_slide_runner(deck_id: str | None, deck_dir):
    """Minimal SlideJobRunner stand-in exposing only what
    _glasses_status_payload reads: the on-disk deck pointer and the
    canonical deck-dir path-builder."""
    return SimpleNamespace(
        get_meeting_deck_id=lambda meeting_id: deck_id,
        _deck_dir=lambda meeting_id, _deck_id: deck_dir,
    )


@contextmanager
def _status_probes():
    """The non-presentation probe patches shared by every case below,
    reducing each test to just its own current_meeting/slide_job_runner
    setup and its presentation_available assertion."""
    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "meeting_scribe.routes.admin_audio_helpers._load_settings_override",
                return_value={},
            )
        )
        stack.enter_context(
            patch("meeting_scribe.glasses_display._resolve_glasses_mac", return_value=None)
        )
        stack.enter_context(
            patch(
                "meeting_scribe.cli.install_service._systemctl_user",
                return_value=(3, "inactive", ""),
            )
        )
        stack.enter_context(
            patch("sovereignsight_hub.battery_status.read_status", return_value=None)
        )
        yield


def test_glasses_status_presentation_unavailable_with_no_live_meeting(monkeypatch) -> None:
    from meeting_scribe.runtime import state

    monkeypatch.setattr(state, "current_meeting", None)
    monkeypatch.setattr(state, "slide_job_runner", _fake_slide_runner("deck-1", None))

    app = _build_app(admin_ok=True)
    with _status_probes(), TestClient(app, base_url="http://test") as client:
        resp = client.get("/api/admin/audio/glasses/status")

    assert resp.json()["presentation_available"] is False


def test_glasses_status_presentation_unavailable_with_no_deck(monkeypatch) -> None:
    from meeting_scribe.runtime import state

    monkeypatch.setattr(state, "current_meeting", SimpleNamespace(meeting_id="m1"))
    monkeypatch.setattr(state, "slide_job_runner", _fake_slide_runner(None, None))

    app = _build_app(admin_ok=True)
    with _status_probes(), TestClient(app, base_url="http://test") as client:
        resp = client.get("/api/admin/audio/glasses/status")

    assert resp.json()["presentation_available"] is False


def test_glasses_status_presentation_unavailable_deck_with_no_notes(monkeypatch, tmp_path) -> None:
    from meeting_scribe.runtime import state

    deck_dir = tmp_path / "deck-1"
    deck_dir.mkdir()
    (deck_dir / "slide_notes.json").write_text(
        json.dumps({"notes": ["", ""], "deck_has_any_notes": False})
    )
    monkeypatch.setattr(state, "current_meeting", SimpleNamespace(meeting_id="m1"))
    monkeypatch.setattr(state, "slide_job_runner", _fake_slide_runner("deck-1", deck_dir))

    app = _build_app(admin_ok=True)
    with _status_probes(), TestClient(app, base_url="http://test") as client:
        resp = client.get("/api/admin/audio/glasses/status")

    assert resp.json()["presentation_available"] is False


def test_glasses_status_presentation_available_with_deck_and_notes(monkeypatch, tmp_path) -> None:
    from meeting_scribe.runtime import state

    deck_dir = tmp_path / "deck-1"
    deck_dir.mkdir()
    (deck_dir / "slide_notes.json").write_text(
        json.dumps({"notes": ["opening remarks"], "deck_has_any_notes": True})
    )
    monkeypatch.setattr(state, "current_meeting", SimpleNamespace(meeting_id="m1"))
    monkeypatch.setattr(state, "slide_job_runner", _fake_slide_runner("deck-1", deck_dir))

    app = _build_app(admin_ok=True)
    with _status_probes(), TestClient(app, base_url="http://test") as client:
        resp = client.get("/api/admin/audio/glasses/status")

    assert resp.json()["presentation_available"] is True


def test_glasses_status_presentation_available_falls_back_when_notes_file_missing(
    monkeypatch, tmp_path
) -> None:
    """A deck with no slide_notes.json yet (legacy deck, or a re-extraction
    race) reads as available on "deck present" alone, rather than blocking
    the toggle on a sidecar detail."""
    from meeting_scribe.runtime import state

    deck_dir = tmp_path / "deck-1"
    deck_dir.mkdir()  # no slide_notes.json written
    monkeypatch.setattr(state, "current_meeting", SimpleNamespace(meeting_id="m1"))
    monkeypatch.setattr(state, "slide_job_runner", _fake_slide_runner("deck-1", deck_dir))

    app = _build_app(admin_ok=True)
    with _status_probes(), TestClient(app, base_url="http://test") as client:
        resp = client.get("/api/admin/audio/glasses/status")

    assert resp.json()["presentation_available"] is True


def test_bt_glasses_connected_none_mac_short_circuits() -> None:
    import asyncio

    from meeting_scribe.routes.admin_audio_helpers import _bt_glasses_connected

    assert asyncio.run(_bt_glasses_connected(None)) is None


def test_bt_glasses_connected_parses_bluetoothctl_info() -> None:
    import asyncio
    from unittest.mock import AsyncMock

    from meeting_scribe.routes.admin_audio_helpers import _bt_glasses_connected

    fake_proc = type("P", (), {"returncode": 0, "stdout": "Connected: yes\n", "stderr": ""})()
    with patch("meeting_scribe.bt._run", new=AsyncMock(return_value=fake_proc)):
        assert asyncio.run(_bt_glasses_connected("AA:BB:CC:DD:EE:FF")) is True


def test_bt_glasses_connected_bluetoothctl_failure_reads_not_connected() -> None:
    import asyncio
    from unittest.mock import AsyncMock

    from meeting_scribe.routes.admin_audio_helpers import _bt_glasses_connected

    fake_proc = type("P", (), {"returncode": 1, "stdout": "", "stderr": "no such device"})()
    with patch("meeting_scribe.bt._run", new=AsyncMock(return_value=fake_proc)):
        assert asyncio.run(_bt_glasses_connected("AA:BB:CC:DD:EE:FF")) is False
