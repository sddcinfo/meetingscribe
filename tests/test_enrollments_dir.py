"""A2c: speaker-enrollment WAV dir is XDG/profile-aware."""

from __future__ import annotations

from pathlib import Path

from meeting_scribe import paths


def test_enrollments_dir_honors_xdg_config_home(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    d = paths.enrollments_dir()
    assert d == tmp_path / "cfg" / "meeting-scribe" / "enrollments"


def test_enrollments_dir_dev_isolated_from_prod(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config-meeting-scribe-dev"))
    dev_dir = paths.enrollments_dir()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    prod_dir = paths.enrollments_dir()
    assert dev_dir != prod_dir
    assert "-dev" in str(dev_dir)


def test_enrollments_dir_default(monkeypatch) -> None:
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    assert paths.enrollments_dir() == Path.home() / ".config" / "meeting-scribe" / "enrollments"
