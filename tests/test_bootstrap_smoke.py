"""Marker-gated wrapper that runs the isolated bootstrap staging smoke-test.

The real work lives in ``scripts/bootstrap_smoke.py`` (a rootless bwrap sandbox
that drives ``bootstrap.sh`` across the leftover-state matrix that has broken on
the customer box). This test just invokes the fast matrix so it is reachable from
``pytest -m bootstrap_smoke`` and the ``ci_local`` opt-in lane. It is excluded
from the default unit suite (see ``scripts/_test_markers.py``) because it needs
``bwrap`` and a one-time network warmup.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
HARNESS = REPO_ROOT / "scripts" / "bootstrap_smoke.py"

pytestmark = pytest.mark.bootstrap_smoke


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="bwrap not available")
def test_bootstrap_staging_matrix() -> None:
    """The bootstrap staging path is healthy across the leftover-state matrix."""
    # Warmup is idempotent (no-op once the cache exists); keep it in-test so a
    # fresh CI runner self-seeds.
    warm = subprocess.run([sys.executable, str(HARNESS), "--warmup"], cwd=str(REPO_ROOT))
    assert warm.returncode == 0, "bootstrap_smoke warmup failed"
    run = subprocess.run([sys.executable, str(HARNESS)], cwd=str(REPO_ROOT))
    assert run.returncode == 0, "bootstrap staging smoke matrix failed (see harness output)"
