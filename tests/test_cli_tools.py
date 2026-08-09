"""``server_support.cli_tools.resolve_sddc`` - locate the sddc CLI.

Pins the behavior that fixed the 2026-05-29 WARP web-UI 500: the net
daemon runs with a stripped systemd PATH that excludes the mise dir
where ``sddc`` lives, so resolution must augment PATH with the operator
tool dirs (``~/.local/bin``, mise shims).
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

from meeting_scribe.server_support import cli_tools


def _make_exe(path: Path) -> None:
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def test_resolve_finds_sddc_in_local_bin(tmp_path, monkeypatch) -> None:
    """sddc in ~/.local/bin is found even when PATH excludes it."""
    home = tmp_path / "home"
    (home / ".local" / "bin").mkdir(parents=True)
    _make_exe(home / ".local" / "bin" / "sddc")

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    # A stripped PATH that does NOT contain the local bin.
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)

    resolved = cli_tools.resolve_sddc()
    assert resolved == str(home / ".local" / "bin" / "sddc")


def test_resolve_finds_sddc_in_mise_shims(tmp_path, monkeypatch) -> None:
    """sddc reachable via the mise shims dir (version-independent)."""
    home = tmp_path / "home"
    shims = home / ".local" / "share" / "mise" / "shims"
    shims.mkdir(parents=True)
    _make_exe(shims / "sddc")

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)

    assert cli_tools.resolve_sddc() == str(shims / "sddc")


def test_resolve_falls_back_to_bare_name_when_absent(tmp_path, monkeypatch) -> None:
    """Nothing found → bare 'sddc' so subprocess raises a clean
    FileNotFoundError the route can map to a user-facing error."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("PATH", "/nonexistent-xyz")
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)

    assert cli_tools.resolve_sddc() == "sddc"


def test_resolve_prefers_existing_path_entry(tmp_path, monkeypatch) -> None:
    """A sddc already on PATH wins (no need for the tool-dir fallback)."""
    home = tmp_path / "home"
    home.mkdir()
    onpath = tmp_path / "onpath"
    onpath.mkdir()
    _make_exe(onpath / "sddc")

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("PATH", f"{onpath}{os.pathsep}/usr/bin")
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)

    assert cli_tools.resolve_sddc() == str(onpath / "sddc")
