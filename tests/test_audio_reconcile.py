"""Reconcile-path coverage for ``audio_routing._reconcile_mic_with_stable_id``.

Extracted from ``test_audio_routing.py`` (module split / 1000-line ceiling).
Covers the Phase 1.2 reconcile paths: success-with-recovery + clear-on-recovery,
rebind, ambiguous-keeps-binding, not-found-keeps-binding, removed-device
migration (WS6 self-heal), and the capture-failed branches. These patch
``audio_routing.enumerate_audio_devices`` at its use site.
"""

from __future__ import annotations

import pytest

from meeting_scribe.audio.audio_routing import (
    SETTINGS_AUDIO_MEETING_MIC_DISCRIMINATOR,
    SETTINGS_AUDIO_MEETING_MIC_STABLE_ID,
    _reconcile_mic_with_stable_id,
)


@pytest.fixture
def _isolated_settings(tmp_path, monkeypatch):
    """Redirect ``settings.json`` to a tmp file so tests don't fight the
    real GB10 state. ``SETTINGS_OVERRIDE_FILE`` is a module-level Path
    constant; patch it directly + clear the mtime-keyed cache."""
    from meeting_scribe.runtime import state as _state
    from meeting_scribe.server_support import settings_store

    settings_path = tmp_path / "settings.json"
    monkeypatch.setattr(settings_store, "SETTINGS_OVERRIDE_FILE", settings_path)
    settings_store._settings_cache = None
    settings_store._settings_cache_mtime = 0.0
    _state.audio_route_status = "ok"
    _state.pending_admin_notifications = {}
    _state.server_mic_active = False
    yield settings_path
    settings_store._settings_cache = None
    settings_store._settings_cache_mtime = 0.0
    _state.audio_route_status = "ok"
    _state.pending_admin_notifications = {}
    _state.server_mic_active = False


def _make_reconcile_stub(captured: list) -> object:
    """Build an awaitable that records calls + flips ``server_mic_active``."""

    from meeting_scribe.runtime import state as _state

    async def _stub(*, mic_node: str, mic_active: bool) -> None:
        captured.append({"mic_node": mic_node, "mic_active": mic_active})
        _state.server_mic_active = bool(mic_active and mic_node)

    return _stub


@pytest.mark.asyncio
async def test_path_a_clears_failure_state_on_recovery(_isolated_settings, monkeypatch) -> None:
    """A device that came back under the same node name must clear any
    latched ``audio_route_status`` from a prior NotFound/Ambiguous run."""
    from meeting_scribe.runtime import state as _state
    from meeting_scribe.server_support import admin_notifications

    # Seed a stale failure state as if a prior reconcile had run.
    _state.audio_route_status = "unresolved"
    admin_notifications.put_notification("mic_unresolved", mic_node="alsa_input.foo")

    captured: list = []

    async def fake_enumerate() -> dict:
        return {
            "sources": [
                {
                    "node_name": "alsa_input.usb-foo-00.input-0.2",
                    "stable_id": "usb:foo",
                    "discriminator": {"port": "input-0"},
                }
            ],
            "sinks": [],
        }

    monkeypatch.setattr(
        "meeting_scribe.audio.audio_routing.enumerate_audio_devices",
        fake_enumerate,
    )

    result = await _reconcile_mic_with_stable_id(
        mic_node="alsa_input.usb-foo-00.input-0.2",
        mic_active=True,
        mic_stable_id="usb:foo",
        mic_discriminator={"port": "input-0"},
        reconcile_server_mic_fn=_make_reconcile_stub(captured),
    )

    assert result["status"] == "ok"
    assert _state.audio_route_status == "ok"
    # The stale mic_unresolved notification must be dismissed on recovery.
    active_kinds = [n["kind"] for n in admin_notifications.active_notifications()]
    assert "mic_unresolved" not in active_kinds


@pytest.mark.asyncio
async def test_path_b_rebinds_and_dismisses_stale_failure_notifications(
    _isolated_settings, monkeypatch
) -> None:
    """A successful rebind must also clear stale ambiguous/unresolved
    notifications even though it puts its own ``mic_rebound`` row."""
    from meeting_scribe.runtime import state as _state
    from meeting_scribe.server_support import admin_notifications

    _state.audio_route_status = "ambiguous"
    admin_notifications.put_notification(
        "mic_ambiguous", stable_id="usb:foo", candidates=[{"node_name": "a"}, {"node_name": "b"}]
    )

    captured: list = []

    async def fake_enumerate() -> dict:
        # mic_node stored as the old name; live device exposes the new ".3"
        # suffix. Stable_id resolves uniquely → Resolved → rebind.
        return {
            "sources": [
                {
                    "node_name": "alsa_input.usb-foo-00.input-0.3",
                    "stable_id": "usb:foo",
                    "discriminator": {"port": "input-0"},
                }
            ],
            "sinks": [],
        }

    monkeypatch.setattr(
        "meeting_scribe.audio.audio_routing.enumerate_audio_devices",
        fake_enumerate,
    )

    result = await _reconcile_mic_with_stable_id(
        mic_node="alsa_input.usb-foo-00.input-0.2",  # stale .2 suffix
        mic_active=True,
        mic_stable_id="usb:foo",
        mic_discriminator={"port": "input-0"},
        reconcile_server_mic_fn=_make_reconcile_stub(captured),
    )

    assert result["status"] == "rebound"
    assert result["rebound_from"] == "alsa_input.usb-foo-00.input-0.2"
    assert result["rebound_to"] == "alsa_input.usb-foo-00.input-0.3"
    assert _state.audio_route_status == "ok"
    active_kinds = {n["kind"] for n in admin_notifications.active_notifications()}
    # mic_rebound is the new informational row.
    assert "mic_rebound" in active_kinds
    # mic_ambiguous from before must be gone.
    assert "mic_ambiguous" not in active_kinds


@pytest.mark.asyncio
async def test_path_c_ambiguous_keeps_persisted_binding(_isolated_settings, monkeypatch) -> None:
    """Ambiguous resolution must NOT clear persisted mic_node / stable_id -
    a transient hub state shouldn't destroy the operator's configuration."""
    from meeting_scribe.runtime import state as _state
    from meeting_scribe.server_support import admin_notifications
    from meeting_scribe.server_support.settings_store import _save_settings_override

    captured: list = []

    async def fake_enumerate() -> dict:
        return {
            "sources": [
                {"node_name": "a", "stable_id": "usb:headset", "discriminator": {"port": "input"}},
                {"node_name": "b", "stable_id": "usb:headset", "discriminator": {"port": "input"}},
            ],
            "sinks": [],
        }

    monkeypatch.setattr(
        "meeting_scribe.audio.audio_routing.enumerate_audio_devices",
        fake_enumerate,
    )

    # Persist a starting binding so we can assert it survives.
    _save_settings_override(
        {
            "audio_meeting_mic_node": "old-node",
            SETTINGS_AUDIO_MEETING_MIC_STABLE_ID: "usb:headset",
            SETTINGS_AUDIO_MEETING_MIC_DISCRIMINATOR: {"port": "input"},
        }
    )

    result = await _reconcile_mic_with_stable_id(
        mic_node="old-node",
        mic_active=True,
        mic_stable_id="usb:headset",
        mic_discriminator={"port": "input"},
        reconcile_server_mic_fn=_make_reconcile_stub(captured),
    )

    assert result["status"] == "ambiguous"
    assert _state.audio_route_status == "ambiguous"
    active = admin_notifications.active_notifications()
    assert any(n["kind"] == "mic_ambiguous" for n in active)
    # Persisted binding still intact.
    from meeting_scribe.server_support.settings_store import _load_settings_override

    persisted = _load_settings_override()
    assert persisted["audio_meeting_mic_node"] == "old-node"
    assert persisted[SETTINGS_AUDIO_MEETING_MIC_STABLE_ID] == "usb:headset"


@pytest.mark.asyncio
async def test_path_d_not_found_keeps_persisted_for_transient_disconnect(
    _isolated_settings, monkeypatch
) -> None:
    """Transient USB disconnect: device gone, binding survives, reconciles
    on next call when device returns."""
    from meeting_scribe.runtime import state as _state
    from meeting_scribe.server_support import admin_notifications

    captured: list = []

    async def fake_enumerate_empty() -> dict:
        return {"sources": [], "sinks": []}

    monkeypatch.setattr(
        "meeting_scribe.audio.audio_routing.enumerate_audio_devices",
        fake_enumerate_empty,
    )

    result = await _reconcile_mic_with_stable_id(
        mic_node="alsa_input.usb-foo-00.input-0.2",
        mic_active=True,
        mic_stable_id="usb:foo",
        mic_discriminator={"port": "input-0"},
        reconcile_server_mic_fn=_make_reconcile_stub(captured),
    )

    assert result["status"] == "unresolved"
    assert _state.audio_route_status == "unresolved"
    assert any(n["kind"] == "mic_unresolved" for n in admin_notifications.active_notifications())


@pytest.mark.asyncio
async def test_removed_device_migrates_to_present_speakerphone(
    _isolated_settings, monkeypatch
) -> None:
    """The configured speakerphone was REMOVED and an SP325 is now present: the
    stale route is cleared and the SP325 is auto-seeded as mic + room sink,
    instead of dead-ending on ``unresolved`` (the WS6 Poly-removal self-heal)."""
    from meeting_scribe.runtime import state as _state
    from meeting_scribe.server_support import admin_notifications
    from meeting_scribe.server_support.settings_store import (
        _load_settings_override,
        _save_settings_override,
    )

    captured: list = []
    sp325_src = "alsa_input.usb-Dell_Inc._Dell_SP325_Speakerphone_ABC-00.pro-input-0"
    sp325_sink = "alsa_output.usb-Dell_Inc._Dell_SP325_Speakerphone_ABC-00.pro-output-0"

    async def fake_enumerate() -> dict:
        # The persisted Poly is gone; only the SP325 is present (a DIFFERENT
        # stable_id), so the device was physically swapped.
        return {
            "sources": [
                {
                    "node_name": sp325_src,
                    "description": "Dell SP325 Speakerphone",
                    "device_class": "usb",
                    "stable_id": "usb:413c:8223-ABC",
                    "discriminator": {"port": "pro-input-0"},
                }
            ],
            "sinks": [
                {
                    "node_name": sp325_sink,
                    "description": "Dell SP325 Speakerphone",
                    "device_class": "usb",
                    "stable_id": "usb:413c:8223-ABC",
                }
            ],
        }

    monkeypatch.setattr(
        "meeting_scribe.audio.audio_routing.enumerate_audio_devices",
        fake_enumerate,
    )

    # Persist a stale Poly binding whose stable_id no longer resolves.
    _save_settings_override(
        {
            "audio_meeting_mic_node": "alsa_input.usb-Poly_Sync_20-00.mono-fallback",
            SETTINGS_AUDIO_MEETING_MIC_STABLE_ID: "usb:047f:c056-POLY",
            SETTINGS_AUDIO_MEETING_MIC_DISCRIMINATOR: {"port": "mono-fallback"},
        }
    )

    result = await _reconcile_mic_with_stable_id(
        mic_node="alsa_input.usb-Poly_Sync_20-00.mono-fallback",
        mic_active=True,
        mic_stable_id="usb:047f:c056-POLY",
        mic_discriminator={"port": "mono-fallback"},
        reconcile_server_mic_fn=_make_reconcile_stub(captured),
    )

    assert result["status"] == "migrated"
    assert result["migrated_to"] == sp325_src
    assert _state.audio_route_status == "ok"
    # The capture was reconciled onto the SP325.
    assert captured and captured[-1] == {"mic_node": sp325_src, "mic_active": True}
    # The persisted route now points at the SP325 (mic + paired room sink).
    persisted = _load_settings_override()
    assert persisted["audio_meeting_mic_node"] == sp325_src
    assert persisted["audio_room_tts_sink_node"] == sp325_sink
    assert persisted[SETTINGS_AUDIO_MEETING_MIC_STABLE_ID] == "usb:413c:8223-ABC"
    # A migration banner is surfaced; the stale unresolved one is not.
    active_kinds = [n["kind"] for n in admin_notifications.active_notifications()]
    assert "mic_migrated" in active_kinds
    assert "mic_unresolved" not in active_kinds


@pytest.mark.asyncio
async def test_path_e_capture_start_failed_when_reconcile_raises(
    _isolated_settings, monkeypatch
) -> None:
    """Routing resolved but the capture process refused to start. Must
    set ``capture_failed`` status and surface the detail."""
    from meeting_scribe.runtime import state as _state
    from meeting_scribe.server_support import admin_notifications

    async def fake_enumerate() -> dict:
        return {
            "sources": [
                {
                    "node_name": "alsa_input.usb-foo-00.input-0.2",
                    "stable_id": "usb:foo",
                    "discriminator": {"port": "input-0"},
                }
            ],
            "sinks": [],
        }

    monkeypatch.setattr(
        "meeting_scribe.audio.audio_routing.enumerate_audio_devices",
        fake_enumerate,
    )

    async def boom(*, mic_node: str, mic_active: bool) -> None:
        raise RuntimeError("pw-record exec failed: ENOENT")

    result = await _reconcile_mic_with_stable_id(
        mic_node="alsa_input.usb-foo-00.input-0.2",
        mic_active=True,
        mic_stable_id="usb:foo",
        mic_discriminator={"port": "input-0"},
        reconcile_server_mic_fn=boom,
    )

    assert result["status"] == "capture_failed"
    assert "ENOENT" in result.get("detail", "")
    assert _state.audio_route_status == "capture_failed"
    assert any(
        n["kind"] == "mic_capture_failed" for n in admin_notifications.active_notifications()
    )


@pytest.mark.asyncio
async def test_path_a_capture_start_failed_when_server_mic_active_does_not_flip(
    _isolated_settings, monkeypatch
) -> None:
    """``reconcile_server_mic`` returns without raising, but
    ``state.server_mic_active`` never flips to True. Should fall to path E."""
    from meeting_scribe.runtime import state as _state

    async def fake_enumerate() -> dict:
        return {
            "sources": [
                {
                    "node_name": "alsa_input.usb-foo-00.input-0.2",
                    "stable_id": "usb:foo",
                    "discriminator": None,
                }
            ],
            "sinks": [],
        }

    monkeypatch.setattr(
        "meeting_scribe.audio.audio_routing.enumerate_audio_devices",
        fake_enumerate,
    )

    # Stub the verify helper so the test doesn't wait the full 2 s.
    async def never_flips(*, timeout_s: float = 2.0) -> bool:
        return False

    monkeypatch.setattr(
        "meeting_scribe.audio.audio_routing._verify_server_mic_started",
        never_flips,
    )

    async def silent_reconcile(*, mic_node: str, mic_active: bool) -> None:
        _state.server_mic_active = False  # capture process refused to start

    result = await _reconcile_mic_with_stable_id(
        mic_node="alsa_input.usb-foo-00.input-0.2",
        mic_active=True,
        mic_stable_id="usb:foo",
        mic_discriminator=None,
        reconcile_server_mic_fn=silent_reconcile,
    )

    assert result["status"] == "capture_failed"
    assert _state.audio_route_status == "capture_failed"


@pytest.mark.asyncio
async def test_disabled_path_clears_failure_state_and_returns_ok(
    _isolated_settings, monkeypatch
) -> None:
    """``mic_active=False`` is a deliberate disable - it should clear any
    latched failure state, not preserve it."""
    from meeting_scribe.runtime import state as _state
    from meeting_scribe.server_support import admin_notifications

    _state.audio_route_status = "unresolved"
    admin_notifications.put_notification("mic_unresolved", mic_node="x")

    captured: list = []
    result = await _reconcile_mic_with_stable_id(
        mic_node="x",
        mic_active=False,
        mic_stable_id="usb:foo",
        mic_discriminator=None,
        reconcile_server_mic_fn=_make_reconcile_stub(captured),
    )

    assert result["status"] == "ok"
    assert _state.audio_route_status == "ok"
    assert not any(
        n["kind"] == "mic_unresolved" for n in admin_notifications.active_notifications()
    )
    # Reconcile was still called so the capture process stops cleanly.
    assert captured == [{"mic_node": "x", "mic_active": False}]
