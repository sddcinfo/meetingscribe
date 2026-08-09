"""Scoped boot-time pod reconcile for the GB10 GPU backends.

The reboot zombie: after a host reboot the kubelet can lose a GPU pod's sandbox
during the reboot window, leaving it ``0/1 Unknown`` (or stuck ``Pending`` /
``CrashLoopBackOff``) and never rescheduled, AND vLLM's engine core can fail to
initialize against a not-yet-settled GPU and crash-loop. Probes cannot self-heal
the lost-sandbox variant (they do not run against an ``Unknown`` pod), and an
in-place restart does not fix an engine-init crash that needs a fresh sandbox.
The fix both cases share is: delete the wedged pod so its Deployment recreates
it, and keep retrying until the backend is genuinely Ready. That is what the CLI
watch loop drives; this module is the scoped, pure-where-possible selection +
delete logic.

Two scopes:
  * ``meeting-scribe`` - the three chart backends (vllm-asr, tts, pyannote). Its
    unit does NOT order before meeting-scribe.service: that front-end runs as a
    delladmin USER unit, and a system unit cannot order across the manager
    boundary. The front-end's own retry loop (runtime/init.py + backend_health)
    is the real readiness gate. This unit exists only for the wedge that loop
    cannot fix: a lost-sandbox / Unknown pod needs a delete, not a restart.
  * ``autosre`` - the 35B translation vLLM ``autosre-vllm-local``, which has no
    boot-heal of its own. Healed by a separate, non-blocking unit so a slow or
    re-crashing 35B never delays meeting-scribe startup.

Hard scope: a pod is only ever a target if it matches one of the explicit
``BACKENDS`` specs (namespace + instance + component). That allowlist is what
keeps every other pod, and a HEALTHY backend, untouched. ``_stuck`` only fires
on genuinely-wedged states, so a warm 35B is never deleted (honoring "never stop
the warm 35B").
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass

from meeting_scribe.k3s._core import _sudo_if_needed
from meeting_scribe.k3s._kubeconfig import _env_for_kubeconfig

SCOPES = ("meeting-scribe", "autosre")


@dataclass(frozen=True)
class BackendSpec:
    """One GPU backend the reconcile is allowed to act on, by chart labels."""

    scope: str
    namespace: str
    instance: str  # app.kubernetes.io/instance
    component: str  # app.kubernetes.io/component

    @property
    def deployment(self) -> str:
        return f"{self.instance}-{self.component}"


# The complete allowlist. Nothing outside this is ever a target.
BACKENDS: tuple[BackendSpec, ...] = (
    BackendSpec("meeting-scribe", "meeting-scribe", "meeting-scribe", "vllm-asr"),
    BackendSpec("meeting-scribe", "meeting-scribe", "meeting-scribe", "tts"),
    BackendSpec("meeting-scribe", "meeting-scribe", "meeting-scribe", "pyannote"),
    BackendSpec("autosre", "autosre", "autosre", "vllm-local"),
)

# Per-state grace before a wedged pod is deleted. A lost/crash pod is genuinely
# broken, so a short grace is enough. A young ``Pending`` is normal (image pull,
# scheduling, device-plugin registration, init-container retry), so it gets a
# long grace; only an OLD Pending (the pre-reboot wedge) is touched.
DEFAULT_MIN_AGE_LOST_S = 45.0
DEFAULT_MIN_AGE_PENDING_S = 300.0

# A Running/Pending container in one of these waiting reasons is wedged, not
# still starting.
_CRASH_WAITING_REASONS = frozenset(
    {
        "CrashLoopBackOff",
        "ImagePullBackOff",
        "ErrImagePull",
        "CreateContainerError",
        "CreateContainerConfigError",
        "RunContainerError",
    }
)
# A container that has restarted at least this many times AND last exited
# nonzero is a cold-start crash loop (the live vLLM-ASR engine-init case), even
# in the brief window where its waiting reason is not yet CrashLoopBackOff.
_CRASH_RESTART_THRESHOLD = 3


@dataclass(frozen=True)
class ReconcileTarget:
    """A backend pod selected for deletion, with how to delete it."""

    scope: str
    namespace: str
    name: str
    component: str
    phase: str
    category: str  # "lost" | "crash" | "pending"
    reason: str
    age_s: float


# --- shell-out seams (monkeypatched in tests) ------------------------------


def _kubectl(args: list[str], *, timeout: int) -> subprocess.CompletedProcess:
    cmd = _sudo_if_needed(["kubectl", *args])
    return subprocess.run(  # noqa: S603 - fixed argv, no shell
        cmd, capture_output=True, text=True, timeout=timeout, env=_env_for_kubeconfig(), check=False
    )


def _pod_age_s(pod: dict, now: float) -> float:
    """Seconds since the pod started, falling back to creation; 0.0 if unknown."""
    import datetime

    status = pod.get("status") or {}
    meta = pod.get("metadata") or {}
    stamp = status.get("startTime") or meta.get("creationTimestamp")
    if not stamp:
        return 0.0
    try:
        dt = datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    return max(0.0, now - dt.timestamp())


def match_backend(pod: dict) -> BackendSpec | None:
    """Return the BackendSpec this pod is, or None. The whole allowlist."""
    meta = pod.get("metadata") or {}
    ns = meta.get("namespace")
    labels = meta.get("labels") or {}
    inst = labels.get("app.kubernetes.io/instance")
    comp = labels.get("app.kubernetes.io/component")
    for b in BACKENDS:
        if ns == b.namespace and inst == b.instance and comp == b.component:
            return b
    return None


def _stuck(pod: dict) -> tuple[str, str] | None:
    """Return ``(category, reason)`` if the pod is wedged, else None.

    category is ``lost`` (Unknown/Failed: sandbox gone, force-delete safe),
    ``crash`` (a container in a crash/pull/create backoff, or restartCount past
    the threshold with a nonzero last exit: the engine-init loop), or ``pending``
    (generic Pending, only acted on after the long grace). A Running pod whose
    containers are all Ready is healthy and never returned.
    """
    meta = pod.get("metadata") or {}
    if meta.get("deletionTimestamp"):
        return None  # already terminating; leave it alone
    status = pod.get("status") or {}
    phase = status.get("phase") or "Unknown"
    if phase in ("Unknown", "Failed"):
        return ("lost", f"phase={phase} (sandbox lost / never rescheduled)")
    for cs in status.get("containerStatuses") or []:
        if cs.get("ready"):
            continue
        waiting = (cs.get("state") or {}).get("waiting") or {}
        wreason = waiting.get("reason")
        if wreason in _CRASH_WAITING_REASONS:
            return ("crash", f"container {cs.get('name')} {wreason}")
        last = (cs.get("lastState") or {}).get("terminated") or {}
        exit_code = last.get("exitCode")
        if cs.get("restartCount", 0) >= _CRASH_RESTART_THRESHOLD and exit_code not in (0, None):
            return (
                "crash",
                f"container {cs.get('name')} restartCount={cs.get('restartCount')} exit={exit_code}",
            )
    if phase == "Pending":
        return ("pending", "phase=Pending (never started)")
    return None


def select_stuck_pods(
    items: list[dict],
    *,
    now: float,
    scope: str,
    min_age_lost_s: float = DEFAULT_MIN_AGE_LOST_S,
    min_age_pending_s: float = DEFAULT_MIN_AGE_PENDING_S,
) -> list[ReconcileTarget]:
    """Pure selector: the in-scope, wedged, past-grace backend pods to delete."""
    targets: list[ReconcileTarget] = []
    for pod in items:
        spec = match_backend(pod)
        if spec is None or spec.scope != scope:
            continue
        st = _stuck(pod)
        if st is None:
            continue
        category, reason = st
        age = _pod_age_s(pod, now)
        grace = min_age_pending_s if category == "pending" else min_age_lost_s
        if age < grace:
            continue
        meta = pod.get("metadata") or {}
        status = pod.get("status") or {}
        targets.append(
            ReconcileTarget(
                scope=spec.scope,
                namespace=spec.namespace,
                name=meta.get("name", ""),
                component=spec.component,
                phase=status.get("phase") or "Unknown",
                category=category,
                reason=reason,
                age_s=age,
            )
        )
    return targets


def _host_boot_epoch() -> float:
    """Host boot time as a Unix epoch (from ``/proc/stat`` ``btime``), 0.0 if unknown.

    The boot-heal trusts a backend as Ready only when it (re)started AFTER this
    time. In the first seconds after a reboot the API still serves the PRE-reboot
    pods as ``Running`` + ready (their sandbox is already gone; the kubelet has not
    yet flipped them to ``Unknown``). A one-shot Ready check then exits on that
    stale status and the backends never heal. Anchoring "Ready" to a post-boot
    start makes the watch loop keep going until genuinely-fresh pods are up.
    """
    try:
        with open("/proc/stat", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("btime "):
                    return float(line.split()[1])
    except OSError, ValueError, IndexError:
        pass
    return 0.0


def _pod_started_epoch(pod: dict) -> float | None:
    """Unix epoch the pod (re)started, from ``status.startTime`` / creation; None if absent."""
    import datetime

    status = pod.get("status") or {}
    meta = pod.get("metadata") or {}
    stamp = status.get("startTime") or meta.get("creationTimestamp")
    if not stamp:
        return None
    try:
        return datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _pod_ready(pod: dict, *, min_started_epoch: float = 0.0) -> bool:
    status = pod.get("status") or {}
    if (status.get("phase") or "") != "Running":
        return False
    cstatuses = status.get("containerStatuses") or []
    if not (bool(cstatuses) and all(cs.get("ready") for cs in cstatuses)):
        return False
    if min_started_epoch > 0.0:
        started = _pod_started_epoch(pod)
        # A pod recorded as started BEFORE the host booted is a stale pre-reboot
        # zombie whose Running status the API has not reconciled to Unknown yet;
        # do not trust it. Small skew so a pod that came up right at boot is kept.
        if started is None or started < min_started_epoch - 5.0:
            return False
    return True


def backends_ready(
    items: list[dict], *, expected: set[str], min_started_epoch: float = 0.0
) -> bool:
    """True when every EXPECTED component has a Running, all-ready pod.

    ``expected`` is the dynamic set from ``expected_components`` (only backends
    whose Deployment is present with replicas>=1), so a scaled-to-0 or absent
    backend is never waited on. ``min_started_epoch`` (the boot epoch at boot-heal
    time) rejects a pod whose Running status predates the reboot (the stale-zombie
    race); 0.0 (the default) trusts any Running+ready pod.
    """
    if not expected:
        return True
    ready: set[str] = set()
    for pod in items:
        spec = match_backend(pod)
        if spec is not None and _pod_ready(pod, min_started_epoch=min_started_epoch):
            ready.add(spec.component)
    return expected <= ready


# --- live cluster reads -----------------------------------------------------


def namespaces_for(scope: str) -> list[str]:
    return sorted({b.namespace for b in BACKENDS if b.scope == scope})


def api_ready() -> bool:
    """True when the k3s API answers ``/readyz`` (best-effort, short timeout)."""
    try:
        return _kubectl(["get", "--raw=/readyz"], timeout=10).returncode == 0
    except Exception:
        return False


def node_ready() -> bool:
    """True when at least one node reports a Ready condition (best-effort)."""
    try:
        r = _kubectl(["get", "nodes", "-o", "json"], timeout=15)
        if r.returncode != 0:
            return False
        for node in json.loads(r.stdout).get("items", []):
            for c in (node.get("status") or {}).get("conditions") or []:
                if c.get("type") == "Ready" and c.get("status") == "True":
                    return True
    except Exception:
        return False
    return False


def namespace_exists(ns: str) -> bool:
    try:
        return _kubectl(["get", "ns", ns, "--no-headers"], timeout=10).returncode == 0
    except Exception:
        return False


def cluster_ready_for(scope: str) -> bool:
    """API up, a Ready node, and the scope's namespaces present.

    ``After=k3s.service`` only orders after the unit starts, not after the
    cluster is usable, so the watch preflight gates on this before counting its
    window.
    """
    if not (api_ready() and node_ready()):
        return False
    return all(namespace_exists(ns) for ns in namespaces_for(scope))


def list_scope_pods(scope: str) -> list[dict]:
    """Pod objects across the scope's namespaces. Empty on a transient failure
    (the caller's watch loop retries, never exits on a single read error)."""
    items: list[dict] = []
    for ns in namespaces_for(scope):
        try:
            r = _kubectl(["get", "pods", "-n", ns, "-o", "json"], timeout=20)
        except Exception:
            continue
        if r.returncode != 0:
            continue
        try:
            items.extend(json.loads(r.stdout).get("items", []))
        except json.JSONDecodeError:
            continue
    return items


def expected_components(scope: str) -> set[str] | None:
    """Components whose Deployment exists with replicas>=1, or None if unreadable.

    The three return shapes carry distinct meanings the caller must NOT conflate:
      * ``None``: a read could not be confirmed (the deploy list raised, returned
        nonzero, or produced undecodable JSON). Right after a reboot the apiserver
        is still settling and these reads flap. Treating a failed read as "empty"
        is exactly what made the 2026-07-08 09:43:51 boot-heal a silent no-op while
        the 35B sat at replicas=1: the blown deploy read looked like "nothing
        enabled", so the heal exited before it ever looked at a pod.
      * ``set()``: a CONFIRMED read that found no enabled backend (absent or scaled
        to 0, e.g. the 35B in a non-local mode). Nothing to wait on.
      * a non-empty set: the components whose Deployment is present at replicas>=1.

    Because a failed read now returns None (fail-open), the caller retries against
    its --api-wait deadline instead of healing against a phantom-empty cluster.
    """
    by_ns: dict[str, dict[str, int]] = {}
    for ns in namespaces_for(scope):
        try:
            r = _kubectl(["get", "deploy", "-n", ns, "-o", "json"], timeout=20)
        except Exception:
            return None
        if r.returncode != 0:
            return None
        try:
            deploys = json.loads(r.stdout).get("items", [])
        except json.JSONDecodeError:
            return None
        by_ns[ns] = {
            (d.get("metadata") or {}).get("name", ""): (d.get("spec") or {}).get("replicas", 0) or 0
            for d in deploys
        }
    out: set[str] = set()
    for b in BACKENDS:
        if b.scope != scope:
            continue
        if by_ns.get(b.namespace, {}).get(b.deployment, 0) >= 1:
            out.add(b.component)
    return out


def delete_pod(
    target: ReconcileTarget, *, force: bool = False, timeout: int = 60
) -> tuple[bool, str]:
    """Delete one wedged pod so its Deployment recreates it.

    A ``lost`` pod (sandbox already gone) is force-deleted immediately. A
    ``crash``/``pending`` pod still has a live container that may hold tens of GiB
    of GPU memory, so it gets a short graceful delete (let it terminate and
    RELEASE the GPU before the replacement schedules); the watch loop escalates
    to ``force=True`` on the next cycle only if that exact pod is still present.
    """
    use_force = force or target.category == "lost"
    args = [
        "delete",
        "pod",
        target.name,
        "-n",
        target.namespace,
        "--ignore-not-found",
        "--grace-period=0" if use_force else "--grace-period=20",
    ]
    if use_force:
        args.append("--force")
    try:
        r = _kubectl(args, timeout=timeout)
    except Exception as e:
        return False, str(e)[:200]
    if r.returncode != 0:
        return False, (r.stderr or r.stdout).strip()[:200]
    return True, (r.stdout or "deleted").strip()[:200]
