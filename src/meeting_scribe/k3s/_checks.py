"""meeting-scribe k3s - preflight check helpers (pure, no Click).

Each helper is self-contained and returns ``(ok, detail)``. Verbatim port of the
monorepo ``sddc.commands.k3s._checks`` (no private imports - already standalone).
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from meeting_scribe.minimum_versions import (
    DISK_MIN_GB,
    NVIDIA_DRIVER_MAJOR_MIN,
    RAM_MIN_GB,
    driver_major_ok,
)


def _check_nvidia_driver() -> tuple[bool, str]:
    """Check the NVIDIA driver major version against the baseline via nvidia-smi."""
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-gpu=driver_version", "--format=csv,noheader"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode != 0:
            return False, "nvidia-smi failed"
        version_str = result.stdout.strip().split(".")[0]
        try:
            version = int(version_str)
        except ValueError:
            return False, f"cannot parse driver version: {version_str!r}"
        if not driver_major_ok(version):
            return False, f"driver version {version} < {NVIDIA_DRIVER_MAJOR_MIN}"
        return True, f"driver version {version_str}"
    except FileNotFoundError:
        return False, "nvidia-smi not found"
    except subprocess.TimeoutExpired:
        return False, "nvidia-smi timed out"
    except Exception as e:
        return False, str(e)


def _check_cuda() -> tuple[bool, str]:
    """Check CUDA toolkit availability."""
    for cmd in ("nvcc",):
        if shutil.which(cmd):
            return True, f"{cmd} found"
    # CUDA may be available without nvcc (runtime only).
    if Path("/usr/local/cuda").exists():
        return True, "/usr/local/cuda exists"
    return False, "CUDA toolkit not found"


def _check_command(name: str) -> tuple[bool, str]:
    """Check if a command is available on PATH."""
    if shutil.which(name):
        return True, f"{name} found"
    return False, f"{name} not found"


def _check_disk_space(path: str = "/data", min_gb: int = DISK_MIN_GB) -> tuple[bool, str]:
    """Check available disk space via os.statvfs."""
    try:
        st = os.statvfs(path)
        available_gb = (st.f_bavail * st.f_frsize) / (1024**3)
        if available_gb < min_gb:
            return False, f"{available_gb:.1f} GB free on {path} (need {min_gb} GB)"
        return True, f"{available_gb:.1f} GB free on {path}"
    except OSError as e:
        return False, f"statvfs({path!r}) failed: {e}"


def _check_ram(min_gb: int = RAM_MIN_GB) -> tuple[bool, str]:
    """Check available RAM via /proc/meminfo."""
    try:
        with open("/proc/meminfo") as f:
            info = {}
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    key = parts[0].rstrip(":")
                    value = int(parts[1])  # kB
                    info[key] = value
        total_gb = info.get("MemTotal", 0) / (1024**2)
        available_gb = info.get("MemAvailable", 0) / (1024**2)
        if available_gb < min_gb:
            return False, f"{available_gb:.1f} GB available RAM (need {min_gb} GB)"
        return True, f"{available_gb:.1f} GB available RAM / {total_gb:.0f} GB total"
    except Exception as e:
        return False, f"cannot read /proc/meminfo: {e}"


def _check_arch() -> tuple[bool, str]:
    """Check aarch64 architecture."""
    try:
        result = subprocess.run(
            ["uname", "-m"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=5,
        )
        arch = result.stdout.strip()
        if arch == "aarch64":
            return True, arch
        return False, f"expected aarch64, got {arch}"
    except Exception as e:
        return False, str(e)
