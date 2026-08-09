"""GPU-profile ConfigMap CAS + autoswe-orchestrator reconcile (Phase 4).

Split out of ``cli/k3s.py`` to keep that module under the line ceiling. Two jobs:

* ``record_gpu_profile_cas`` writes the single source of truth (the
  ``meeting-scribe-gpu-profile`` ConfigMap) through an optimistic-concurrency
  compare-and-swap: read with its resourceVersion, modify, ``kubectl replace`` (which
  enforces the resourceVersion), retry on the 409 conflict. This - not a
  create-or-replace, which is last-writer-wins - is what prevents meeting-scribe and
  autosre from losing each other's profile update.
* ``reconcile_autoswe`` scales ONLY the orchestrator (by component label) 0/1 to gate
  the GPU, preferring a ``helm upgrade --reuse-values`` of the autoswe chart (so a
  later helm upgrade does not silently revert a bare ``kubectl scale``) and never
  touching ``journey-server`` (it is a separate Deployment).

All cluster I/O goes through an injectable ``run``/``run_user`` seam so the
orchestration is unit-tested without a live cluster.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from meeting_scribe.k3s._core import _env_for_kubeconfig, _sudo_if_needed

_AUTOSWE_NS = "autoswe"
_AUTOSWE_RELEASE = "autoswe"
_GPU_PROFILE_CM = "meeting-scribe-gpu-profile"
_GPU_PROFILE_NS = "kube-system"
_ORCHESTRATOR_SELECTOR = "app.kubernetes.io/component=orchestrator"

# (returncode, combined-stdout+stderr). Injectable for tests.
Run = Callable[..., "tuple[int, str]"]
RunUser = Callable[[list], "tuple[int, str]"]


def _live_run(argv: list, input: str | None = None) -> tuple[int, str]:
    p = subprocess.run(  # noqa: S603
        _sudo_if_needed(argv),
        input=input,
        capture_output=True,
        text=True,
        timeout=900,
        env=_env_for_kubeconfig(),
        check=False,
    )
    return p.returncode, (p.stdout + p.stderr).strip()


def _live_run_user(argv: list) -> tuple[int, str]:
    p = subprocess.run(  # noqa: S603
        ["systemctl", "--user", *argv],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=30,
        check=False,  # noqa: S607
    )
    return p.returncode, (p.stdout + p.stderr).strip()


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def record_gpu_profile_cas(
    profile: str, owner: str, *, run: Run | None = None, attempts: int = 5
) -> bool:
    """Write the profile/owner into the gpu-profile ConfigMap via resourceVersion CAS.

    Create if absent; otherwise read-modify-replace preserving resourceVersion so a
    concurrent writer's update is never lost (409 -> re-read + retry). updatedAt is
    recorded for audit only, never as the arbiter. Returns True on success."""
    run = run or _live_run
    for _ in range(max(1, attempts)):
        rc, out = run(
            ["kubectl", "get", "configmap", _GPU_PROFILE_CM, "-n", _GPU_PROFILE_NS, "-o", "json"]
        )
        if rc != 0:
            # Absent -> create. A create race (already-exists) loops to re-read + CAS.
            rc2, out2 = run(
                [
                    "kubectl",
                    "create",
                    "configmap",
                    _GPU_PROFILE_CM,
                    "-n",
                    _GPU_PROFILE_NS,
                    f"--from-literal=profile={profile}",
                    f"--from-literal=owner={owner}",
                    f"--from-literal=updatedAt={_now_iso()}",
                ]
            )
            if rc2 == 0:
                return True
            if "already exists" in out2.lower():
                continue
            return False
        try:
            obj = json.loads(out)
        except json.JSONDecodeError:
            return False
        data = obj.setdefault("data", {})
        data["profile"] = profile
        data["owner"] = owner
        data["updatedAt"] = _now_iso()
        # Keep metadata.resourceVersion so `kubectl replace` is a true compare-and-swap.
        rc3, out3 = run(["kubectl", "replace", "-f", "-"], input=json.dumps(obj))
        if rc3 == 0:
            return True
        low = out3.lower()
        if "conflict" in low or "please apply your changes to the latest version" in low:
            continue  # optimistic-concurrency 409 -> re-read + retry
        return False
    return False


def autoswe_chart_dir() -> Path | None:
    """Locate the autoswe Helm chart: AUTOSWE_CHART_DIR, else the appliance default."""
    env = os.environ.get("AUTOSWE_CHART_DIR")
    if env:
        p = Path(env)
        return p if (p / "Chart.yaml").is_file() else None
    default = Path("/data/repos/autoswe/helm/autoswe")
    return default if (default / "Chart.yaml").is_file() else None


def _autoswe_release_exists(run: Run) -> bool:
    rc, _ = run(["helm", "status", _AUTOSWE_RELEASE, "-n", _AUTOSWE_NS, "-o", "json"])
    return rc == 0


def reconcile_autoswe(replicas: int, *, run: Run | None = None) -> tuple[str, bool]:
    """Scale ONLY the orchestrator (StatefulSet, by component label) to 0/1.

    Preferred path: `helm upgrade --reuse-values --set orchestrator.replicaCount=<n>`
    so the desired state is declarative (a later helm upgrade won't revert it) and
    journey-server's replicaCount is untouched. If the chart/release is absent, fall
    back to a label-scoped `kubectl scale statefulset` (never `--all`, never the
    journey-server Deployment). Returns (path, ok)."""
    run = run or _live_run
    chart = autoswe_chart_dir()
    if chart is not None and _autoswe_release_exists(run):
        rc, _ = run(
            [
                "helm",
                "upgrade",
                _AUTOSWE_RELEASE,
                str(chart),
                "-n",
                _AUTOSWE_NS,
                "--reuse-values",
                "--set",
                f"orchestrator.replicaCount={replicas}",
            ]
        )
        if rc == 0:
            return ("helm", True)
    rc, _ = run(
        [
            "kubectl",
            "scale",
            "-n",
            _AUTOSWE_NS,
            "statefulset",
            "-l",
            _ORCHESTRATOR_SELECTOR,
            f"--replicas={replicas}",
        ]
    )
    return ("kubectl", rc == 0)


def disable_autoswe_host_units(units: tuple[str, ...], *, run_user: RunUser | None = None) -> None:
    """Staged host-unit retirement: stop + DISABLE the legacy autoswe host units so the
    k3s workload is authoritative. Acceptance is disabled+inactive (the unit files still
    exist while compat runs; a later release removes them). Best effort, never raises."""
    run_user = run_user or _live_run_user
    for unit in units:
        run_user(["stop", unit])
        run_user(["disable", unit])
