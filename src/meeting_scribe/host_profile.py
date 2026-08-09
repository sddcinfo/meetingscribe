"""Host posture: which target host is this, and what can it actually do.

Three targets on three independent axes (OS, CPU arch, accelerator):
  gb10-appliance  Linux / aarch64 / sm_121  full device set (AP, PipeWire,
                  BlueZ, NetworkManager, Dell DMI, k3s backends)
  linux-server    Linux / x86_64  / sm_86   headless: browser mic, podman
                  backends on loopback, no AP/PipeWire-owned devices
  macos (future)  Darwin / arm64  / metal   launchd, CoreAudio, native MLX

Detection is fail-closed and identity-authoritative. The gb10 profile grants
appliance side effects (device-touch, AP bring-up, k3s mutations), so it is
selectable ONLY when the IMMUTABLE hardware identity says GB10; configuration
can never elevate an unrelated host to gb10, it can only preserve or reduce.
A machine-level file (/etc/sddc/host-profile) is the single source both this
app and sddc-cli read; an env override is honored only when it agrees, else
the process refuses to start. Tests fake hardware by monkeypatching the
identity primitives below, never by a production env var.
"""

from __future__ import annotations

import os
import platform
import shutil
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

_PRODUCT_NAME_PATH = Path("/sys/class/dmi/id/product_name")
_BOARD_NAME_PATH = Path("/sys/class/dmi/id/board_name")
_MACHINE_PROFILE_PATH = Path("/etc/sddc/host-profile")

GB10 = "gb10"
LINUX_SERVER = "linux-server"
MACOS = "macos"
_VALID = frozenset({GB10, LINUX_SERVER, MACOS})

# Service managers / audio backends / launchers: plain-string enums, matching
# the codebase convention (backend_mode, diarize_backend are strings).
SERVICE_MANAGER_SYSTEMD = "systemd"
SERVICE_MANAGER_LAUNCHD = "launchd"
AUDIO_BACKEND_PIPEWIRE = "pipewire"
AUDIO_BACKEND_COREAUDIO = "coreaudio"
AUDIO_BACKEND_NONE = "none"
LAUNCHER_K3S = "k3s"
LAUNCHER_MLX = "mlx"  # macos: native MLX, since podman on Mac has no Metal access


class Cap:
    """Capability flag names. Class-namespace constants (not an Enum) so a
    typo at a gate call site (Cap.PIPEWIER) is an AttributeError at import,
    never a silently-permissive miss."""

    WIFI_AP = "wifi_ap"
    NETWORKMANAGER = "networkmanager"
    PIPEWIRE = "pipewire"
    BLUEZ = "bluez"
    K3S = "k3s"
    DELL_IDENTITY = "dell_identity"
    MDNS = "mdns"
    CONTAINER_STATS = "container_stats"
    SDDC_CLI = "sddc_cli"
    NVIDIA_SMI = "nvidia_smi"


class HostProfileError(RuntimeError):
    """Configuration disagrees with immutable identity, or is unknown. Raised
    at detection time so a misconfigured host refuses to start rather than run
    with the wrong (possibly appliance-elevated) posture."""


@dataclass(frozen=True)
class HostProfile:
    name: str
    os: str
    arch: str
    accelerator: str
    service_manager: str
    audio_backend: str
    backend_launcher: str
    capabilities: frozenset[str]
    auth_required: bool

    def has(self, cap: str) -> bool:
        return cap in self.capabilities


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _identity_profile() -> str:
    """Immutable hardware identity. The monkeypatch seam tests use to fake
    hardware; deployed services cannot influence this via env."""
    if platform.system() == "Darwin":
        return MACOS
    machine = platform.machine().lower()
    product = _read(_PRODUCT_NAME_PATH).lower()
    board = _read(_BOARD_NAME_PATH).lower()
    # Arch guard: a stray "GB10" string must not elevate a non-aarch64 box.
    if ("gb10" in product or "gb10" in board) and machine in ("aarch64", "arm64"):
        return GB10
    return LINUX_SERVER


def _read_machine_profile() -> str | None:
    """Parse /etc/sddc/host-profile (``profile=<name>`` lines). Returns the
    declared name or None if the file is absent/blank."""
    text = _read(_MACHINE_PROFILE_PATH)
    if not text:
        return None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("profile="):
            return line.split("=", 1)[1].strip()
        if line in _VALID:  # bare-name form
            return line
    return None


def _resolve_name() -> str:
    """Reconcile immutable identity with the machine file and env override,
    fail-closed. Returns the effective profile name or raises."""
    identity = _identity_profile()

    file_name = _read_machine_profile()
    env_name = (os.environ.get("SCRIBE_PROFILE") or "").strip() or None
    for source, value in (("machine file", file_name), ("SCRIBE_PROFILE", env_name)):
        if value is not None and value not in _VALID:
            raise HostProfileError(f"unknown host profile {value!r} from {source}")

    if file_name is not None and env_name is not None and file_name != env_name:
        raise HostProfileError(
            f"host profile disagreement: SCRIBE_PROFILE={env_name} vs "
            f"/etc/sddc/host-profile={file_name}. Reconcile before starting."
        )
    requested = env_name or file_name
    if requested is None:
        return identity

    if requested == GB10 and identity != GB10:
        raise HostProfileError(
            f"refusing to select gb10: immutable identity is {identity!r}. "
            "Configuration cannot elevate an unrelated host to the appliance "
            "profile (its capabilities grant device/AP/k3s mutations)."
        )
    # A request may preserve the identity, or REDUCE gb10 hardware to
    # linux-server (a sanctioned downgrade). Any other lateral move is refused.
    if requested == identity:
        return requested
    if requested == LINUX_SERVER and identity == GB10:
        return requested
    raise HostProfileError(
        f"host profile {requested!r} is not permitted on {identity!r} hardware "
        "(only preserve, or reduce gb10->linux-server, is allowed)."
    )


def _accelerator_for(name: str) -> str:
    if name == GB10:
        return "sm_121"
    if name == MACOS:
        return "metal"
    return "sm_86" if shutil.which("nvidia-smi") else "none"


def _build(name: str) -> HostProfile:
    if name == GB10:
        return HostProfile(
            name=name,
            os="linux",
            arch="aarch64",
            accelerator="sm_121",
            service_manager=SERVICE_MANAGER_SYSTEMD,
            audio_backend=AUDIO_BACKEND_PIPEWIRE,
            backend_launcher=LAUNCHER_K3S,
            # Appliance posture: a missing binary is a preflight failure, not a
            # silent capability downgrade, so every capability is asserted.
            capabilities=frozenset(
                v for k, v in vars(Cap).items() if not k.startswith("_") and isinstance(v, str)
            ),
            auth_required=True,
        )
    if name == MACOS:
        return HostProfile(
            name=name,
            os="darwin",
            arch=platform.machine() or "arm64",
            accelerator="metal",
            service_manager=SERVICE_MANAGER_LAUNCHD,
            audio_backend=AUDIO_BACKEND_COREAUDIO,
            backend_launcher=LAUNCHER_MLX,
            capabilities=frozenset(),
            auth_required=False,
        )
    # linux-server: WIFI_AP/DELL/MDNS never apply (no AP radio, no Dell tag).
    # Serving is K3S ONLY (user directive 2026-07-20: no podman anywhere, so
    # scribe coexists in the same k3s the rest of the stack uses). K3S is a
    # capability here, asserted; a linux host with no reachable cluster is
    # misconfigured and fails preflight. CONTAINER_STATS probes docker only for
    # the /api/status grid (absent under containerd is a benign empty grid).
    # The rest are permitted-then-ready().
    probed = {Cap.K3S}
    for cap, binary in (
        (Cap.NETWORKMANAGER, "nmcli"),
        (Cap.PIPEWIRE, "pw-cli"),
        (Cap.BLUEZ, "bluetoothctl"),
        (Cap.SDDC_CLI, "sddc"),
        (Cap.NVIDIA_SMI, "nvidia-smi"),
        (Cap.CONTAINER_STATS, "docker"),
    ):
        if shutil.which(binary):
            probed.add(cap)
    return HostProfile(
        name=name,
        os="linux",
        arch=platform.machine() or "x86_64",
        accelerator=_accelerator_for(name),
        service_manager=SERVICE_MANAGER_SYSTEMD,
        audio_backend=AUDIO_BACKEND_NONE,
        backend_launcher=LAUNCHER_K3S,
        capabilities=frozenset(probed),
        auth_required=False,
    )


@lru_cache(maxsize=1)
def get_host_profile() -> HostProfile:
    return _build(_resolve_name())


def reset_host_profile_cache() -> None:
    """Test seam + SIGHUP hook: re-detect on next call."""
    get_host_profile.cache_clear()
