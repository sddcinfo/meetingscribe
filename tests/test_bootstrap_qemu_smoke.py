"""qemu_kvm-marked cold-box install proof (scripts/bootstrap_qemu_smoke.py).

Boots a fresh Ubuntu 24.04 aarch64 VM, clones the PUBLIC release, and runs
`bootstrap.sh` (STAGE_ONLY) on a genuinely cold OS. Opt-in + local-only (needs
KVM + qemu); excluded from the default suite and not wired into remote CI.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
HARNESS = REPO_ROOT / "scripts" / "bootstrap_qemu_smoke.py"

pytestmark = pytest.mark.qemu_kvm


@pytest.mark.skipif(
    not Path("/dev/kvm").exists() or shutil.which("qemu-system-aarch64") is None,
    reason="needs KVM + qemu-system-aarch64",
)
def test_cold_box_install_passes() -> None:
    """The published bootstrap.sh completes its staging path on a fresh OS."""
    run = subprocess.run(
        [sys.executable, str(HARNESS), "--mem", "3072", "--timeout", "1500"], cwd=str(REPO_ROOT)
    )
    assert run.returncode == 0, "QEMU cold-box install proof failed (see serial output)"
