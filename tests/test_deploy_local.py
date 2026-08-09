"""Unit tests for the pure helpers of ``meeting-scribe deploy-local``.

The end-to-end orchestration (bundle -> sidecar ff-merge -> bootstrap -> restart)
is validated by running the verb on the box; here we lock the privilege-wrapping
and source-validation logic that decides what subprocesses get built.
"""

from __future__ import annotations

import pytest

from meeting_scribe.cli import deploy


def test_as_user_argv_same_user_is_passthrough(monkeypatch):
    monkeypatch.setattr(deploy, "_current_user", lambda: "root")
    assert deploy._as_user_argv("root", ["git", "status"]) == ["git", "status"]
    assert deploy._as_user_argv(None, ["git", "status"]) == ["git", "status"]


def test_as_user_argv_same_user_env_extra(monkeypatch):
    monkeypatch.setattr(deploy, "_current_user", lambda: "root")
    assert deploy._as_user_argv(None, ["git", "x"], env_extra={"A": "1"}) == [
        "env",
        "A=1",
        "git",
        "x",
    ]


def test_as_user_argv_cross_user_wraps_sudo(monkeypatch):
    # "root" exists on every Linux (uid 0); force a different current user so we
    # exercise the sudo -u path deterministically.
    monkeypatch.setattr(deploy, "_current_user", lambda: "not-the-operator")
    argv = deploy._as_user_argv("root", ["systemctl", "--user", "restart", "u"])
    assert argv[:5] == ["sudo", "-u", "root", "env", "XDG_RUNTIME_DIR=/run/user/0"]
    assert argv[5:] == ["systemctl", "--user", "restart", "u"]


def test_validate_source_rejects_data_clones():
    with pytest.raises(Exception):
        deploy._validate_source(deploy._PROD_CLONE)
    with pytest.raises(Exception):
        deploy._validate_source(deploy._SIDECAR_CLONE)


def test_validate_source_rejects_non_checkout(tmp_path):
    with pytest.raises(Exception):
        deploy._validate_source(tmp_path)


def test_validate_source_requires_bootstrap(tmp_path):
    (tmp_path / "src" / "meeting_scribe").mkdir(parents=True)
    # has the package dir but no bootstrap.sh -> rejected.
    with pytest.raises(Exception):
        deploy._validate_source(tmp_path)


def test_overlay_warning_fires_when_marker_present(monkeypatch, tmp_path, capsys):
    marker = tmp_path / ".active.json"
    marker.write_text('{"deployed_at": "2026-06-30T07:12:32Z", "stacks": ["meetingscribe"]}\n')
    monkeypatch.setattr(deploy, "_DEV_OVERLAY_MARKER", marker)
    deploy._warn_if_dev_overlay_active()
    out = capsys.readouterr().out
    assert "overlay is ACTIVE" in out
    assert "2026-06-30T07:12:32Z" in out
    assert "meetingscribe" in out
    assert "sddc gb10 dev restore" in out


def test_overlay_warning_silent_when_marker_absent(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(deploy, "_DEV_OVERLAY_MARKER", tmp_path / "nope.json")
    deploy._warn_if_dev_overlay_active()
    assert capsys.readouterr().out == ""


def test_overlay_warning_tolerates_corrupt_marker(monkeypatch, tmp_path, capsys):
    marker = tmp_path / ".active.json"
    marker.write_text("not json{")
    monkeypatch.setattr(deploy, "_DEV_OVERLAY_MARKER", marker)
    deploy._warn_if_dev_overlay_active()  # must not raise
    out = capsys.readouterr().out
    assert "overlay is ACTIVE" in out  # still warns (presence is the signal)
    assert "unknown" in out  # fields unparseable -> reported as unknown
