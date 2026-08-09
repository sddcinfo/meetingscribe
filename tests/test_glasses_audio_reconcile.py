"""Tests for meeting_scribe.audio.glasses_audio_reconcile - the runtime
self-heal that verifies the glasses' A2DP sink is a real PipeWire node, not
just a BlueZ connect state.

Fully offline: bluetoothctl, pw-dump, dbus-send, and systemctl are all
mocked. Nothing here touches real hardware, matching the "no live hardware"
constraint on this reconcile (see the module docstring for the two
remediation paths - ConnectProfile vs. a targeted wireplumber restart).
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from unittest.mock import AsyncMock, patch

import pytest

import meeting_scribe.audio.glasses_audio_reconcile as reconcile_mod
from meeting_scribe.audio.glasses_audio_reconcile import (
    GlassesAudioReconcileResult,
    ensure_glasses_audio_sink,
)

_MAC = "0C:86:29:CB:0C:B0"
_SINK_NODE = "bluez_output.0C_86_29_CB_0C_B0.1"


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _reset_reconcile_state(monkeypatch):
    """Reset the module-level backoff/cooldown globals before every test.

    They persist across calls in-process (the connector loop is a single
    serialized caller), so without a reset one test's leftover backoff or
    restart timestamp would contaminate the next (see the monkeypatch memory
    note on cross-test module-attr contamination).
    """
    monkeypatch.setattr(reconcile_mod, "_last_wireplumber_restart_ts", 0.0)
    monkeypatch.setattr(reconcile_mod, "_connect_backoff_failures", 0)
    monkeypatch.setattr(reconcile_mod, "_connect_next_attempt_ts", 0.0)


def _base_patches(*, mac, probe, device_present, splat=False, any_device=True, recording=False):
    """Common patch set. ``probe`` is the (connected, sink_present, sink_node)
    tuple ``_probe_glasses_audio`` should return. ``any_device`` is whether any
    bluez5 device is registered (False = proven global monitor failure);
    ``recording`` drives the meeting-recording guard."""
    return (
        patch("meeting_scribe.radio_claim.splat_owns_radio", return_value=splat),
        patch("meeting_scribe.glasses_display._resolve_glasses_mac", return_value=mac),
        patch(
            "meeting_scribe.audio.glasses_audio_reconcile._probe_glasses_audio",
            AsyncMock(return_value=probe),
        ),
        patch(
            "meeting_scribe.audio.glasses_audio_reconcile._bluez_device_present_in_pipewire",
            AsyncMock(return_value=device_present),
        ),
        patch(
            "meeting_scribe.audio.glasses_audio_reconcile._any_bluez5_device_in_pipewire",
            AsyncMock(return_value=any_device),
        ),
        patch(
            "meeting_scribe.audio.glasses_audio_reconcile._meeting_is_recording",
            return_value=recording,
        ),
    )


# ── connect backoff ceiling ──────────────────────────────────────────────


def test_connect_backoff_delay_caps_at_120s():
    """The ceiling dropped from 600s to 120s so a GO3 powered on after a long-off
    period reconnects within ~2 min. Base 25s and the exponential remain."""
    from meeting_scribe.audio.glasses_audio_reconcile import _connect_backoff_delay

    assert _connect_backoff_delay(0) == 0.0
    assert _connect_backoff_delay(1) == 25.0  # base, unchanged
    assert _connect_backoff_delay(2) == 50.0  # small count unchanged
    assert _connect_backoff_delay(20) == 120.0  # capped at the new ceiling


# ── connected-but-no-sink: the two remediation paths ─────────────────────


def test_connect_profile_when_connected_no_sink_device_present(monkeypatch):
    """Device object exists in PipeWire but no sink node - a plain profile
    renegotiation is enough, so ConnectProfile fires and wireplumber is left
    alone."""
    monkeypatch.delenv("SCRIBE_INSTANCE", raising=False)
    connect_profile = AsyncMock(return_value=True)
    restart = AsyncMock(return_value=True)
    with contextlib.ExitStack() as stack:
        for p in _base_patches(mac=_MAC, probe=(True, False, None), device_present=True):
            stack.enter_context(p)
        stack.enter_context(
            patch(
                "meeting_scribe.audio.glasses_audio_reconcile._bt_connect_profile",
                connect_profile,
            )
        )
        stack.enter_context(
            patch(
                "meeting_scribe.audio.glasses_audio_reconcile._restart_operator_wireplumber",
                restart,
            )
        )
        result = _run(ensure_glasses_audio_sink())

    connect_profile.assert_awaited_once_with(_MAC)
    restart.assert_not_called()
    assert result == GlassesAudioReconcileResult(
        connected=True, sink_present=False, sink_node=None, action="connect_profile"
    )


def test_restart_wireplumber_when_connected_no_sink_no_device(monkeypatch):
    """No bluez5 device object at all in PipeWire despite BlueZ reporting the
    device connected - the monitor itself looks unloaded, so restart
    wireplumber rather than nudging a profile that has nowhere to publish."""
    monkeypatch.delenv("SCRIBE_INSTANCE", raising=False)
    connect_profile = AsyncMock(return_value=True)
    restart = AsyncMock(return_value=True)
    with contextlib.ExitStack() as stack:
        for p in _base_patches(
            mac=_MAC, probe=(True, False, None), device_present=False, any_device=False
        ):
            stack.enter_context(p)
        stack.enter_context(
            patch(
                "meeting_scribe.audio.glasses_audio_reconcile._bt_connect_profile",
                connect_profile,
            )
        )
        stack.enter_context(
            patch(
                "meeting_scribe.audio.glasses_audio_reconcile._restart_operator_wireplumber",
                restart,
            )
        )
        result = _run(ensure_glasses_audio_sink())

    restart.assert_awaited_once()
    connect_profile.assert_not_called()
    assert result == GlassesAudioReconcileResult(
        connected=True, sink_present=False, sink_node=None, action="restart_wireplumber"
    )


# ── 1.1 connect a disconnected GO3 ───────────────────────────────────────


def test_connect_disconnected_then_healthy(monkeypatch):
    """A device that starts BlueZ-disconnected and comes up connected+sink after
    the ConnectProfile nudge: one pass returns connected + sink-present. This is
    the path the old reconcile lacked (it returned action='none' when it saw
    Connected: no)."""
    monkeypatch.delenv("SCRIBE_INSTANCE", raising=False)
    probe = AsyncMock(side_effect=[(False, False, None), (True, True, _SINK_NODE)])
    connect_profile = AsyncMock(return_value=True)
    restart = AsyncMock(return_value=True)
    with (
        patch("meeting_scribe.radio_claim.splat_owns_radio", return_value=False),
        patch("meeting_scribe.glasses_display._resolve_glasses_mac", return_value=_MAC),
        patch("meeting_scribe.audio.glasses_audio_reconcile._probe_glasses_audio", probe),
        patch("meeting_scribe.audio.glasses_audio_reconcile._bt_connect_profile", connect_profile),
        patch(
            "meeting_scribe.audio.glasses_audio_reconcile._restart_operator_wireplumber",
            restart,
        ),
    ):
        result = _run(ensure_glasses_audio_sink())

    connect_profile.assert_awaited_once_with(_MAC)
    restart.assert_not_called()
    assert result == GlassesAudioReconcileResult(
        connected=True, sink_present=True, sink_node=_SINK_NODE, action="connect_disconnected"
    )


def test_connect_disconnected_still_down_engages_backoff(monkeypatch):
    """A disconnected device that stays disconnected after ConnectProfile arms
    the exponential backoff, so the very next pass skips the attempt entirely."""
    monkeypatch.delenv("SCRIBE_INSTANCE", raising=False)
    probe = AsyncMock(return_value=(False, False, None))
    connect_profile = AsyncMock(return_value=False)
    with (
        patch("meeting_scribe.radio_claim.splat_owns_radio", return_value=False),
        patch("meeting_scribe.glasses_display._resolve_glasses_mac", return_value=_MAC),
        patch("meeting_scribe.audio.glasses_audio_reconcile._probe_glasses_audio", probe),
        patch("meeting_scribe.audio.glasses_audio_reconcile._bt_connect_profile", connect_profile),
    ):
        first = _run(ensure_glasses_audio_sink())
        second = _run(ensure_glasses_audio_sink())

    assert first.action == "connect_disconnected"
    assert first.connected is False
    assert second.action == "connect_backoff"
    connect_profile.assert_awaited_once_with(_MAC)


def test_connect_backoff_skips_attempt_within_window(monkeypatch):
    """Within the backoff window a disconnected device is not nudged at all."""
    monkeypatch.delenv("SCRIBE_INSTANCE", raising=False)
    monkeypatch.setattr(reconcile_mod, "_connect_next_attempt_ts", time.monotonic() + 1000)
    probe = AsyncMock(return_value=(False, False, None))
    connect_profile = AsyncMock(return_value=True)
    with (
        patch("meeting_scribe.radio_claim.splat_owns_radio", return_value=False),
        patch("meeting_scribe.glasses_display._resolve_glasses_mac", return_value=_MAC),
        patch("meeting_scribe.audio.glasses_audio_reconcile._probe_glasses_audio", probe),
        patch("meeting_scribe.audio.glasses_audio_reconcile._bt_connect_profile", connect_profile),
    ):
        result = _run(ensure_glasses_audio_sink())

    connect_profile.assert_not_called()
    assert result.action == "connect_backoff"


# ── 1.2 WirePlumber-restart safety ───────────────────────────────────────


def test_wireplumber_restart_skipped_within_cooldown(monkeypatch):
    """A proven global monitor failure still does NOT restart WirePlumber if a
    restart already ran within the cooldown window."""
    monkeypatch.delenv("SCRIBE_INSTANCE", raising=False)
    monkeypatch.setattr(reconcile_mod, "_last_wireplumber_restart_ts", time.monotonic())
    restart = AsyncMock(return_value=True)
    connect_profile = AsyncMock(return_value=True)
    with contextlib.ExitStack() as stack:
        for p in _base_patches(
            mac=_MAC, probe=(True, False, None), device_present=False, any_device=False
        ):
            stack.enter_context(p)
        stack.enter_context(
            patch(
                "meeting_scribe.audio.glasses_audio_reconcile._restart_operator_wireplumber",
                restart,
            )
        )
        stack.enter_context(
            patch(
                "meeting_scribe.audio.glasses_audio_reconcile._bt_connect_profile",
                connect_profile,
            )
        )
        result = _run(ensure_glasses_audio_sink())

    restart.assert_not_called()
    assert result.action == "restart_wireplumber_cooldown"


def test_wireplumber_restart_skipped_during_recording_without_global_failure(monkeypatch):
    """Recording, this mac's device absent, but OTHER bluez5 devices present (so
    NOT a global failure): the profile is renegotiated, WirePlumber is never
    restarted - the recording meeting's mic + room sink are protected."""
    monkeypatch.delenv("SCRIBE_INSTANCE", raising=False)
    restart = AsyncMock(return_value=True)
    connect_profile = AsyncMock(return_value=True)
    with contextlib.ExitStack() as stack:
        for p in _base_patches(
            mac=_MAC,
            probe=(True, False, None),
            device_present=False,
            any_device=True,
            recording=True,
        ):
            stack.enter_context(p)
        stack.enter_context(
            patch(
                "meeting_scribe.audio.glasses_audio_reconcile._restart_operator_wireplumber",
                restart,
            )
        )
        stack.enter_context(
            patch(
                "meeting_scribe.audio.glasses_audio_reconcile._bt_connect_profile",
                connect_profile,
            )
        )
        result = _run(ensure_glasses_audio_sink())

    restart.assert_not_called()
    connect_profile.assert_awaited_once_with(_MAC)
    assert result.action == "connect_profile"


def test_wireplumber_restart_deferred_during_recording_on_global_failure(monkeypatch):
    """A global monitor failure (no bluez5 device for any mac) while a meeting is
    recording DEFERS the WirePlumber restart. A dead bluez monitor does not prove
    the ALSA mic (a source on a separate monitor) is gone, so the mic is protected
    and glasses audio waits for the meeting to end; neither restart nor a
    per-device profile nudge runs this pass."""
    monkeypatch.delenv("SCRIBE_INSTANCE", raising=False)
    restart = AsyncMock(return_value=True)
    connect_profile = AsyncMock(return_value=True)
    with contextlib.ExitStack() as stack:
        for p in _base_patches(
            mac=_MAC,
            probe=(True, False, None),
            device_present=False,
            any_device=False,
            recording=True,
        ):
            stack.enter_context(p)
        stack.enter_context(
            patch(
                "meeting_scribe.audio.glasses_audio_reconcile._restart_operator_wireplumber",
                restart,
            )
        )
        stack.enter_context(
            patch(
                "meeting_scribe.audio.glasses_audio_reconcile._bt_connect_profile",
                connect_profile,
            )
        )
        result = _run(ensure_glasses_audio_sink())

    restart.assert_not_called()
    connect_profile.assert_not_called()
    assert result.action == "restart_wireplumber_deferred"


# ── no-op cases ────────────────────────────────────────────────────────


def test_noop_when_sink_already_present(monkeypatch):
    monkeypatch.delenv("SCRIBE_INSTANCE", raising=False)
    connect_profile = AsyncMock()
    restart = AsyncMock()
    with contextlib.ExitStack() as stack:
        for p in _base_patches(mac=_MAC, probe=(True, True, _SINK_NODE), device_present=True):
            stack.enter_context(p)
        stack.enter_context(
            patch(
                "meeting_scribe.audio.glasses_audio_reconcile._bt_connect_profile",
                connect_profile,
            )
        )
        stack.enter_context(
            patch(
                "meeting_scribe.audio.glasses_audio_reconcile._restart_operator_wireplumber",
                restart,
            )
        )
        result = _run(ensure_glasses_audio_sink())

    connect_profile.assert_not_called()
    restart.assert_not_called()
    assert result == GlassesAudioReconcileResult(
        connected=True, sink_present=True, sink_node=_SINK_NODE, action="none"
    )


def test_no_mac_when_unresolvable(monkeypatch):
    monkeypatch.delenv("SCRIBE_INSTANCE", raising=False)
    with (
        patch("meeting_scribe.radio_claim.splat_owns_radio", return_value=False),
        patch("meeting_scribe.glasses_display._resolve_glasses_mac", return_value=None),
    ):
        result = _run(ensure_glasses_audio_sink())

    assert result.action == "no_mac"
    assert result.connected is False


# ── gates: dev instance / splat radio ownership ───────────────────────────


def test_skipped_in_dev_instance(monkeypatch):
    monkeypatch.setenv("SCRIBE_INSTANCE", "dev")
    probe = AsyncMock()
    with patch("meeting_scribe.audio.glasses_audio_reconcile._probe_glasses_audio", probe):
        result = _run(ensure_glasses_audio_sink())

    probe.assert_not_called()
    assert result.action == "skipped_dev"


def test_skipped_when_splat_owns_radio(monkeypatch):
    monkeypatch.delenv("SCRIBE_INSTANCE", raising=False)
    probe = AsyncMock()
    with (
        patch("meeting_scribe.radio_claim.splat_owns_radio", return_value=True),
        patch("meeting_scribe.audio.glasses_audio_reconcile._probe_glasses_audio", probe),
    ):
        result = _run(ensure_glasses_audio_sink())

    probe.assert_not_called()
    assert result.action == "skipped_splat"


# ── best-effort: never raises ─────────────────────────────────────────────


def test_never_raises_on_probe_failure(monkeypatch):
    monkeypatch.delenv("SCRIBE_INSTANCE", raising=False)
    with (
        patch("meeting_scribe.radio_claim.splat_owns_radio", return_value=False),
        patch("meeting_scribe.glasses_display._resolve_glasses_mac", return_value=_MAC),
        patch(
            "meeting_scribe.audio.glasses_audio_reconcile._probe_glasses_audio",
            AsyncMock(side_effect=RuntimeError("boom")),
        ),
    ):
        result = _run(ensure_glasses_audio_sink())  # must not raise

    assert result.action == "error"


# ── _probe_glasses_audio: read-only, never mutates ────────────────────────


def test_probe_never_raises_and_reports_disconnected_on_failure():
    from meeting_scribe.audio.glasses_audio_reconcile import _probe_glasses_audio

    with patch(
        "meeting_scribe.audio.glasses_audio_reconcile._glasses_bt_connected",
        AsyncMock(side_effect=RuntimeError("boom")),
    ):
        result = _run(_probe_glasses_audio(_MAC))

    assert result == (False, False, None)


@pytest.mark.parametrize(
    "connected,resolved_sink,expected",
    [
        (False, None, (False, False, None)),
        (True, None, (True, False, None)),
        (True, _SINK_NODE, (True, True, _SINK_NODE)),
    ],
)
def test_probe_reflects_connected_and_sink_state(connected, resolved_sink, expected):
    from meeting_scribe.audio.glasses_audio_reconcile import _probe_glasses_audio

    with (
        patch(
            "meeting_scribe.audio.glasses_audio_reconcile._glasses_bt_connected",
            AsyncMock(return_value=connected),
        ),
        patch("meeting_scribe.bt.bt_resolve_nodes", AsyncMock(return_value=(None, resolved_sink))),
    ):
        result = _run(_probe_glasses_audio(_MAC))

    assert result == expected
