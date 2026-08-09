"""Regression tests for the operator bootstrap's venv health check.

The customer-box failure we are guarding against: a staged/operator ``.venv``
outlives the interpreter it was built against (a python pin bump, or the
interpreter dir wiped + reinstalled), leaving ``.venv/bin/python`` a dangling
symlink. Reusing that venv makes the next ``pip`` call die with a confusing
``FileNotFoundError``. ``_venv_interpreter_ok`` must classify such a venv as
unusable so ``_build_venv`` rebuilds it from scratch instead of reusing it.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from meeting_scribe.cli.bootstrap import _venv_interpreter_ok


def test_healthy_venv_is_ok(tmp_path: Path) -> None:
    venv = tmp_path / ".venv"
    subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True)
    assert _venv_interpreter_ok(venv) is True


def test_missing_venv_is_not_ok(tmp_path: Path) -> None:
    assert _venv_interpreter_ok(tmp_path / ".venv") is False


def test_dangling_interpreter_is_not_ok(tmp_path: Path) -> None:
    """A .venv whose python symlink points at a removed interpreter."""
    venv = tmp_path / ".venv"
    (venv / "bin").mkdir(parents=True)
    # Point the interpreter at a path that does not exist (the removed base).
    (venv / "bin" / "python").symlink_to(tmp_path / "gone" / "bin" / "python")
    assert _venv_interpreter_ok(venv) is False


def test_non_executable_interpreter_is_not_ok(tmp_path: Path) -> None:
    venv = tmp_path / ".venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").write_text("not a real interpreter\n")
    assert _venv_interpreter_ok(venv) is False


def test_bootstrap_stands_up_the_lifeline_best_effort() -> None:
    """Re-running bootstrap.sh must be the single customer recovery instruction
    for remote support: the operator bootstrap stands up the lifeline (:4443
    console + `sddc remote bootstrap`) itself, best-effort, instead of leaving
    that to `sddc gb10 onboard` only (field finding 2026-06-12: a re-run on a
    customer box refreshed the code but never converged remote support)."""
    import inspect

    from meeting_scribe.cli import bootstrap as bs

    assert "_ensure_lifeline()" in inspect.getsource(bs.bootstrap.callback)
    helper = inspect.getsource(bs._ensure_lifeline)
    assert "ensure-lifeline" in helper
    # Best-effort: every failure mode (missing shim = OSError, non-zero exit =
    # ClickException, hang = SubprocessError) is caught, never fatal.
    assert "OSError" in helper and "ClickException" in helper and "SubprocessError" in helper
