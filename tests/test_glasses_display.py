"""Tests for meeting_scribe.glasses_display - the INMO GO3 lens-display
systemd reconcile.

Fully offline: settings, meeting state, splat radio ownership, and the
systemctl call are all mocked. Nothing here touches a real settings file,
PipeWire, BlueZ, or spawns a real systemctl process.
"""

from __future__ import annotations

import asyncio
import contextlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import meeting_scribe.glasses_display as gd
from meeting_scribe.glasses_display import (
    GLASSES_UNIT,
    SETTINGS_GLASSES_DISPLAY_ENABLED,
    _effective_glasses_display_enabled,
    _mac_from_configured_sink,
    _regenerate_glasses_unit,
    _resolve_glasses_mac,
    ensure_glasses_display_registered,
    ensure_glasses_display_running,
    glasses_audio_connector_loop,
    glasses_watchdog_loop,
    read_glasses_audio_status,
    start_glasses_watchdog,
    stop_glasses_watchdog,
)

_SINK_KEY = "audio_glasses_tts_sink_node"
_SINK_NODE = "bluez_output.0C_86_29_CB_0C_B0.1"
_SINK_MAC = "0C:86:29:CB:0C:B0"


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _stub_regenerate_glasses_unit():
    """Keep the reconcile tests off real unit-file IO / systemctl.

    ``ensure_glasses_display_registered`` now regenerates the unit first (so a
    changed INMO_MAC takes effect) via the in-module ``_regenerate_glasses_unit``
    name; stub that name so the reconcile tests exercise only the start/stop
    decision. The dedicated regeneration tests below call the function through
    the module-level import binding, which this patch leaves untouched, so they
    still run the real implementation against mocked install helpers.
    """
    with patch("meeting_scribe.glasses_display._regenerate_glasses_unit") as mock:
        yield mock


# ── ensure_glasses_display_registered ───────────────────────────────────


def test_reconcile_starts_when_enabled_recording_not_splat_mac_resolvable():
    fake_systemctl = MagicMock(return_value=(0, "", ""))
    with (
        patch(
            "meeting_scribe.glasses_display._load_settings_override",
            return_value={SETTINGS_GLASSES_DISPLAY_ENABLED: True},
        ),
        patch("meeting_scribe.glasses_display._resolve_glasses_mac", return_value=_SINK_MAC),
        patch("meeting_scribe.radio_claim.splat_owns_radio", return_value=False),
        patch("meeting_scribe.cli.install_service._systemctl_user", fake_systemctl),
        patch("meeting_scribe.runtime.state.current_meeting", object()),
    ):
        _run(ensure_glasses_display_registered())

    fake_systemctl.assert_called_once_with("start", GLASSES_UNIT)


def test_reconcile_stops_when_setting_is_off():
    fake_systemctl = MagicMock(return_value=(0, "", ""))
    with (
        patch(
            "meeting_scribe.glasses_display._load_settings_override",
            return_value={SETTINGS_GLASSES_DISPLAY_ENABLED: False},
        ),
        patch("meeting_scribe.glasses_display._resolve_glasses_mac", return_value=_SINK_MAC),
        patch("meeting_scribe.radio_claim.splat_owns_radio", return_value=False),
        patch("meeting_scribe.cli.install_service._systemctl_user", fake_systemctl),
        patch("meeting_scribe.runtime.state.current_meeting", object()),
    ):
        _run(ensure_glasses_display_registered())

    fake_systemctl.assert_called_once_with("stop", GLASSES_UNIT)


def test_reconcile_stops_when_no_meeting_recording():
    fake_systemctl = MagicMock(return_value=(0, "", ""))
    with (
        patch(
            "meeting_scribe.glasses_display._load_settings_override",
            return_value={SETTINGS_GLASSES_DISPLAY_ENABLED: True},
        ),
        patch("meeting_scribe.glasses_display._resolve_glasses_mac", return_value=_SINK_MAC),
        patch("meeting_scribe.radio_claim.splat_owns_radio", return_value=False),
        patch("meeting_scribe.cli.install_service._systemctl_user", fake_systemctl),
        patch("meeting_scribe.runtime.state.current_meeting", None),
    ):
        _run(ensure_glasses_display_registered())

    fake_systemctl.assert_called_once_with("stop", GLASSES_UNIT)


def test_reconcile_stops_when_mac_unresolvable():
    fake_systemctl = MagicMock(return_value=(0, "", ""))
    with (
        patch(
            "meeting_scribe.glasses_display._load_settings_override",
            return_value={SETTINGS_GLASSES_DISPLAY_ENABLED: True},
        ),
        patch("meeting_scribe.glasses_display._resolve_glasses_mac", return_value=None),
        patch("meeting_scribe.radio_claim.splat_owns_radio", return_value=False),
        patch("meeting_scribe.cli.install_service._systemctl_user", fake_systemctl),
        patch("meeting_scribe.runtime.state.current_meeting", object()),
    ):
        _run(ensure_glasses_display_registered())

    fake_systemctl.assert_called_once_with("stop", GLASSES_UNIT)


def test_reconcile_skips_start_when_splat_owns_radio():
    """Even fully eligible (enabled + recording + mac resolvable), splat
    ownership of the shared radio must stand the unit down, not start it."""
    fake_systemctl = MagicMock(return_value=(0, "", ""))
    with (
        patch(
            "meeting_scribe.glasses_display._load_settings_override",
            return_value={SETTINGS_GLASSES_DISPLAY_ENABLED: True},
        ),
        patch("meeting_scribe.glasses_display._resolve_glasses_mac", return_value=_SINK_MAC),
        patch("meeting_scribe.radio_claim.splat_owns_radio", return_value=True),
        patch("meeting_scribe.cli.install_service._systemctl_user", fake_systemctl),
        patch("meeting_scribe.runtime.state.current_meeting", object()),
    ):
        _run(ensure_glasses_display_registered())

    fake_systemctl.assert_called_once_with("stop", GLASSES_UNIT)


def test_reconcile_never_raises_on_systemctl_import_failure():
    """Best-effort contract: even a broken systemctl lookup must not raise
    into the caller (meeting start/stop must never fail over this)."""
    with (
        patch(
            "meeting_scribe.glasses_display._load_settings_override",
            return_value={SETTINGS_GLASSES_DISPLAY_ENABLED: True},
        ),
        patch("meeting_scribe.glasses_display._resolve_glasses_mac", return_value=_SINK_MAC),
        patch(
            "meeting_scribe.radio_claim.splat_owns_radio",
            side_effect=RuntimeError("boom"),
        ),
        patch("meeting_scribe.runtime.state.current_meeting", object()),
    ):
        _run(ensure_glasses_display_registered())  # must not raise


def test_reconcile_regenerates_unit_before_start(_stub_regenerate_glasses_unit):
    """The reconcile regenerates the unit (so a changed MAC lands) then starts."""
    fake_systemctl = MagicMock(return_value=(0, "", ""))
    with (
        patch(
            "meeting_scribe.glasses_display._load_settings_override",
            return_value={SETTINGS_GLASSES_DISPLAY_ENABLED: True},
        ),
        patch("meeting_scribe.glasses_display._resolve_glasses_mac", return_value=_SINK_MAC),
        patch("meeting_scribe.radio_claim.splat_owns_radio", return_value=False),
        patch("meeting_scribe.cli.install_service._systemctl_user", fake_systemctl),
        patch("meeting_scribe.runtime.state.current_meeting", object()),
    ):
        _run(ensure_glasses_display_registered())

    _stub_regenerate_glasses_unit.assert_called_once()
    fake_systemctl.assert_called_once_with("start", GLASSES_UNIT)


# ── _regenerate_glasses_unit (item 6: changed MAC must take effect) ───────


def test_regenerate_rewrites_and_restarts_when_mac_changed_and_active(tmp_path):
    """A changed unit body + a running unit means restart it onto the new MAC."""
    (tmp_path / GLASSES_UNIT).write_text("OLD BODY")
    fake_systemctl = MagicMock(return_value=(0, "active", ""))
    fake_install = MagicMock(return_value=0)
    with (
        patch("meeting_scribe.cli.install_service._user_unit_dir", return_value=tmp_path),
        patch("meeting_scribe.cli.install_service._render_unit", return_value="NEW BODY"),
        patch(
            "meeting_scribe.cli.install_service.ensure_glasses_display_installed",
            fake_install,
        ),
        patch("meeting_scribe.cli.install_service._systemctl_user", fake_systemctl),
    ):
        _regenerate_glasses_unit()

    fake_install.assert_called_once_with(quiet=True)
    calls = [call.args for call in fake_systemctl.call_args_list]
    assert ("is-active", GLASSES_UNIT) in calls
    assert ("restart", GLASSES_UNIT) in calls


def test_regenerate_no_restart_when_body_unchanged(tmp_path):
    """An unchanged unit body never restarts a running unit."""
    (tmp_path / GLASSES_UNIT).write_text("SAME BODY")
    fake_systemctl = MagicMock(return_value=(0, "active", ""))
    fake_install = MagicMock(return_value=0)
    with (
        patch("meeting_scribe.cli.install_service._user_unit_dir", return_value=tmp_path),
        patch("meeting_scribe.cli.install_service._render_unit", return_value="SAME BODY"),
        patch(
            "meeting_scribe.cli.install_service.ensure_glasses_display_installed",
            fake_install,
        ),
        patch("meeting_scribe.cli.install_service._systemctl_user", fake_systemctl),
    ):
        _regenerate_glasses_unit()

    fake_install.assert_called_once_with(quiet=True)
    fake_systemctl.assert_not_called()


def test_regenerate_no_restart_when_unit_inactive(tmp_path):
    """A changed body but an inactive unit rewrites without a restart (next start
    picks up the fresh unit file)."""
    (tmp_path / GLASSES_UNIT).write_text("OLD BODY")
    fake_systemctl = MagicMock(return_value=(3, "inactive", ""))
    fake_install = MagicMock(return_value=0)
    with (
        patch("meeting_scribe.cli.install_service._user_unit_dir", return_value=tmp_path),
        patch("meeting_scribe.cli.install_service._render_unit", return_value="NEW BODY"),
        patch(
            "meeting_scribe.cli.install_service.ensure_glasses_display_installed",
            fake_install,
        ),
        patch("meeting_scribe.cli.install_service._systemctl_user", fake_systemctl),
    ):
        _regenerate_glasses_unit()

    calls = [call.args for call in fake_systemctl.call_args_list]
    assert ("is-active", GLASSES_UNIT) in calls
    assert ("restart", GLASSES_UNIT) not in calls


# ── _effective_glasses_display_enabled ──────────────────────────────────


def test_effective_glasses_display_enabled_default_false():
    with patch("meeting_scribe.glasses_display._load_settings_override", return_value={}):
        assert _effective_glasses_display_enabled() is False


def test_effective_glasses_display_enabled_true_when_set():
    with patch(
        "meeting_scribe.glasses_display._load_settings_override",
        return_value={SETTINGS_GLASSES_DISPLAY_ENABLED: True},
    ):
        assert _effective_glasses_display_enabled() is True


def test_effective_glasses_display_enabled_ignores_non_bool_override():
    with patch(
        "meeting_scribe.glasses_display._load_settings_override",
        return_value={SETTINGS_GLASSES_DISPLAY_ENABLED: "yes"},
    ):
        assert _effective_glasses_display_enabled() is False


# ── _resolve_glasses_mac / _mac_from_configured_sink ────────────────────


def test_mac_from_configured_sink_converts_underscored_node_name():
    with patch(
        "meeting_scribe.glasses_display._load_settings_override",
        return_value={_SINK_KEY: _SINK_NODE},
    ):
        assert _mac_from_configured_sink() == _SINK_MAC


def test_mac_from_configured_sink_none_when_no_sink_configured():
    with patch("meeting_scribe.glasses_display._load_settings_override", return_value={}):
        assert _mac_from_configured_sink() is None


def test_resolve_glasses_mac_prefers_configured_sink():
    with patch(
        "meeting_scribe.glasses_display._load_settings_override",
        return_value={_SINK_KEY: _SINK_NODE},
    ):
        assert _resolve_glasses_mac() == _SINK_MAC


def test_resolve_glasses_mac_falls_back_to_env_var(monkeypatch):
    monkeypatch.setenv("INMO_MAC", "aa:bb:cc:dd:ee:ff")
    with patch("meeting_scribe.glasses_display._load_settings_override", return_value={}):
        assert _resolve_glasses_mac() == "AA:BB:CC:DD:EE:FF"


def test_resolve_glasses_mac_falls_back_to_driver_default(monkeypatch):
    monkeypatch.delenv("INMO_MAC", raising=False)
    from inmo_go3 import DEFAULT_MAC

    with patch("meeting_scribe.glasses_display._load_settings_override", return_value={}):
        assert _resolve_glasses_mac() == DEFAULT_MAC


def test_resolve_glasses_mac_none_when_nothing_resolvable(monkeypatch):
    monkeypatch.delenv("INMO_MAC", raising=False)
    with (
        patch("meeting_scribe.glasses_display._load_settings_override", return_value={}),
        patch.dict("sys.modules", {"inmo_go3": None}),
    ):
        assert _resolve_glasses_mac() is None


# ── cmd_glasses_precondition ─────────────────────────────────────────────


def test_cmd_glasses_precondition_returns_exit_ok_when_not_splat(monkeypatch):
    from meeting_scribe import radio_claim
    from meeting_scribe.glasses_display import cmd_glasses_precondition
    from meeting_scribe.preflight import EXIT_OK

    monkeypatch.setattr(radio_claim, "splat_owns_radio", lambda: False)
    assert cmd_glasses_precondition() == EXIT_OK


def test_cmd_glasses_precondition_skips_when_splatfarm_owns_radio(monkeypatch):
    from meeting_scribe import radio_claim
    from meeting_scribe.glasses_display import cmd_glasses_precondition
    from meeting_scribe.preflight import EXIT_SKIP

    monkeypatch.setattr(radio_claim, "splat_owns_radio", lambda: True)
    assert cmd_glasses_precondition() == EXIT_SKIP


# ── ensure_glasses_display_running (cheap watchdog reconcile) ────────────


def _systemctl_recorder(active_state: str):
    """Fake ``_systemctl_user`` that answers ``is-active`` with a fixed state and
    records every call; start/stop return success. Lets a single stub drive the
    is-active probe AND the follow-up action deterministically."""
    calls: list[tuple] = []

    def fake(*args):
        calls.append(args)
        if args and args[0] == "is-active":
            return (0 if active_state == "active" else 3, active_state, "")
        return (0, "", "")

    return fake, calls


def _running_patches(fake_systemctl, *, enabled, mac, splat, meeting):
    return (
        patch(
            "meeting_scribe.glasses_display._load_settings_override",
            return_value={SETTINGS_GLASSES_DISPLAY_ENABLED: enabled},
        ),
        patch("meeting_scribe.glasses_display._resolve_glasses_mac", return_value=mac),
        patch("meeting_scribe.radio_claim.splat_owns_radio", return_value=splat),
        patch("meeting_scribe.cli.install_service._systemctl_user", fake_systemctl),
        patch("meeting_scribe.runtime.state.current_meeting", meeting),
    )


def test_running_starts_stopped_unit_when_desired():
    fake, calls = _systemctl_recorder("inactive")
    with contextlib.ExitStack() as stack:
        for p in _running_patches(fake, enabled=True, mac=_SINK_MAC, splat=False, meeting=object()):
            stack.enter_context(p)
        _run(ensure_glasses_display_running())

    assert ("is-active", GLASSES_UNIT) in calls
    assert ("start", GLASSES_UNIT) in calls
    assert ("stop", GLASSES_UNIT) not in calls


def test_running_stops_active_unit_when_splat_claims_radio():
    fake, calls = _systemctl_recorder("active")
    with contextlib.ExitStack() as stack:
        for p in _running_patches(fake, enabled=True, mac=_SINK_MAC, splat=True, meeting=object()):
            stack.enter_context(p)
        _run(ensure_glasses_display_running())

    assert ("stop", GLASSES_UNIT) in calls
    assert ("start", GLASSES_UNIT) not in calls


def test_running_stops_active_unit_when_toggle_off():
    fake, calls = _systemctl_recorder("active")
    with contextlib.ExitStack() as stack:
        for p in _running_patches(
            fake, enabled=False, mac=_SINK_MAC, splat=False, meeting=object()
        ):
            stack.enter_context(p)
        _run(ensure_glasses_display_running())

    assert ("stop", GLASSES_UNIT) in calls


def test_running_noop_when_active_and_desired():
    """A still-desired reconcile against a running unit issues NO start/stop -
    this is what keeps an audio-settings PATCH from bouncing a live lens."""
    fake, calls = _systemctl_recorder("active")
    with contextlib.ExitStack() as stack:
        for p in _running_patches(fake, enabled=True, mac=_SINK_MAC, splat=False, meeting=object()):
            stack.enter_context(p)
        _run(ensure_glasses_display_running())

    assert calls == [("is-active", GLASSES_UNIT)]


def test_running_noop_when_inactive_and_not_desired():
    fake, calls = _systemctl_recorder("inactive")
    with contextlib.ExitStack() as stack:
        for p in _running_patches(fake, enabled=False, mac=_SINK_MAC, splat=False, meeting=None):
            stack.enter_context(p)
        _run(ensure_glasses_display_running())

    assert calls == [("is-active", GLASSES_UNIT)]


def test_running_does_not_reconcile_audio_sink(monkeypatch):
    """The watchdog no longer owns audio: it must NOT call the audio-sink
    reconcile (the always-on connector loop is the single owner now)."""
    poison = AsyncMock(side_effect=AssertionError("watchdog must not reconcile audio"))
    monkeypatch.setattr(
        "meeting_scribe.audio.glasses_audio_reconcile.ensure_glasses_audio_sink", poison
    )
    fake, _calls = _systemctl_recorder("active")
    with contextlib.ExitStack() as stack:
        for p in _running_patches(fake, enabled=False, mac=_SINK_MAC, splat=False, meeting=None):
            stack.enter_context(p)
        _run(ensure_glasses_display_running())

    poison.assert_not_called()


def test_running_never_raises_on_failure():
    """Best-effort contract: a broken seam must not raise into the watchdog."""
    with (
        patch(
            "meeting_scribe.glasses_display._load_settings_override",
            return_value={SETTINGS_GLASSES_DISPLAY_ENABLED: True},
        ),
        patch("meeting_scribe.glasses_display._resolve_glasses_mac", return_value=_SINK_MAC),
        patch(
            "meeting_scribe.radio_claim.splat_owns_radio",
            side_effect=RuntimeError("boom"),
        ),
        patch("meeting_scribe.runtime.state.current_meeting", object()),
    ):
        _run(ensure_glasses_display_running())  # must not raise


# ── glasses_watchdog_loop (production-only, cancellable) ─────────────────


def test_watchdog_loop_noop_in_dev_instance(monkeypatch):
    """The dev sidecar must never drive the prod glasses unit: the loop returns
    without ever calling the start/stop reconcile."""
    monkeypatch.setenv("SCRIBE_DEV_NO_DEVICE_TOUCH", "1")
    calls = 0

    async def fake_ensure():
        nonlocal calls
        calls += 1

    monkeypatch.setattr(gd, "ensure_glasses_display_running", fake_ensure)
    _run(glasses_watchdog_loop())
    assert calls == 0


def test_watchdog_loop_reconciles_until_cancelled(monkeypatch):
    monkeypatch.delenv("SCRIBE_DEV_NO_DEVICE_TOUCH", raising=False)
    monkeypatch.setattr(gd, "_GLASSES_WATCHDOG_INTERVAL_S", 0.001)
    calls = 0

    async def fake_ensure():
        nonlocal calls
        calls += 1

    monkeypatch.setattr(gd, "ensure_glasses_display_running", fake_ensure)

    async def drive():
        task = asyncio.create_task(glasses_watchdog_loop())
        await asyncio.sleep(0.05)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        return calls

    assert _run(drive()) >= 1


# ── start_glasses_watchdog / stop_glasses_watchdog (handle tracking) ─────


def test_start_tracks_handle_and_stop_cancels_and_clears(monkeypatch):
    monkeypatch.delenv("SCRIBE_DEV_NO_DEVICE_TOUCH", raising=False)
    monkeypatch.setattr(gd, "_GLASSES_WATCHDOG_INTERVAL_S", 0.001)

    async def fake_ensure():
        return None

    monkeypatch.setattr(gd, "ensure_glasses_display_running", fake_ensure)
    from meeting_scribe.runtime import state

    async def drive():
        state._glasses_watchdog_task = None
        start_glasses_watchdog()
        task = state._glasses_watchdog_task
        assert task is not None and not task.done()
        # Idempotent: a second start does not replace a live task.
        start_glasses_watchdog()
        assert state._glasses_watchdog_task is task
        await asyncio.sleep(0.01)
        await stop_glasses_watchdog()
        assert state._glasses_watchdog_task is None
        assert task.cancelled()
        # Double-stop is a no-op (idempotent).
        await stop_glasses_watchdog()

    try:
        _run(drive())
    finally:
        state._glasses_watchdog_task = None


# ── glasses_audio_connector_loop + status record (always-on, not gated) ──


def test_connector_loop_noop_in_dev_instance(monkeypatch):
    """The dev sidecar must never drive the real device: the loop returns
    without ever ticking."""
    monkeypatch.setenv("SCRIBE_DEV_NO_DEVICE_TOUCH", "1")
    ticks = 0

    async def fake_tick():
        nonlocal ticks
        ticks += 1

    monkeypatch.setattr(gd, "_glasses_audio_connector_tick", fake_tick)
    _run(glasses_audio_connector_loop())
    assert ticks == 0


def test_connector_loop_ticks_immediately_then_until_cancelled(monkeypatch):
    monkeypatch.delenv("SCRIBE_DEV_NO_DEVICE_TOUCH", raising=False)
    monkeypatch.setattr(gd, "_GLASSES_AUDIO_CONNECTOR_INTERVAL_S", 0.001)
    ticks = 0

    async def fake_tick():
        nonlocal ticks
        ticks += 1

    monkeypatch.setattr(gd, "_glasses_audio_connector_tick", fake_tick)

    async def drive():
        task = asyncio.create_task(glasses_audio_connector_loop())
        await asyncio.sleep(0.05)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        return ticks

    assert _run(drive()) >= 1


def test_connector_tick_writes_status_record(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    from meeting_scribe.audio.glasses_audio_reconcile import GlassesAudioReconcileResult

    res = GlassesAudioReconcileResult(
        connected=True, sink_present=True, sink_node=_SINK_NODE, action="connect_disconnected"
    )
    with patch(
        "meeting_scribe.audio.glasses_audio_reconcile.ensure_glasses_audio_sink",
        AsyncMock(return_value=res),
    ):
        _run(gd._glasses_audio_connector_tick())

    status = read_glasses_audio_status()
    assert status is not None
    assert status["action"] == "connect_disconnected"
    assert status["connected"] is True
    assert status["sink_present"] is True
    assert status["error_class"] is None
    assert status["next_retry_ts"] > status["last_attempt_ts"]


@pytest.mark.parametrize("action", ["skipped_splat", "no_mac", "skipped_dev"])
def test_connector_tick_records_skip_without_raising(monkeypatch, tmp_path, action):
    """A reconcile skip (dev/splat/no-mac gate) is a safe no-op that still
    records its action; the tick never raises."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    from meeting_scribe.audio.glasses_audio_reconcile import GlassesAudioReconcileResult

    res = GlassesAudioReconcileResult(False, False, None, action)
    with patch(
        "meeting_scribe.audio.glasses_audio_reconcile.ensure_glasses_audio_sink",
        AsyncMock(return_value=res),
    ):
        _run(gd._glasses_audio_connector_tick())

    status = read_glasses_audio_status()
    assert status["action"] == action
    assert status["connected"] is False


def test_connector_tick_never_raises_and_records_error(monkeypatch, tmp_path):
    """Belt-and-braces: even if the reconcile raises (it normally does not), the
    tick catches it, records an error status, and does not propagate."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    with patch(
        "meeting_scribe.audio.glasses_audio_reconcile.ensure_glasses_audio_sink",
        AsyncMock(side_effect=RuntimeError("boom")),
    ):
        _run(gd._glasses_audio_connector_tick())  # must not raise

    status = read_glasses_audio_status()
    assert status["action"] == "error"
    assert status["error_class"] == "RuntimeError"


def test_read_glasses_audio_status_none_when_absent(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    assert read_glasses_audio_status() is None


# ── audio-PATCH / glasses-TTS pause must not bounce the running lens ─────


def test_glasses_tts_pause_does_not_touch_display_unit(monkeypatch, tmp_path):
    """Pausing glasses TTS goes through the local-sink listener path only; it
    must never start/stop or reconcile the systemd display unit, so a running
    lens does not flicker when the operator mutes glasses audio."""
    from fastapi import FastAPI
    from starlette.testclient import TestClient

    from meeting_scribe.cli import install_service
    from meeting_scribe.routes import admin_audio_tts as tts_mod
    from meeting_scribe.server_support import settings_store

    # Settings-write isolation: never touch the real ~/.config settings.json.
    monkeypatch.setattr(settings_store, "SETTINGS_OVERRIDE_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(settings_store, "_settings_cache", None, raising=False)
    monkeypatch.setattr(settings_store, "_settings_cache_mtime", 0.0, raising=False)

    reg_spy = MagicMock()
    run_spy = MagicMock()
    sysctl_spy = MagicMock(return_value=(0, "", ""))
    monkeypatch.setattr(gd, "ensure_glasses_display_registered", reg_spy)
    monkeypatch.setattr(gd, "ensure_glasses_display_running", run_spy)
    monkeypatch.setattr(install_service, "_systemctl_user", sysctl_spy)
    # Keep the local-sink reconcile inert so the test stays fully offline.
    monkeypatch.setattr(tts_mod, "_reconcile_local_sink_after_gate_change", lambda op: None)
    monkeypatch.setattr(tts_mod, "_require_admin_response", lambda req: None)

    app = FastAPI()
    app.include_router(tts_mod.router)
    with TestClient(app, base_url="http://test") as client:
        resp = client.post(
            "/api/admin/audio/tts/track", json={"track": "glasses", "enabled": False}
        )

    assert resp.status_code == 200, resp.text
    reg_spy.assert_not_called()
    run_spy.assert_not_called()
    for call in sysctl_spy.call_args_list:
        assert GLASSES_UNIT not in call.args
