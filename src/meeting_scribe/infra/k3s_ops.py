"""k3s pod operations for the runtime self-healing paths (k3s-only).

Replaces the docker-compose ``compose_restart`` used by the ASR recovery
supervisor and the long-audio diarization retry loop. The backends are k3s
Deployments, so "restart a backend" is ``kubectl rollout restart`` of the
release-prefixed Deployment - NOT a bare model name (the chart names are
``meeting-scribe-vllm-asr`` / ``meeting-scribe-tts`` / ``meeting-scribe-pyannote``,
so targeting bare ``vllm-asr`` would hit a nonexistent Deployment and silently
stop recovering the backend).
"""

from __future__ import annotations

import json
import subprocess

from meeting_scribe.k3s._core import (
    K3S_NAMESPACE,
    K3S_RELEASE,
    _env_for_kubeconfig,
    _sudo_if_needed,
)

# Accepted component suffixes → the chart Deployment is ``<release>-<component>``.
_COMPONENTS = frozenset({"vllm-asr", "tts", "pyannote"})


def k3s_restart(component: str, *, timeout: int = 90) -> None:
    """Roll-restart a meeting-scribe backend Deployment (``kubectl rollout restart``).

    ``component`` is the chart suffix (``vllm-asr`` / ``tts`` / ``pyannote``); the
    Deployment targeted is the release-prefixed ``meeting-scribe-<component>``.
    Raises ``subprocess.CalledProcessError`` on failure (callers already wrap this
    in try/except so a failed restart never takes down the server).
    """
    if component not in _COMPONENTS:
        raise ValueError(f"unknown backend component {component!r}; known: {sorted(_COMPONENTS)}")
    deploy = f"{K3S_RELEASE}-{component}"
    cmd = _sudo_if_needed(
        ["kubectl", "rollout", "restart", f"deployment/{deploy}", "-n", K3S_NAMESPACE]
    )
    subprocess.run(  # noqa: S603
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=True,
        env=_env_for_kubeconfig(),
    )


def k3s_rollout_in_progress(component: str, *, timeout: int = 15) -> bool:
    """Report whether a backend Deployment's rollout has not yet converged.

    Why this exists: a rollout restart issued while the previous rollout is
    still warming (pyannote takes ~150s to become ready) kills the recovery
    already in flight and extends the outage. Callers use this to hold fire
    until the deployment converges before issuing another restart.

    ``component`` is the chart suffix (``vllm-asr`` / ``tts`` / ``pyannote``);
    the Deployment inspected is the release-prefixed ``meeting-scribe-<component>``.
    Raises ``subprocess.CalledProcessError`` on kubectl failure (callers wrap
    this best-effort so a broken check never disables recovery).
    """
    if component not in _COMPONENTS:
        raise ValueError(f"unknown backend component {component!r}; known: {sorted(_COMPONENTS)}")
    deploy = f"{K3S_RELEASE}-{component}"
    cmd = _sudo_if_needed(
        ["kubectl", "get", f"deployment/{deploy}", "-n", K3S_NAMESPACE, "-o", "json"]
    )
    result = subprocess.run(  # noqa: S603
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=True,
        env=_env_for_kubeconfig(),
    )
    obj = json.loads(result.stdout)
    meta = obj.get("metadata", {})
    spec = obj.get("spec", {})
    status = obj.get("status", {})
    generation = meta.get("generation", 0)
    observed = status.get("observedGeneration", 0)
    desired = spec.get("replicas", 1)
    updated = status.get("updatedReplicas", 0)
    ready = status.get("readyReplicas", 0)
    unavailable = status.get("unavailableReplicas", 0)
    return observed < generation or updated < desired or ready < desired or unavailable > 0
