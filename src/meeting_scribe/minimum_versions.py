"""Single source of truth for the GB10 appliance minimum/required versions.

This module holds POLICY thresholds only: driver, CUDA, k3s, helm, python, and
the disk/RAM floors. Each value lived hardcoded (and duplicated) across
``k3s/_checks.py`` and ``k3s/_core.py``; centralizing it here means the install
preflights, the ``k3s versions`` surface, and the dashboard all read one number.

Model ids and the vLLM image+digest are deliberately NOT here. They are derived
from their authoritative sources at use time (the recipe YAMLs via
``recipes.required_model_ids`` and the autosre chart ``values.yaml``), so the
operator-visible requirement can never drift from what actually deploys.
"""

from __future__ import annotations

# NVIDIA driver major-version floor. 580 is the baseline that unblocked the
# SM121 FP4-CUTLASS kernels on GB10; the FP8 vLLM stack assumes it.
NVIDIA_DRIVER_MAJOR_MIN = 580

# CUDA toolkit major-version baseline (13.0). The runtime check today is mostly
# existence, but the surface reports this as the expected baseline.
CUDA_MAJOR_MIN = 13

# Pinned tool versions installed by the k3s install path.
K3S_VERSION = "v1.35.5+k3s1"
HELM_VERSION = "v3.16.3"

# Python interpreter floor (mirrors pyproject ``requires-python``).
PYTHON_MIN = "3.14"

# Resource floors.
DISK_MIN_GB = 150  # free space required on /data
RAM_MIN_GB = 10  # available RAM required


def driver_major_ok(major: int) -> bool:
    """True when an observed driver major version meets the baseline."""
    return major >= NVIDIA_DRIVER_MAJOR_MIN


def policy_requirements() -> dict[str, str]:
    """Required values for the policy thresholds, keyed by the stable component
    slugs the ``k3s versions`` surface and the dashboard use. Values are the
    human-readable "required" strings (the actual-vs-required comparison lives in
    the versions command, which reads each live value)."""
    return {
        "driver": f">= {NVIDIA_DRIVER_MAJOR_MIN}",
        "cuda": f">= {CUDA_MAJOR_MIN}.0",
        "k3s": K3S_VERSION,
        "helm": HELM_VERSION,
        "python": f">= {PYTHON_MIN}",
        "disk": f">= {DISK_MIN_GB} GB free on /data",
        "ram": f">= {RAM_MIN_GB} GB available",
    }
