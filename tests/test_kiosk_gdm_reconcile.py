"""`kiosk install` must reconcile the gdm mask in BOTH directions.

The mask lives in /etc/systemd, which outlives every wipe/re-provision. A
box that once ran the kiosk keeps gdm masked forever unless a kiosk-off
install unmasks it, leaving the HDMI port on bare console TTYs (the
2026-07-02 R2R box shipped back that way).
"""

from __future__ import annotations

from unittest.mock import patch

from click.testing import CliRunner

from meeting_scribe.cli import cli


def _run_install(monkeypatch, tmp_path, *, hdmi_enabled: bool) -> list[list[str]]:
    from meeting_scribe.cli import kiosk as kiosk_mod

    calls: list[list[str]] = []

    def _spy_run(argv, **kwargs):
        calls.append(list(argv))

        class _R:
            returncode = 0
            stdout = "gdm.service enabled\n"
            stderr = ""

        return _R()

    monkeypatch.setattr(kiosk_mod.subprocess, "run", _spy_run)
    monkeypatch.setattr(kiosk_mod, "_gdm_present", lambda: True)
    with patch(
        "meeting_scribe.server_support.settings_store._effective_hdmi_enabled",
        return_value=hdmi_enabled,
    ):
        result = CliRunner().invoke(cli, ["kiosk", "install", "--no-start"])
    assert result.exit_code == 0, result.output
    return calls


def test_install_with_kiosk_off_unmasks_gdm(monkeypatch, tmp_path) -> None:
    calls = _run_install(monkeypatch, tmp_path, hdmi_enabled=False)
    flat = [" ".join(c) for c in calls]
    assert any("unmask gdm.service" in c for c in flat), flat
    assert not any("systemctl mask gdm.service" in c for c in flat), flat


def test_install_with_kiosk_on_masks_gdm(monkeypatch, tmp_path) -> None:
    calls = _run_install(monkeypatch, tmp_path, hdmi_enabled=True)
    flat = [" ".join(c) for c in calls]
    assert any("mask gdm.service" in c and "unmask" not in c for c in flat), flat
