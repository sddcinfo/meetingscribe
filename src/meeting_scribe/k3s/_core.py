"""meeting-scribe k3s - shared constants + pure/impure helpers (no Click).

Every helper is idempotent and safe to re-run. No shell scripts. Conventions:

* ``click.ClickException`` instead of ``SddcError``;
* the meeting-scribe repo root is ``config.PROJECT_ROOT`` (this code always runs
  inside the operator's public clone); the autosre root is discovered from the
  operator's home;
* the autoswe stack and the ``sddc``-CLI shelling are dropped (out of scope);
* ``_ensure_helm`` installs helm so a blank box needs nothing preinstalled.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import click

# Re-exported so importers of ``k3s._core`` keep resolving these helpers.
from meeting_scribe.k3s._checks import (
    _check_arch as _check_arch,
)
from meeting_scribe.k3s._checks import (
    _check_command as _check_command,
)
from meeting_scribe.k3s._checks import (
    _check_cuda as _check_cuda,
)
from meeting_scribe.k3s._checks import (
    _check_disk_space as _check_disk_space,
)
from meeting_scribe.k3s._checks import (
    _check_nvidia_driver as _check_nvidia_driver,
)
from meeting_scribe.k3s._checks import (
    _check_ram as _check_ram,
)
from meeting_scribe.k3s._kubeconfig import (
    _KUBECONFIG_GROUP,
    K3S_KUBECONFIG,  # noqa: F401  (re-export)
    _env_for_kubeconfig,
    _k3s_kubeconfig,
    _setup_operator_kubeconfig,
)
from meeting_scribe.minimum_versions import HELM_VERSION, K3S_VERSION
from meeting_scribe.net import resumable_download, url_read

# Kubernetes namespace and release name (the hyphenated runtime identifier).
K3S_NAMESPACE = "meeting-scribe"
K3S_RELEASE = "meeting-scribe"

# Shared helm --wait budget for every deploy entry point (k3s deploy, provision,
# upgrade, reinstall). With container images pre-pulled (see _predeploy +
# the images-pull command), the wait only covers model load from local disk, so
# this is comfortable headroom rather than a download window.
DEFAULT_DEPLOY_WAIT_TIMEOUT = 900

# Overall wall-clock budget for a strict `--stack all` image pre-pull. It covers
# the ~10 GB autosre vLLM image plus the 24-27 GB scribe ASR/TTS images on a slow
# uplink. ONE number bounds the strict pull AND sizes every caller's outer _run
# timeout (PREPULL_BUDGET_S + margin), so the runner never cuts the pull off early.
PREPULL_BUDGET_S = 7200

# k3s paths.
K3S_BIN = "/usr/local/bin/k3s"
K3S_SERVICE = "k3s"

# NVIDIA paths.
NVIDIA_CONTAINER_TOOLKIT_REPO = "https://nvidia.github.io/libnvidia-container"


# ---------------------------------------------------------------------------
# Repo discovery
# ---------------------------------------------------------------------------


def _meeting_scribe_root() -> Path:
    """Resolve the meetingscribe repo root.

    This code always runs inside the operator's public clone, so the canonical
    answer is ``config.PROJECT_ROOT``. Importing lazily keeps this module free of
    a hard config dependency for the pure helpers.
    """
    from meeting_scribe.config import PROJECT_ROOT

    return PROJECT_ROOT


def _helm_chart_path() -> Path:
    """Return the path to the helm/meeting-scribe/ directory."""
    return _meeting_scribe_root() / "helm" / "meeting-scribe"


def _autosre_root() -> Path:
    """Return the autosre repo root.

    On a provisioned appliance the clones are siblings under the code-repo root
    (``/data/repos/autosre``, via ``paths.repo_root()``). In the dev monorepo the
    public checkouts sit side by side under ``repos/`` (``repos/autosre`` or the
    legacy ``repos/auto-sre``). A stale ``~/autosre`` from a pre-/data/repos
    install must never win over the canonical repo-root clone, so it is the last
    resort, not the first.
    """
    from meeting_scribe.paths import repo_root

    ms_root = _meeting_scribe_root()
    candidates = [
        repo_root() / "autosre",
        ms_root.parent / "autosre",
        ms_root.parent / "auto-sre",
        Path.home() / "autosre",
    ]
    for c in candidates:
        if (c / "helm" / "autosre").exists():
            return c
    return repo_root() / "autosre"


def _autosre_helm_chart_path() -> Path:
    """Return the path to the helm/autosre/ directory."""
    return _autosre_root() / "helm" / "autosre"


# ---------------------------------------------------------------------------
# k3s installation helpers
# ---------------------------------------------------------------------------


def _k3s_installed() -> bool:
    """Check if the k3s binary is installed."""
    return Path(K3S_BIN).exists()


def _k3s_service_active() -> bool:
    """Check if k3s systemd service is active."""
    try:
        result = subprocess.run(  # noqa: S603
            ["systemctl", "is-active", K3S_SERVICE],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=10,
        )
        return result.stdout.strip() == "active"
    except Exception:
        return False


_K3S_CONFIG_PATH = Path("/etc/rancher/k3s/config.yaml")

# Use CIDRs that don't conflict with the GB10 WiFi AP (10.42.0.0/24 = meeting-scribe AP).
# Traefik (k3s's bundled ingress) AND servicelb (klipper LoadBalancer) are BOTH
# disabled: nothing routes through k3s ingress - backends are reached by ClusterIP
# directly from the host app, and the host services bind real host ports (:443 app,
# :80 captive, :4443 net_daemon). servicelb is the critical one: its svclb daemonset
# claims host ports for LoadBalancer services and DNAT-hijacks :443/:80 to traefik,
# silently stealing meeting-scribe's admin HTTPS + captive portal. Disabling both
# keeps the host ports free.
_K3S_CONFIG_YAML = f"""\
cluster-cidr: "10.244.0.0/16"
service-cidr: "10.96.0.0/12"
write-kubeconfig-mode: "0640"
write-kubeconfig-group: "{_KUBECONFIG_GROUP}"
disable:
  - traefik
  - servicelb
"""


def _write_k3s_config() -> None:
    """Write /etc/rancher/k3s/config.yaml before k3s installation."""
    # NamedTemporaryFile, not mktemp: mktemp returns a predictable name with a
    # window before the write, so a pre-planted symlink at that name could
    # redirect the content the root `cp` then copies into place.
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as fh:
        fh.write(_K3S_CONFIG_YAML)
        tmp = Path(fh.name)
    try:
        subprocess.run(  # noqa: S603
            ["sudo", "mkdir", "-p", "/etc/rancher/k3s"],  # noqa: S607
            check=True,
            capture_output=True,
        )
        subprocess.run(  # noqa: S603
            ["sudo", "cp", str(tmp), str(_K3S_CONFIG_PATH)],  # noqa: S607
            check=True,
            capture_output=True,
        )
    finally:
        tmp.unlink(missing_ok=True)


def reconcile_k3s_config() -> bool:
    """Converge config.yaml to the desired content; return True if changed.

    Install is idempotent-SKIP when k3s is already active, so config added AFTER
    the original install (e.g. a new ``disable:`` entry) would never reach an
    existing box - exactly how traefik/servicelb survived on older installs.
    Calling this on every install makes the config convergent: if it drifted,
    rewrite it and restart k3s so it removes the now-disabled addons. No-op (no
    restart) when already current.
    """
    current = subprocess.run(  # noqa: S603
        ["sudo", "cat", str(_K3S_CONFIG_PATH)],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,  # noqa: S607
    ).stdout
    if current.strip() == _K3S_CONFIG_YAML.strip():
        return False
    _write_k3s_config()
    subprocess.run(
        ["sudo", "systemctl", "restart", "k3s"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    return True


# Compose-era daemons. k3s ships and runs its OWN embedded containerd
# (/run/k3s/containerd) - these standalone units bind nothing on a k3s-only box.
# Leaving them enabled lets a stray `docker compose` resurrect the eradicated
# localhost backend path, so we mask them.
_LEGACY_RUNTIME_UNITS = ("docker.service", "docker.socket", "containerd.service")


def mask_legacy_container_runtimes() -> bool:
    """Disable + mask the standalone docker/containerd daemons (k3s-only invariant).

    k3s' embedded containerd is a child of the k3s process, NOT the systemd
    ``containerd.service``, so masking the system units never touches the runtime
    that serves the pods. Idempotent. Returns True if any unit changed.
    """
    changed = False
    for unit in _LEGACY_RUNTIME_UNITS:
        state = subprocess.run(  # noqa: S603
            ["systemctl", "is-enabled", unit],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,  # noqa: S607
        ).stdout.strip()
        if state == "masked":
            continue
        present = (
            subprocess.run(  # noqa: S603
                ["systemctl", "cat", unit],  # noqa: S607
                capture_output=True,
                text=True,
                check=False,  # noqa: S607
            ).returncode
            == 0
        )
        if not present:
            continue  # clean box that never had docker - nothing to mask
        subprocess.run(  # noqa: S603
            ["sudo", "systemctl", "disable", "--now", unit],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        subprocess.run(  # noqa: S603
            ["sudo", "systemctl", "mask", unit],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        changed = True
    return changed


_K3S_VERSION = K3S_VERSION
_K3S_RELEASE = f"https://github.com/k3s-io/k3s/releases/download/{_K3S_VERSION}"
_K3S_BINARY_URL = f"{_K3S_RELEASE}/k3s-arm64"
_K3S_SHA_URL = f"{_K3S_RELEASE}/sha256sum-arm64.txt"


def _download_k3s_binary(dest: Path) -> tuple[bool, str]:
    """Download + sha256-verify the k3s binary with a resumable, retrying fetch.

    Verification matters because we install with ``INSTALL_K3S_SKIP_DOWNLOAD=true``
    (the installer then skips its own checksum step), so this fetch is the only
    integrity gate before the binary is copied into ``/usr/local/bin``.
    """
    click.echo(f"  Downloading k3s binary from GitHub ({_K3S_VERSION}) ...")
    return resumable_download(
        _K3S_BINARY_URL,
        dest,
        label="k3s binary",
        sha256_url=_K3S_SHA_URL,
        sha_asset="k3s-arm64",
        executable=True,
    )


def _install_k3s() -> tuple[bool, str]:
    """Install k3s via the official install script.

    We pre-stage the k3s binary ourselves with a resumable fetch, then run the
    install script with ``INSTALL_K3S_SKIP_DOWNLOAD=true``. The script's own
    embedded download restarts from byte 0 on every retry, so it never finishes
    on a link that drops connections partway through the ~60 MB transfer (the
    exact failure customers hit on hotel / captive uplinks). Staging the binary
    first lets us resume across drops. Returns (success, detail).
    """
    if _k3s_service_active():
        return True, "k3s service already active"

    # Write config.yaml first so k3s picks up the correct CIDRs on first boot.
    _write_k3s_config()

    click.echo("Installing k3s ...")
    try:
        tmp_dir = Path(tempfile.mkdtemp())
        tmp_script = tmp_dir / "k3s-install.sh"

        # The installer script is tiny and has no published checksum (it is the
        # vendor's own bootstrap), so a fresh retrying read is the right tool.
        try:
            tmp_script.write_bytes(url_read("https://get.k3s.io"))
        except OSError as e:
            return False, f"installer script download failed: {e}"

        # Stage the binary ourselves (resumable) so the install script never has
        # to pull it over the flaky link.
        tmp_binary = tmp_dir / "k3s-arm64"
        ok, detail = _download_k3s_binary(tmp_binary)
        if not ok:
            tmp_script.unlink(missing_ok=True)
            return False, detail
        subprocess.run(  # noqa: S603
            ["sudo", "cp", str(tmp_binary), "/usr/local/bin/k3s"],  # noqa: S607
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["sudo", "chmod", "755", "/usr/local/bin/k3s"],  # noqa: S607
            check=True,
            capture_output=True,  # noqa: S607
        )

        install_result = subprocess.run(  # noqa: S603
            ["sudo", "INSTALL_K3S_SKIP_DOWNLOAD=true", "sh", str(tmp_script)],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=180,
            env={**os.environ, "INSTALL_K3S_SKIP_DOWNLOAD": "true"},
        )

        tmp_script.unlink(missing_ok=True)

        if install_result.returncode != 0:
            return False, f"k3s install failed: {install_result.stderr[:500]}"

        # Give the invoking operator a private kubeconfig so kubectl/helm run
        # without sudo (a chmod on k3s.yaml does NOT persist - k3s rewrites it to
        # root:root 0600 on every restart - and 0644 would expose cluster-admin).
        ok, detail = _setup_operator_kubeconfig()
        if not ok:
            return False, f"k3s installed but operator kubeconfig setup failed: {detail}"

        return True, "k3s installed"
    except subprocess.TimeoutExpired:
        return False, "k3s install timed out"
    except Exception as e:
        return False, str(e)


# NOTE: the k8s NVIDIA device plugin is intentionally NOT installed. GPU access
# uses the passthrough model (runtimeClassName: nvidia + NVIDIA_VISIBLE_DEVICES=
# all), so the single GB10 GPU is shared by all inference pods without
# nvidia.com/gpu scheduler accounting (which would strand pods on a 1-GPU node).


def _ensure_nvidia_gpu_runtime() -> tuple[bool, str]:
    """Force the nvidia-container-runtime into LEGACY mode so GPU pods can start.

    The inference charts request the GPU via ``runtimeClassName: nvidia`` +
    ``NVIDIA_VISIBLE_DEVICES=all``. In the toolkit's default ``auto`` mode the
    runtime can resolve that to CDI mode and inject the built-in
    ``management.nvidia.com/gpu=all`` device. ``nvidia-ctk cdi generate`` only
    emits the ``nvidia.com/gpu`` kind, never ``management.nvidia.com/gpu``, so
    that device is unresolvable and the container fails to CREATE (``StartError``,
    exit 128), CrashLoopBackOff'ing with no log (it never ran). Legacy mode
    injects the GPU via the prestart hook + ``NVIDIA_VISIBLE_DEVICES`` and never
    touches CDI, so it is immune to this. The runtime reads its config at each
    container create, so no containerd restart is needed; the next pod create (or
    the crashing pod's next restart) picks it up. Idempotent."""
    try:
        proc = subprocess.run(
            [  # noqa: S607
                "sudo",
                "nvidia-ctk",
                "config",
                "--in-place",
                "--set",
                "nvidia-container-runtime.mode=legacy",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0:
            return (
                False,
                f"setting nvidia runtime legacy mode failed: {(proc.stderr or proc.stdout).strip()[:200]}",
            )
        return True, "nvidia-container-runtime set to legacy mode (GPU via NVIDIA_VISIBLE_DEVICES)"
    except FileNotFoundError:
        return False, "nvidia-ctk not found (toolkit install incomplete)"
    except subprocess.TimeoutExpired:
        return False, "nvidia-ctk config timed out"
    except Exception as e:
        return False, str(e)


def _install_nvidia_container_toolkit() -> tuple[bool, str]:
    """Install NVIDIA Container Toolkit for containerd + generate the GPU CDI spec."""
    if shutil.which("nvidia-ctk"):
        # Toolkit present, but a fresh box can still lack the CDI spec the runtime
        # needs (apt install does not generate it). Ensure it before returning so
        # re-running install self-heals a missing spec.
        ok, detail = _ensure_nvidia_gpu_runtime()
        return ok, f"nvidia-ctk already installed; {detail}"

    click.echo("Installing NVIDIA Container Toolkit ...")

    keyring = "/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg"
    repo = NVIDIA_CONTAINER_TOOLKIT_REPO
    try:
        gpgkey = url_read(f"{repo}/gpgkey")
        proc = subprocess.run(  # noqa: S603
            ["sudo", "gpg", "--batch", "--yes", "--dearmor", "-o", keyring],  # noqa: S607
            input=gpgkey,
            capture_output=True,
            timeout=60,
        )
        if proc.returncode != 0:
            return False, f"gpg --dearmor failed: {proc.stderr.decode()[:200]}"

        source = url_read(f"{repo}/stable/deb/nvidia-container-toolkit.list").decode()
        source = source.replace("deb https://", f"deb [signed-by={keyring}] https://")
        proc = subprocess.run(
            ["sudo", "tee", "/etc/apt/sources.list.d/nvidia-container-toolkit.list"],  # noqa: S607
            input=source.encode(),
            capture_output=True,
            timeout=60,
        )
        if proc.returncode != 0:
            return False, f"writing apt source failed: {proc.stderr.decode()[:200]}"

        subprocess.run(["sudo", "apt-get", "update"], timeout=120, check=True)  # noqa: S607
        subprocess.run(
            ["sudo", "apt-get", "install", "-y", "nvidia-container-toolkit"],  # noqa: S607
            timeout=120,
            check=True,
        )

        # k3s auto-detects nvidia-container-runtime and regenerates its OWN
        # embedded containerd config from the template on restart, registering
        # the `nvidia` RuntimeClass the inference pods request.
        subprocess.run(["sudo", "systemctl", "restart", "k3s"], timeout=120, check=True)  # noqa: S607

        # Generate the GPU CDI spec the runtime needs to resolve the GPU; apt does
        # not. Without it the GPU pods fail to create (StartError).
        ok, cdi_detail = _ensure_nvidia_gpu_runtime()
        if not ok:
            return False, f"NVIDIA Container Toolkit installed but {cdi_detail}"
        return True, f"NVIDIA Container Toolkit installed; {cdi_detail}"
    except subprocess.CalledProcessError as e:
        return False, f"apt install failed (exit {e.returncode})"
    except subprocess.TimeoutExpired:
        return False, "NVIDIA Container Toolkit install timed out"
    except Exception as e:
        return False, str(e)


# ---------------------------------------------------------------------------
# helm installation
# ---------------------------------------------------------------------------

_HELM_VERSION = HELM_VERSION
_HELM_TARBALL_URL = f"https://get.helm.sh/helm-{_HELM_VERSION}-linux-arm64.tar.gz"
# Optional pre-staged binary for the offline path (set by an offline provisioner
# that downloaded helm ahead of time). When present and executable it is used
# verbatim - no network.
_HELM_STAGED_ENV = "MEETING_SCRIBE_HELM_BINARY"


def _ensure_helm() -> tuple[bool, str]:
    """Ensure ``helm`` is on PATH; install v3 to /usr/local/bin if missing.

    Online: download the official linux-arm64 tarball and install the ``helm``
    binary. Offline: if ``$MEETING_SCRIBE_HELM_BINARY`` points at a pre-staged
    helm binary, install that instead of touching the network. Idempotent.
    """
    if shutil.which("helm"):
        return True, "helm already installed"

    staged = os.environ.get(_HELM_STAGED_ENV)
    if staged and Path(staged).is_file():
        try:
            subprocess.run(  # noqa: S603
                ["sudo", "install", "-m", "0755", staged, "/usr/local/bin/helm"],  # noqa: S607
                check=True,
                capture_output=True,
                text=True,
                timeout=60,
            )
            return True, f"helm installed from staged binary {staged}"
        except subprocess.CalledProcessError as e:
            return False, f"installing staged helm failed: {(e.stderr or '').strip()[:200]}"

    click.echo(f"Installing helm {_HELM_VERSION} (linux-arm64) ...")
    try:
        tmp_dir = Path(tempfile.mkdtemp())
        tarball = tmp_dir / "helm.tar.gz"
        ok, detail = resumable_download(
            _HELM_TARBALL_URL,
            tarball,
            label="helm tarball",
            sha256_url=f"{_HELM_TARBALL_URL}.sha256sum",
            max_time=300,
        )
        if not ok:
            return False, detail
        subprocess.run(  # noqa: S603
            ["tar", "-xzf", str(tarball), "-C", str(tmp_dir)],  # noqa: S607
            check=True,
            capture_output=True,  # noqa: S607
        )
        helm_bin = tmp_dir / "linux-arm64" / "helm"
        if not helm_bin.exists():
            return False, "helm binary not found in downloaded tarball"
        subprocess.run(  # noqa: S603
            ["sudo", "install", "-m", "0755", str(helm_bin), "/usr/local/bin/helm"],  # noqa: S607
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
        return True, f"helm {_HELM_VERSION} installed to /usr/local/bin/helm"
    except subprocess.CalledProcessError as e:
        return False, f"helm install failed: {(e.stderr or '').strip()[:200]}"
    except subprocess.TimeoutExpired:
        return False, "helm install timed out"
    except Exception as e:
        return False, str(e)


# ---------------------------------------------------------------------------
# Image import helpers (k3s-native - Docker is not used)
# ---------------------------------------------------------------------------


def _crictl_image_exists(image_name: str) -> bool:
    """Check if an image is already present in k3s containerd (via `k3s ctr`)."""
    try:
        result = subprocess.run(
            ["sudo", "k3s", "ctr", "images", "list", "-q"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except Exception:
        return False
    if result.returncode != 0:
        return False
    refs = set(result.stdout.split())
    candidates = {image_name, f"docker.io/{image_name}", f"docker.io/library/{image_name}"}
    return bool(refs & candidates)


def _k3s_ctr_import_path(tar_path: Path, *, timeout: int = 1800) -> tuple[bool, str]:
    """Import an OCI tarball from a file path into k3s containerd.

    Points ``k3s ctr`` at the file directly so containerd reads it from disk -
    essential for the multi-GB ML images (scribe-tts/asr, pyannote-diarize are
    24-27 GB) where buffering the whole tar into memory would OOM the box.
    """
    try:
        result = subprocess.run(  # noqa: S603
            ["sudo", "k3s", "ctr", "images", "import", str(tar_path)],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if result.returncode != 0:
            return False, result.stderr.strip()[:300]
        return True, result.stdout.strip()
    except subprocess.TimeoutExpired:
        return False, f"k3s ctr images import timed out after {timeout}s for {tar_path.name}"
    except FileNotFoundError:
        return False, "k3s not found"
    except Exception as e:
        return False, str(e)


# ---------------------------------------------------------------------------
# Wedged-release recovery: a `helm upgrade --install --wait` that is killed mid
# operation (outer timeout, OOM, Ctrl-C) leaves the release in a pending-* lock
# that makes the NEXT upgrade fail with "another operation in progress". Clear it
# so a plain re-run of bootstrap/upgrade converges instead of failing.
# ---------------------------------------------------------------------------


def _last_deployed_revision(release: str, namespace: str) -> int | None:
    """Return the highest helm revision whose status is ``deployed``, or None."""
    result = subprocess.run(  # noqa: S603
        _sudo_if_needed(["helm", "history", release, "-n", namespace, "-o", "json"]),
        capture_output=True,
        text=True,
        timeout=30,
        env=_env_for_kubeconfig(),
        check=False,
    )
    if result.returncode != 0:
        return None
    try:
        history = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    revs = [
        int(h["revision"]) for h in history if h.get("status") == "deployed" and "revision" in h
    ]
    return max(revs) if revs else None


def _helm_recover_uninstall(release: str, namespace: str) -> None:
    """Uninstall a wedged release (the no-prior-good-revision recovery path)."""
    subprocess.run(  # noqa: S603
        _sudo_if_needed(
            ["helm", "uninstall", release, "-n", namespace, "--ignore-not-found", "--wait"]
        ),
        capture_output=True,
        text=True,
        timeout=360,
        env=_env_for_kubeconfig(),
        check=False,
    )
    click.echo(f"  uninstalled wedged release {release}.")


def _helm_recover_rollback(release: str, namespace: str, revision: int) -> bool:
    """Roll a wedged release back to a known-good revision. Returns success."""
    result = subprocess.run(  # noqa: S603
        _sudo_if_needed(
            [
                "helm",
                "rollback",
                release,
                str(revision),
                "-n",
                namespace,
                "--wait",
                "--timeout",
                "300s",
            ]
        ),
        capture_output=True,
        text=True,
        timeout=360,
        env=_env_for_kubeconfig(),
        check=False,
    )
    if result.returncode == 0:
        click.echo(f"  rolled {release} back to revision {revision}.")
        return True
    click.secho(
        f"  rollback of {release} failed ({(result.stderr or '').strip()[:160]}); uninstalling.",
        fg="yellow",
    )
    return False


def _ensure_release_unwedged(release: str, namespace: str) -> None:
    """Clear a pending-* helm lock before a deploy so the upgrade can proceed.

    No-op when the release is absent or in a terminal state (``deployed``/
    ``failed``/``superseded``) - a plain ``upgrade --install`` overwrites those
    fine. Only the pending-* / uninstalling locks block the next operation.
    """
    result = subprocess.run(  # noqa: S603
        _sudo_if_needed(["helm", "status", release, "-n", namespace, "-o", "json"]),
        capture_output=True,
        text=True,
        timeout=30,
        env=_env_for_kubeconfig(),
        check=False,
    )
    if result.returncode != 0:
        return  # release does not exist yet - nothing to unwedge
    try:
        status = (json.loads(result.stdout).get("info") or {}).get("status", "")
    except json.JSONDecodeError:
        return
    if status not in ("pending-install", "pending-upgrade", "pending-rollback", "uninstalling"):
        return
    click.secho(
        f"  helm release {release} is wedged in '{status}' - recovering before deploy.",
        fg="yellow",
    )
    if status == "pending-install":
        _helm_recover_uninstall(release, namespace)
        return
    rev = _last_deployed_revision(release, namespace)
    if rev is not None and _helm_recover_rollback(release, namespace, rev):
        return
    _helm_recover_uninstall(release, namespace)


# ---------------------------------------------------------------------------
# Helm helpers
# ---------------------------------------------------------------------------


def _helm_install_chart(
    release: str,
    chart_path: str | Path,
    namespace: str = K3S_NAMESPACE,
    values_file: str | Path | None = None,
    wait_timeout: int = 300,
    extra_args: list[str] | None = None,
) -> tuple[bool, str]:
    """Run ``helm upgrade --install`` (non-blocking) and return (success, detail).

    We deliberately do NOT pass ``--wait``: the caller drives a rollout-keyed,
    crash-aware waiter (``_predeploy.wait_for_rollout``) instead, so a broken
    rollout aborts the instant a pod CrashLoopBackOffs rather than blocking the
    full timeout and collapsing into an opaque "context deadline exceeded".
    ``success`` here means helm applied the manifests, not that the pods are
    ready.
    """
    # A prior deploy killed mid-rollout can leave the release pending-*, which
    # makes THIS upgrade fail with "another operation in progress". Clear that
    # lock first so a re-run converges.
    _ensure_release_unwedged(release, namespace)
    args = [
        "upgrade",
        "--install",
        release,
        str(chart_path),
        "--namespace",
        namespace,
        "--create-namespace",
    ]
    if values_file:
        args += ["--values", str(values_file)]
    if extra_args:
        args += extra_args
    # No --wait: the rollout wait is the caller's job. Keep a bounded --timeout so
    # any chart hooks cannot hang. The helm apply itself returns in seconds.
    args += ["--timeout", "120s"]

    helm_cmd = _sudo_if_needed(["helm"] + args)
    env = _env_for_kubeconfig()

    try:
        result = subprocess.run(helm_cmd, capture_output=True, text=True, timeout=180, env=env)  # noqa: S603
        ok = result.returncode == 0
        # On failure the real reason is on stderr ("Error: timed out waiting for
        # the condition", a pod's last state, ...). helm also prints an
        # informational "Release X does not exist. Installing it now." to stdout
        # on a first --install, so preferring stdout here would mask the actual
        # error with that NOTICE. Surface stderr first when the command failed.
        detail = (result.stdout if ok else (result.stderr or result.stdout)) or ""
        return ok, detail[:800]
    except subprocess.TimeoutExpired:
        return False, "helm apply timed out after 180s"
    except Exception as e:
        return False, str(e)


def _helm_pyannote_enabled() -> bool:
    """Return True if the deployed Helm release has pyannote enabled."""
    cmd = _sudo_if_needed(["helm", "get", "values", K3S_RELEASE, "-n", K3S_NAMESPACE, "-o", "json"])
    try:
        result = subprocess.run(  # noqa: S603
            cmd, capture_output=True, text=True, timeout=15, env=_env_for_kubeconfig()
        )
        if result.returncode != 0:
            return False
        import json

        vals = json.loads(result.stdout)
        return bool(vals.get("pyannote", {}).get("enabled", False))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Systemd helpers
# ---------------------------------------------------------------------------


def _reinstall_meeting_scribe_unit() -> None:
    """Regenerate meeting-scribe.service from the current install-service template.

    Re-installing atomically removes any stale Docker dependencies from the
    on-disk unit (After=docker.service / ExecStartPre=gb10 up) without
    interrupting the running service.
    """
    ms_root = _meeting_scribe_root()
    py = str(ms_root / ".venv" / "bin" / "python3")
    result = subprocess.run(  # noqa: S603
        [py, "-m", "meeting_scribe", "install-service", "--no-start"],
        capture_output=True,
        text=True,
        check=False,
        cwd=str(ms_root),
    )
    if result.returncode != 0:
        raise click.ClickException(
            f"meeting-scribe install-service failed:\n{(result.stderr or result.stdout).strip()[:300]}"
        )
    reload = subprocess.run(
        ["systemctl", "--user", "daemon-reload"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,  # noqa: S607
    )
    if reload.returncode != 0:
        raise click.ClickException(f"systemctl daemon-reload failed: {reload.stderr.strip()[:200]}")


def _systemd_restart_unit(unit: str, timeout: int = 120) -> tuple[bool, str]:
    """Restart a systemd user unit and wait for it to reach active state."""
    try:
        result = subprocess.run(  # noqa: S603
            ["systemctl", "--user", "restart", unit],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return result.returncode == 0, result.stdout + result.stderr
    except Exception as e:
        return False, str(e)


# ---------------------------------------------------------------------------
# Pinned-ClusterIP enforcement + endpoint health
# ---------------------------------------------------------------------------


def _list_service_clusterips() -> dict[tuple[str, str], str]:
    """Map (namespace, service) -> live ClusterIP for the whole cluster."""
    cmd = _sudo_if_needed(["kubectl", "get", "svc", "-A", "-o", "json"])
    try:
        result = subprocess.run(  # noqa: S603
            cmd, capture_output=True, text=True, timeout=20, env=_env_for_kubeconfig()
        )
    except Exception as e:
        raise click.ClickException(f"kubectl get svc -A: {e}") from e
    if result.returncode != 0:
        raise click.ClickException(f"kubectl get svc -A failed: {result.stderr.strip()[:200]}")
    live: dict[tuple[str, str], str] = {}
    for item in json.loads(result.stdout).get("items", []):
        meta = item.get("metadata", {})
        ip = item.get("spec", {}).get("clusterIP") or ""
        live[(meta.get("namespace", ""), meta.get("name", ""))] = ip
    return live


def _ensure_pinned_clusterips(pins: dict[tuple[str, str], str]) -> None:
    """Pre-helm guard for chart-pinned Service ClusterIPs.

    ``spec.clusterIP`` is immutable, so a Service that already exists with a
    different IP (pre-pin install, restored cluster) would fail the helm
    upgrade with an opaque immutable-field error: delete it here and let helm
    recreate it pinned (pods are untouched; the VIP blip is seconds). A pin
    held by a DIFFERENT service (lower-band dynamic-fallback collision, rare)
    is a hard error naming the offender.
    """
    live = _list_service_clusterips()
    holders = {ip: key for key, ip in live.items() if ip}
    for (namespace, name), ip in pins.items():
        holder = holders.get(ip)
        if holder is not None and holder != (namespace, name):
            raise click.ClickException(
                f"Pinned ClusterIP {ip} for {namespace}/{name} is already held by "
                f"{holder[0]}/{holder[1]} - free that Service before deploying."
            )
        current = live.get((namespace, name))
        if current and current != ip:
            click.echo(f"  re-pinning {namespace}/{name}: {current} -> {ip} (delete + recreate)")
            cmd = _sudo_if_needed(
                ["kubectl", "delete", "svc", name, "-n", namespace, "--ignore-not-found"]
            )
            result = subprocess.run(  # noqa: S603
                cmd, capture_output=True, text=True, timeout=30, env=_env_for_kubeconfig()
            )
            if result.returncode != 0:
                raise click.ClickException(
                    f"kubectl delete svc {name}: {result.stderr.strip()[:200]}"
                )


def _deploy_replicas(namespace: str, name: str) -> int | None:
    """Return a deployment's desired ``spec.replicas``, or None when absent.

    None also covers "kubectl unavailable / RBAC denied" - the caller treats it
    as "cannot determine" and does not attempt a scale.
    """
    cmd = _sudo_if_needed(
        ["kubectl", "get", "deploy", name, "-n", namespace, "-o", "jsonpath={.spec.replicas}"]
    )
    try:
        result = subprocess.run(  # noqa: S603
            cmd, capture_output=True, text=True, timeout=15, env=_env_for_kubeconfig(), check=False
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    try:
        return int(result.stdout.strip())
    except ValueError:
        return None


def scale_deploy_up(namespace: str, name: str, replicas: int = 1) -> tuple[bool, str]:
    """Scale a deployment up to ``replicas`` ONLY when it is currently below it.

    Idempotent: a no-op (returning success) when the deployment is already at or
    above ``replicas``, so a warm backend is never bounced. Used to bring the
    shared, idle-scaled-to-0 translate vLLM back without ever scaling a running
    one down - this never lowers a replica count.
    """
    current = _deploy_replicas(namespace, name)
    if current is None:
        return False, f"deploy {namespace}/{name} not found or unreadable"
    if current >= replicas:
        return True, f"{namespace}/{name} already at {current} replica(s)"
    cmd = _sudo_if_needed(
        ["kubectl", "scale", "-n", namespace, "deploy", name, f"--replicas={replicas}"]
    )
    try:
        result = subprocess.run(  # noqa: S603
            cmd, capture_output=True, text=True, timeout=60, env=_env_for_kubeconfig(), check=False
        )
    except Exception as e:
        return False, str(e)[:200]
    if result.returncode != 0:
        return False, (result.stderr or result.stdout).strip()[:200]
    return True, f"scaled {namespace}/{name} {current} -> {replicas}"


def _health_check_endpoint(url: str, timeout: int = 5) -> tuple[bool, str]:
    """GET /health on a ClusterIP URL; return (ok, detail)."""
    import urllib.error
    import urllib.request

    health_url = url.rstrip("/") + "/health"
    try:
        req = urllib.request.urlopen(health_url, timeout=timeout)  # noqa: S310
        return req.status == 200, f"HTTP {req.status}"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
    except Exception as e:
        return False, str(e)[:100]


# ---------------------------------------------------------------------------
# kubectl invocation helpers
# ---------------------------------------------------------------------------


def _sudo_if_needed(cmd: list[str]) -> list[str]:
    """Prepend ``sudo -n -E`` when the k3s kubeconfig is not readable by the caller.

    ``-n`` (non-interactive) is load-bearing: the operator has NOPASSWD sudo, but
    if cached credentials are unavailable ``-n`` fails fast with a clear error
    instead of blocking on a TTY password prompt - these commands frequently run
    as captured subprocesses with no controlling terminal.
    """
    kc = _k3s_kubeconfig()
    if kc.exists() and not os.access(kc, os.R_OK):
        return ["sudo", "-n", "-E"] + cmd
    return cmd
