"""The downloadable install.sh entrypoint: shape + safety invariants.

install.sh is the one-command bootstrap an external user curls onto a fresh
GB10. These guard its two non-negotiables: it is **versionless** (tracks
origin/main, never a tag, never `git pull`) and **identity-safe** (refuses to
clobber non-ours content under /data).
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
_INSTALL = _REPO / "install.sh"
_BOOTSTRAP = _REPO / "bootstrap.sh"


def test_install_sh_exists_and_executable():
    assert _INSTALL.exists()
    assert _INSTALL.stat().st_mode & 0o111, "install.sh must be executable"


@pytest.mark.parametrize("script", [_INSTALL, _BOOTSTRAP])
def test_bash_syntax_ok(script):
    r = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck not installed")
@pytest.mark.parametrize("script", [_INSTALL, _BOOTSTRAP])
def test_shellcheck_clean(script):
    r = subprocess.run(["shellcheck", str(script)], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def test_install_sh_is_versionless_and_identity_safe():
    text = _INSTALL.read_text()
    # Executable lines only (drop comments, which mention the forbidden commands).
    code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    # Versionless: hard-reset to origin/main, never a pull, never a tag checkout.
    assert "reset --hard origin/main" in code
    assert "git pull" not in code
    assert "git checkout" not in code
    # Identity-safe: refuses foreign origin + a non-git dir at the target path.
    assert "refusing to overwrite" in code
    assert "remote get-url origin" in code
    # Only OUR dir under /data is created (no recursive op on /data itself).
    assert 'install -d "${REPO_ROOT}"' in code
    assert "rm -rf /data" not in code
