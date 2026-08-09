"""Tests for ``meeting-scribe doctor glasses-audio``.

The verdict function is pure (no I/O) and tested directly; the CLI command
itself is exercised through CliRunner with every I/O seam (fragment reads,
the BlueZ/PipeWire probe) mocked, so nothing here touches a real
WirePlumber config or spawns bluetoothctl/pw-dump. The check is read-only -
these tests also assert it never calls the mutating reconcile.
"""

from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

from click.testing import CliRunner

from meeting_scribe.cli import doctor as doctor_mod

_OFF_BODY = "bluez_monitor.enabled = false\n"
_ALSA_OFF_BODY = "alsa_monitor.enabled = false\n"
_ON_BODY_GOOD = (
    'bluez_monitor.enabled = true\nbluez_monitor.properties["bluez5.roles"] = "[ a2dp_source ]"\n'
)
_ON_BODY_NO_HFP_DROP = "bluez_monitor.enabled = true\n"
_ALSA_ON_BODY_GOOD = "alsa_monitor.enabled = true\n"

# Synthetic fragment paths the CLI tests pin. The real resolver reads passwd
# (per-host), so these are patched in as return values and never touched on
# disk; a fake root under /opt keeps them host-independent and free of any real
# account name (a hardcoded /home/<user>/ path would trip the secret scan too).
_OP_WP = Path("/opt/ms-test/operator/.config/wireplumber")
_STRAY_WP = Path("/opt/ms-test/nonoperator/.config/wireplumber")
_BT_ON_PATH = _OP_WP / "bluetooth.lua.d" / "61-ms-bt-owner-on.lua"
_ALSA_ON_PATH = _OP_WP / "main.lua.d" / "61-ms-alsa-owner-on.lua"
_STRAY_BT = _STRAY_WP / "bluetooth.lua.d" / "61-ms-bt-owner-on.lua"
_STRAY_ALSA = _STRAY_WP / "main.lua.d" / "61-ms-alsa-owner-on.lua"


# ── evaluate_glasses_audio_ownership (pure verdict) ───────────────────────


def test_verdict_pass_when_mechanism_intact_and_not_connected():
    verdict, lines = doctor_mod.evaluate_glasses_audio_ownership(
        system_bt_off_body=_OFF_BODY,
        system_alsa_off_body=_ALSA_OFF_BODY,
        operator_bt_on_body=_ON_BODY_GOOD,
        operator_alsa_on_body=_ALSA_ON_BODY_GOOD,
        connected=False,
        sink_present=False,
    )
    assert verdict == "PASS"
    assert any("disconnected" in line for line in lines)


def test_verdict_pass_when_connected_with_sink():
    verdict, _lines = doctor_mod.evaluate_glasses_audio_ownership(
        system_bt_off_body=_OFF_BODY,
        system_alsa_off_body=_ALSA_OFF_BODY,
        operator_bt_on_body=_ON_BODY_GOOD,
        operator_alsa_on_body=_ALSA_ON_BODY_GOOD,
        connected=True,
        sink_present=True,
    )
    assert verdict == "PASS"


def test_verdict_warn_when_connected_without_sink():
    verdict, lines = doctor_mod.evaluate_glasses_audio_ownership(
        system_bt_off_body=_OFF_BODY,
        system_alsa_off_body=_ALSA_OFF_BODY,
        operator_bt_on_body=_ON_BODY_GOOD,
        operator_alsa_on_body=_ALSA_ON_BODY_GOOD,
        connected=True,
        sink_present=False,
    )
    assert verdict == "WARN"
    assert any("no A2DP sink node yet" in line for line in lines)


def test_verdict_fail_when_system_bt_off_fragment_missing():
    verdict, lines = doctor_mod.evaluate_glasses_audio_ownership(
        system_bt_off_body=None,
        system_alsa_off_body=_ALSA_OFF_BODY,
        operator_bt_on_body=_ON_BODY_GOOD,
        operator_alsa_on_body=_ALSA_ON_BODY_GOOD,
        connected=False,
        sink_present=False,
    )
    assert verdict == "FAIL"
    assert any("bluez monitor" in line and "FAIL" in line for line in lines)


def test_verdict_fail_when_system_alsa_off_fragment_missing():
    verdict, _lines = doctor_mod.evaluate_glasses_audio_ownership(
        system_bt_off_body=_OFF_BODY,
        system_alsa_off_body=None,
        operator_bt_on_body=_ON_BODY_GOOD,
        operator_alsa_on_body=_ALSA_ON_BODY_GOOD,
        connected=False,
        sink_present=False,
    )
    assert verdict == "FAIL"


def test_verdict_fail_when_operator_fragment_missing():
    verdict, _lines = doctor_mod.evaluate_glasses_audio_ownership(
        system_bt_off_body=_OFF_BODY,
        system_alsa_off_body=_ALSA_OFF_BODY,
        operator_bt_on_body=None,
        operator_alsa_on_body=_ALSA_ON_BODY_GOOD,
        connected=False,
        sink_present=False,
    )
    assert verdict == "FAIL"


def test_verdict_fail_when_operator_fragment_does_not_drop_hfp():
    """A fragment that enables bluez but keeps HFP roles reintroduces the
    AT-command wedge risk - must FAIL, not PASS just because "enabled" is
    present."""
    verdict, lines = doctor_mod.evaluate_glasses_audio_ownership(
        system_bt_off_body=_OFF_BODY,
        system_alsa_off_body=_ALSA_OFF_BODY,
        operator_bt_on_body=_ON_BODY_NO_HFP_DROP,
        operator_alsa_on_body=_ALSA_ON_BODY_GOOD,
        connected=False,
        sink_present=False,
    )
    assert verdict == "FAIL"
    assert any("HFP" in line for line in lines)


def test_verdict_fail_beats_warn_when_both_present():
    """A broken mechanism must FAIL even if the device happens to be
    connected without a sink right now - FAIL takes priority over WARN."""
    verdict, _lines = doctor_mod.evaluate_glasses_audio_ownership(
        system_bt_off_body=None,
        system_alsa_off_body=_ALSA_OFF_BODY,
        operator_bt_on_body=_ON_BODY_GOOD,
        operator_alsa_on_body=_ALSA_ON_BODY_GOOD,
        connected=True,
        sink_present=False,
    )
    assert verdict == "FAIL"


def test_verdict_fail_when_operator_alsa_on_fragment_missing():
    """The added symmetry check: the operator must re-enable the alsa monitor
    for itself (SP325 owner), not only the bluez one."""
    verdict, lines = doctor_mod.evaluate_glasses_audio_ownership(
        system_bt_off_body=_OFF_BODY,
        system_alsa_off_body=_ALSA_OFF_BODY,
        operator_bt_on_body=_ON_BODY_GOOD,
        operator_alsa_on_body=None,
        connected=False,
        sink_present=False,
    )
    assert verdict == "FAIL"
    assert any("alsa" in line and "FAIL" in line for line in lines)


def test_verdict_fail_on_active_bt_stray_with_bluez_message():
    stray = _STRAY_BT
    verdict, lines = doctor_mod.evaluate_glasses_audio_ownership(
        system_bt_off_body=_OFF_BODY,
        system_alsa_off_body=_ALSA_OFF_BODY,
        operator_bt_on_body=_ON_BODY_GOOD,
        operator_alsa_on_body=_ALSA_ON_BODY_GOOD,
        connected=False,
        sink_present=False,
        active_bt_strays=[stray],
    )
    assert verdict == "FAIL"
    assert any("bluez monitor" in line and str(stray) in line for line in lines)


def test_verdict_fail_on_active_alsa_stray_with_alsa_message():
    stray = _STRAY_ALSA
    verdict, lines = doctor_mod.evaluate_glasses_audio_ownership(
        system_bt_off_body=_OFF_BODY,
        system_alsa_off_body=_ALSA_OFF_BODY,
        operator_bt_on_body=_ON_BODY_GOOD,
        operator_alsa_on_body=_ALSA_ON_BODY_GOOD,
        connected=False,
        sink_present=False,
        active_alsa_strays=[stray],
    )
    assert verdict == "FAIL"
    assert any("alsa monitor" in line and str(stray) in line for line in lines)


def test_verdict_pass_with_no_active_strays_backups_only():
    """The caller excludes ``*.disabled*`` backups, so a healthy box with only
    inert backups presents empty stray lists here and PASSes."""
    verdict, _lines = doctor_mod.evaluate_glasses_audio_ownership(
        system_bt_off_body=_OFF_BODY,
        system_alsa_off_body=_ALSA_OFF_BODY,
        operator_bt_on_body=_ON_BODY_GOOD,
        operator_alsa_on_body=_ALSA_ON_BODY_GOOD,
        connected=False,
        sink_present=False,
        active_bt_strays=[],
        active_alsa_strays=[],
    )
    assert verdict == "PASS"


def test_verdict_fail_on_live_non_operator_owner():
    verdict, lines = doctor_mod.evaluate_glasses_audio_ownership(
        system_bt_off_body=_OFF_BODY,
        system_alsa_off_body=_ALSA_OFF_BODY,
        operator_bt_on_body=_ON_BODY_GOOD,
        operator_alsa_on_body=_ALSA_ON_BODY_GOOD,
        connected=True,
        sink_present=True,
        live_non_operator_owners=["fielduser"],
    )
    assert verdict == "FAIL"
    assert any("fielduser" in line and "live competing owner" in line for line in lines)


# ── format_connector_status (1.5: report the connector's last status) ─────


def test_format_connector_status_none_when_no_record():
    line = doctor_mod.format_connector_status(None)
    assert "no status recorded yet" in line


def test_format_connector_status_reports_disconnected_and_action():
    status = {
        "action": "connect_disconnected",
        "connected": False,
        "sink_present": False,
        "error_class": None,
        "last_attempt_ts": time.time() - 5,
        "next_retry_ts": time.time() + 20,
    }
    line = doctor_mod.format_connector_status(status)
    assert "connect_disconnected" in line
    assert "disconnected" in line
    assert "no-sink" in line
    assert "next retry" in line


def test_format_connector_status_reports_error_class():
    status = {
        "action": "error",
        "connected": False,
        "sink_present": False,
        "error_class": "RuntimeError",
        "last_attempt_ts": time.time(),
        "next_retry_ts": time.time() + 25,
    }
    assert "error=RuntimeError" in doctor_mod.format_connector_status(status)


# ── format_battery_status (sidecar-published glasses + ring telemetry) ────


def test_format_battery_status_both_absent():
    line = doctor_mod.format_battery_status(None)
    assert "glasses unavailable" in line
    assert "ring unavailable" in line


def test_format_battery_status_fresh_reading():
    status = {"glasses": {"pct": 87, "ts": time.time()}, "ring": {"pct": 55, "ts": time.time()}}
    line = doctor_mod.format_battery_status(status)
    assert "glasses 87%" in line
    assert "ring 55%" in line
    assert "last seen" not in line


def test_format_battery_status_stale_reading_shows_last_seen():
    stale_ts = time.time() - 90
    status = {"glasses": {"pct": 40, "ts": stale_ts}, "ring": None}
    line = doctor_mod.format_battery_status(status)
    assert "glasses 40%" in line
    assert "last seen" in line
    assert "ring unavailable" in line


# ── CLI command: read-only, correct exit codes ────────────────────────────


def _invoke_with_mocks(
    *,
    connected,
    sink_present,
    fragments_ok=True,
    active_bt_strays=None,
    active_alsa_strays=None,
    live_owners=None,
):
    mapping = {
        doctor_mod._SYSTEM_BT_OFF_FRAGMENT: _OFF_BODY if fragments_ok else None,
        doctor_mod._SYSTEM_ALSA_OFF_FRAGMENT: _ALSA_OFF_BODY if fragments_ok else None,
        _BT_ON_PATH: _ON_BODY_GOOD if fragments_ok else None,
        _ALSA_ON_PATH: _ALSA_ON_BODY_GOOD if fragments_ok else None,
    }
    probe = AsyncMock(return_value=(connected, sink_present, "sink-node" if sink_present else None))
    with (
        patch.object(doctor_mod, "_operator_bt_on_fragment_path", return_value=_BT_ON_PATH),
        patch.object(doctor_mod, "_operator_alsa_on_fragment_path", return_value=_ALSA_ON_PATH),
        patch.object(
            doctor_mod,
            "_enumerate_active_strays",
            return_value=(active_bt_strays or [], active_alsa_strays or []),
        ),
        patch.object(doctor_mod, "_live_non_operator_owners", return_value=live_owners or []),
        patch.object(doctor_mod, "_read_fragment", side_effect=lambda p: mapping.get(p)),
        patch(
            "meeting_scribe.glasses_display._resolve_glasses_mac",
            return_value="0C:86:29:CB:0C:B0",
        ),
        patch("meeting_scribe.audio.glasses_audio_reconcile._probe_glasses_audio", probe),
        patch("meeting_scribe.glasses_display.read_glasses_audio_status", return_value=None),
        patch("sovereignsight_hub.battery_status.read_status", return_value=None),
    ):
        result = CliRunner().invoke(doctor_mod.doctor, ["glasses-audio"])
    return result, probe


def test_cli_exits_zero_on_pass():
    result, probe = _invoke_with_mocks(connected=False, sink_present=False)
    assert result.exit_code == 0, result.output
    assert "PASS" in result.output
    probe.assert_awaited_once()


def test_cli_exits_two_on_warn():
    result, _probe = _invoke_with_mocks(connected=True, sink_present=False)
    assert result.exit_code == 2, result.output
    assert "WARN" in result.output


def test_cli_exits_three_on_fail():
    result, _probe = _invoke_with_mocks(connected=False, sink_present=False, fragments_ok=False)
    assert result.exit_code == 3, result.output
    assert "FAIL" in result.output


def test_cli_exits_three_on_active_non_operator_stray():
    """A non-operator ACTIVE owner-on fragment (config drift) must FAIL the gate
    with exit 3, even when the operator's own mechanism is intact."""
    result, _probe = _invoke_with_mocks(
        connected=False,
        sink_present=False,
        active_bt_strays=[_STRAY_BT],
    )
    assert result.exit_code == 3, result.output
    assert "FAIL" in result.output
    assert str(_STRAY_BT) in result.output


def test_cli_exits_three_on_live_non_operator_owner():
    """The live fault: a non-operator user currently owns the GO3 bluez node.
    FAIL even though every fragment is correct on disk."""
    result, _probe = _invoke_with_mocks(
        connected=True,
        sink_present=True,
        live_owners=["fielduser"],
    )
    assert result.exit_code == 3, result.output
    assert "fielduser" in result.output


def test_cli_never_calls_mutating_reconcile():
    """The doctor check must never itself trigger ConnectProfile or a
    wireplumber restart - it only reads. Patch the mutating entry point to a
    poison pill so any accidental call fails the test loudly, regardless of
    what verdict the (fully healthy) fragment set produces."""
    result, _probe = _invoke_with_mocks(connected=True, sink_present=True, fragments_ok=True)
    with patch(
        "meeting_scribe.audio.glasses_audio_reconcile.ensure_glasses_audio_sink",
        side_effect=AssertionError("doctor must not call the mutating reconcile"),
    ):
        result2, _probe2 = _invoke_with_mocks(connected=True, sink_present=True, fragments_ok=True)
    assert result.exit_code == result2.exit_code == 0, (result.output, result2.output)


def test_cli_skips_sink_probe_when_mac_unresolvable():
    mapping = {
        doctor_mod._SYSTEM_BT_OFF_FRAGMENT: _OFF_BODY,
        doctor_mod._SYSTEM_ALSA_OFF_FRAGMENT: _ALSA_OFF_BODY,
        _BT_ON_PATH: _ON_BODY_GOOD,
        _ALSA_ON_PATH: _ALSA_ON_BODY_GOOD,
    }
    probe = AsyncMock()
    live = AsyncMock()
    with (
        patch.object(doctor_mod, "_operator_bt_on_fragment_path", return_value=_BT_ON_PATH),
        patch.object(doctor_mod, "_operator_alsa_on_fragment_path", return_value=_ALSA_ON_PATH),
        patch.object(doctor_mod, "_enumerate_active_strays", return_value=([], [])),
        patch.object(doctor_mod, "_live_non_operator_owners", live),
        patch.object(doctor_mod, "_read_fragment", side_effect=lambda p: mapping.get(p)),
        patch("meeting_scribe.glasses_display._resolve_glasses_mac", return_value=None),
        patch("meeting_scribe.audio.glasses_audio_reconcile._probe_glasses_audio", probe),
        patch("meeting_scribe.glasses_display.read_glasses_audio_status", return_value=None),
        patch("sovereignsight_hub.battery_status.read_status", return_value=None),
    ):
        result = CliRunner().invoke(doctor_mod.doctor, ["glasses-audio"])
    assert result.exit_code == 0, result.output
    probe.assert_not_called()
    live.assert_not_called()  # no MAC -> the live ownership probe is skipped
