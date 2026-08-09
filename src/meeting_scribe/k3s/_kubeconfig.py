"""k3s kubeconfig helpers - path resolution, env, and operator access setup.

Verbatim port of the monorepo ``sddc.commands.k3s._kubeconfig`` (no private
imports). Lets the appliance operator run ``kubectl``/``helm`` without sudo by
making ``k3s.yaml`` group-readable, in every context (interactive, ssh-command,
scripts) - not just an interactive shell with ``KUBECONFIG`` exported.
"""

from __future__ import annotations

import getpass
import os
import pwd
import subprocess
from pathlib import Path

K3S_KUBECONFIG = "/etc/rancher/k3s/k3s.yaml"

# The operator runs kubectl/helm without sudo by making k3s.yaml group-readable
# (k3s rewrites it to root:root 0600 on every restart unless told otherwise).
# Group `sudo`: the appliance operator is a member and any sudoer can already
# `sudo cat` it, so this grants no new access - and it covers EVERY context
# (interactive, ssh-command, scripts), unlike a per-user KUBECONFIG shell export.
_KUBECONFIG_GROUP = "sudo"


def _k3s_kubeconfig() -> Path:
    """Return the k3s kubeconfig path."""
    return Path(K3S_KUBECONFIG)


def _env_for_kubeconfig() -> dict | None:
    """Return env dict with KUBECONFIG set to k3s kubeconfig."""
    kc = _k3s_kubeconfig()
    if kc.exists():
        return {**os.environ, "KUBECONFIG": str(kc)}
    return None


def _setup_operator_kubeconfig(operator: str | None = None) -> tuple[bool, str]:
    """Let the operator run ``kubectl``/``helm`` without sudo, in every context.

    The appliance ``kubectl`` is a symlink to the k3s binary whose wrapper reads
    the root-owned ``/etc/rancher/k3s/k3s.yaml`` (``0600``) and ignores
    ``~/.kube/config`` unless ``KUBECONFIG`` is set - and a shell ``KUBECONFIG``
    export only covers interactive shells, not ``ssh host 'kubectl …'`` or
    scripts. So instead make ``k3s.yaml`` group-readable by the ``sudo`` group
    (``write-kubeconfig-{mode,group}`` in config.yaml persists this across k3s
    restarts; here we also apply it immediately so no restart is needed). Any
    sudoer can already ``sudo cat`` it, so this grants no new access. Then point
    the operator's ``~/.kube/config`` at the live file via a symlink (no copy to
    drift when k3s rotates the admin cert) so ``helm`` and default-path tools
    work too.

    Idempotent; a no-op when the operator is root (root reads k3s.yaml directly).
    """
    operator = operator or getpass.getuser()
    if operator == "root":
        return True, "operator is root - reads k3s.yaml directly"
    try:
        home = Path(pwd.getpwnam(operator).pw_dir)
    except KeyError:
        return False, f"unknown operator user {operator!r}"
    src = _k3s_kubeconfig()
    if not src.exists():
        return False, f"{src} not found - is k3s installed?"
    kube_dir = home / ".kube"
    dest = kube_dir / "config"
    try:
        # 1. Group-read k3s.yaml NOW (config.yaml persists it across restarts).
        subprocess.run(  # noqa: S603
            ["sudo", "chgrp", _KUBECONFIG_GROUP, str(src)],  # noqa: S607
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        subprocess.run(  # noqa: S603
            ["sudo", "chmod", "0640", str(src)],  # noqa: S607
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        # 2. Operator-owned ~/.kube/config -> the live k3s.yaml (symlink, no drift).
        subprocess.run(  # noqa: S603
            ["sudo", "install", "-d", "-m", "0700", "-o", operator, "-g", operator, str(kube_dir)],  # noqa: S607
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        subprocess.run(  # noqa: S603
            ["sudo", "-u", operator, "ln", "-sfn", str(src), str(dest)],  # noqa: S607
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except subprocess.CalledProcessError as e:
        return False, f"operator kubeconfig setup failed: {(e.stderr or '').strip()[:200]}"
    except subprocess.TimeoutExpired:
        return False, "operator kubeconfig setup timed out"
    return True, (
        f"k3s.yaml group-readable ({_KUBECONFIG_GROUP}:0640) + {dest} -> {src} (operator {operator})"
    )
