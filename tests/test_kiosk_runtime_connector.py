"""Kiosk runtime robustness: parse wlr-randr 0.3.0 text, resolve the active
connector (HDMI-A-1 vs DP-1), and target it for mode-apply.

Ubuntu 24.04 ships wlr-randr 0.3.0 (no ``--json``); a USB-C DP-alt monitor
enumerates as ``DP-1``, not ``HDMI-A-1``. The runtime must still populate the
admin status panel and point mode/rotation/DPMS at the real output.
"""

from __future__ import annotations

from meeting_scribe.kiosk import runtime

_WLR_03_TEXT = """\
DP-1 "Dell U2720Q"
  Enabled: yes
  Modes:
    3840x2160 px, 60.000000 Hz (current)
    1920x1080 px, 60.000000 Hz
  Position: 0,0
  Transform: normal
"""


def test_parse_wlr_randr_text_populates_status() -> None:
    out = runtime._parse_wlr_randr_text(_WLR_03_TEXT)
    assert out["edid_name"] == "DP-1"
    assert out["connected"] is True
    assert out["current_mode"] == "3840x2160"
    assert "1920x1080" in out["available_modes"]


_WLR_03_MULTI = """\
HDMI-A-1 "(null)"
  Enabled: no
DP-1 "Dell U2720Q"
  Enabled: yes
  Modes:
    3840x2160 px, 60.000000 Hz (current)
    1920x1080 px, 60.000000 Hz
"""


def test_parse_wlr_randr_text_prefers_enabled_connector() -> None:
    # HDMI-A-1 is listed first but disconnected; the connected DP-1 must win,
    # so mode/DPMS target the real output instead of the dead HDMI port.
    out = runtime._parse_wlr_randr_text(_WLR_03_MULTI)
    assert out["edid_name"] == "DP-1"
    assert out["connected"] is True
    assert out["current_mode"] == "3840x2160"


def test_parse_wlr_randr_text_sentinel_on_garbage() -> None:
    out = runtime._parse_wlr_randr_text("   \n  not a connector block\n")
    # Indented junk with no header line yields the no-display sentinel.
    assert out["edid_name"] is None
    assert out["connected"] is False


def test_enumerate_falls_back_to_text_parse(monkeypatch) -> None:
    # Simulate the 0.3.0 degraded path: no JSON outputs, raw text present.
    monkeypatch.setattr(
        runtime,
        "_run_wlr_randr_json",
        lambda: {"outputs": [], "wlr_randr_text": _WLR_03_TEXT, "wlr_randr_degraded": True},
    )
    out = runtime._enumerate_hdmi_status()
    assert out["edid_name"] == "DP-1"
    assert out["current_mode"] == "3840x2160"


def test_resolve_connector_prefers_enumerated_name() -> None:
    assert runtime._resolve_connector({"edid_name": "DP-1"}) == "DP-1"
    # Falls back to HDMI-A-1 when the probe found nothing.
    assert runtime._resolve_connector({"edid_name": None}) == "HDMI-A-1"


def test_apply_settings_targets_resolved_connector(monkeypatch) -> None:
    calls: list[list[str]] = []

    def _capture(args, **kw):
        calls.append(list(args))

        class _R:
            returncode = 0

        return _R()

    monkeypatch.setattr(runtime.subprocess, "run", _capture)
    runtime._apply_settings({"hdmi_mode": "3840x2160", "hdmi_rotation": 90}, connector="DP-1")

    assert calls, "expected a wlr-randr invocation"
    argv = calls[0]
    assert argv[:3] == ["wlr-randr", "--output", "DP-1"]
    assert "--mode" in argv and "3840x2160" in argv
    assert "--transform" in argv and "90" in argv
