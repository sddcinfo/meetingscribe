"""WS2: the speakerphone install is codified across the right provisioning phases.

The full ``speakerphone install`` (udev rule + WirePlumber pin + listener daemon
unit) used to be a manual operator step; only the udev rule was wired into boot.
These pin the split that makes a standalone box self-install:

* the PRIVILEGED udev rule is host-setup's job (runs as root, BEFORE the user bus)
  and carries the single-source full body - it does NO ``systemctl --user`` work;
* the OPERATOR-side WirePlumber pin + daemon user unit are installed by
  ``ensure_speakerphone_installed`` (the half that needs the user bus), which
  ``install-service`` invokes after the bus is up.
"""

from __future__ import annotations

from pathlib import Path

import click.testing

import meeting_scribe.cli.host_setup as host_setup
import meeting_scribe.cli.install_service as install_service
import meeting_scribe.cli.speakerphone as sp_cli


def test_host_setup_installs_full_udev_body_and_no_user_systemctl(monkeypatch) -> None:
    calls: list[tuple[list[str], str | None]] = []

    def _fake_priv(argv, *, input_text=None, timeout=300):
        calls.append((list(argv), input_text))

        class _R:
            returncode = 0

        return _R()

    monkeypatch.setattr(host_setup, "_priv", _fake_priv)
    monkeypatch.setattr(host_setup, "_have", lambda _tool: True)

    host_setup._install_speakerphone_udev()

    # The rule is written via tee to the system path with the CLI's single-source
    # full body (the USB-device ACL + autosuspend lines, not just event*/hidraw*).
    tee_calls = [(argv, text) for argv, text in calls if argv[:1] == ["tee"]]
    assert tee_calls, "udev rule was not installed via tee"
    argv, body = tee_calls[0]
    assert argv[1] == "/etc/udev/rules.d/99-sddc-speakerphone.rules"
    assert body == sp_cli._UDEV_RULE_BODY
    assert 'ATTR{power/autosuspend_delay_ms}="-1"' in body  # autosuspend-disable
    assert 'MODE="0660", GROUP="plugdev"' in body  # USB-device ACL

    # This pre-user-bus phase must never touch the user manager.
    assert not any("systemctl" in argv and "--user" in argv for argv, _ in calls)
    # And it does no WirePlumber / daemon-unit work.
    assert not any("wireplumber" in " ".join(argv).lower() for argv, _ in calls)


def test_ensure_speakerphone_installed_delegates_to_operator_artifacts(monkeypatch) -> None:
    seen: dict[str, object] = {}

    monkeypatch.setattr(
        sp_cli, "_install_wireplumber_rule", lambda quiet: seen.setdefault("wp", quiet)
    )

    def _fake_unit(quiet, no_enable, no_start):
        seen["unit"] = (quiet, no_enable, no_start)
        return 0

    monkeypatch.setattr(sp_cli, "_install_systemd_unit", _fake_unit)
    # It must NOT install the privileged udev rule (that is host-setup's job).
    monkeypatch.setattr(sp_cli, "_install_udev_rule", lambda quiet: seen.setdefault("udev", True))

    rc = sp_cli.ensure_speakerphone_installed(quiet=True, no_enable=False, no_start=True)

    assert rc == 0
    assert seen["wp"] is True
    assert seen["unit"] == (True, False, True)
    assert "udev" not in seen  # no privileged udev work in the operator-side half


def test_install_service_invokes_speakerphone_install(monkeypatch, tmp_path) -> None:
    # The operator-side speakerphone install must be wired into install-service so
    # a provisioned box self-installs the daemon after the user bus comes up.
    monkeypatch.setenv("MEETING_SCRIBE_NO_REEXEC", "1")  # run in place, no sudo -u

    venv_bin = tmp_path / "venvbin"
    venv_bin.mkdir()
    (venv_bin / "meeting-scribe").write_text("#!/bin/sh\n")
    monkeypatch.setattr(install_service, "_venv_bin", lambda: venv_bin)
    monkeypatch.setattr(install_service, "_user_unit_dir", lambda: tmp_path / "units")
    monkeypatch.setattr(install_service, "_systemctl_user", lambda *a: (0, "", ""))
    monkeypatch.setattr(install_service, "_enable_linger", lambda quiet: None)

    called: list[tuple] = []

    def _fake_ensure(*, quiet, no_enable, no_start):
        called.append((quiet, no_enable, no_start))
        return 0

    monkeypatch.setattr(sp_cli, "ensure_speakerphone_installed", _fake_ensure)

    runner = click.testing.CliRunner()
    result = runner.invoke(install_service.install_service, ["--no-start", "-q"])

    assert result.exit_code == 0, result.output
    assert called == [(True, False, True)], "speakerphone install not invoked by install-service"
    # The main unit was still written.
    assert (tmp_path / "units" / "meeting-scribe.service").exists()


def test_provisioning_udev_file_is_removed_single_source(monkeypatch) -> None:
    # The old partial provisioning rule file is gone: the CLI constant is now the
    # ONE source, installed by host-setup. A lingering file would silently drift.
    repo_root = Path(install_service.__file__).resolve().parents[3]
    stale = repo_root / "provisioning" / "udev" / "99-sddc-speakerphone.rules"
    assert not stale.exists(), "the vestigial provisioning udev rule must be deleted"
