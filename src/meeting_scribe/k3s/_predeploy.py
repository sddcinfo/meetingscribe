"""Deploy-prep helpers for the k3s deploy path: online image pre-pull + failure
diagnostics.

Pre-pull moves the big container-image pull OUT of the bounded ``helm --wait``. On
a cold box ``helm upgrade --install --wait`` pulls the ~10 GB vLLM image (and the
24-27 GB scribe ASR/TTS images) inline and overruns its deadline; pulling them into
containerd while the box is still online lets the later wait cover only model load
from local disk. The diagnostics turn an opaque helm timeout into the actionable
per-pod cause. Lives in its own module so ``_core``/``cli.k3s`` stay under the
file-size ceiling; it depends on ``_core`` one-way (never the reverse), so there is
no import cycle.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import click
import yaml

from meeting_scribe import paths
from meeting_scribe.k3s._core import _crictl_image_exists, _env_for_kubeconfig, _sudo_if_needed
from meeting_scribe.minimum_versions import NVIDIA_DRIVER_MAJOR_MIN


def _pod_spec_images(doc: object) -> list[str]:
    """Collect container + initContainer images from one rendered manifest doc.

    Handles workloads that wrap a pod template (Deployment/StatefulSet/DaemonSet/
    Job - anything with spec.template.spec) and a bare Pod (spec.containers).
    Skips containers with imagePullPolicy Never (locally-loaded, never pulled).
    Reads the parsed YAML structurally on purpose: a literal ``image:`` line can
    appear inside an unrelated ConfigMap data blob (autosre renders one via
    --set-file), so text-grepping ``image:`` would pull garbage refs.
    """
    if not isinstance(doc, dict):
        return []
    spec = doc.get("spec")
    if not isinstance(spec, dict):
        return []
    pod_spec = spec
    template = spec.get("template")
    if isinstance(template, dict) and isinstance(template.get("spec"), dict):
        pod_spec = template["spec"]
    images: list[str] = []
    for key in ("initContainers", "containers"):
        containers = pod_spec.get(key)
        if not isinstance(containers, list):
            continue
        for container in containers:
            if not isinstance(container, dict):
                continue
            image = container.get("image")
            if not image or container.get("imagePullPolicy") == "Never":
                continue
            images.append(str(image))
    return images


def chart_image_refs(
    chart_path: str | Path,
    *,
    release: str,
    namespace: str,
    render_args: list[str] | None = None,
) -> list[str]:
    """Render a chart with `helm template` and return its container image refs.

    ``render_args`` MUST be the sanitized discovery args (e.g. a REDACTED HF
    token), never the real secret values: the meeting-scribe chart renders the HF
    token into a Secret, so real values would materialize the cleartext token in
    captured stdout. This function never logs that stdout, only the parsed refs.
    """
    cmd = ["helm", "template", release, str(chart_path), "--namespace", namespace]
    if render_args:
        cmd += render_args
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)  # noqa: S603
    except Exception as e:
        # surface a clean message, not a traceback
        raise click.ClickException(f"helm template failed for {chart_path}: {e}") from e
    if result.returncode != 0:
        # stderr only (never the rendered stdout, which may carry the Secret).
        raise click.ClickException(
            f"helm template failed for {chart_path}: {result.stderr.strip()[:300]}"
        )
    refs: list[str] = []
    seen: set[str] = set()
    for doc in yaml.safe_load_all(result.stdout):
        for image in _pod_spec_images(doc):
            if image not in seen:
                seen.add(image)
                refs.append(image)
    return refs


def _normalize_ctr_ref(ref: str) -> str:
    """Fully-qualify an image ref for `k3s ctr images pull` (docker.io default).

    k8s resolves unqualified names against docker.io implicitly; ``ctr`` does not.
    Mirror the candidate logic in _crictl_image_exists: a bare single-name image
    becomes ``docker.io/library/<name>``, ``org/name`` becomes ``docker.io/org/name``,
    and an already-qualified ref (registry host with a ``.``/``:`` or ``localhost``)
    is left untouched.
    """
    if "/" not in ref:
        return f"docker.io/library/{ref}"
    first = ref.split("/", 1)[0]
    if "." in first or ":" in first or first == "localhost":
        return ref
    return f"docker.io/{ref}"


def _is_permanent_pull_error(text: str) -> bool:
    """True for errors retrying can't fix: auth (private/forbidden) or missing image.

    A flaky link gives transient failures (timeouts, DNS 'try again', connection
    reset, TLS, 5xx) that retrying clears. Auth/not-found errors are permanent,
    so we fail fast with a clear cause instead of burning the shared deadline on
    doomed retries (the 403 a missing/private ghcr package returns is the case
    that motivated this).
    """
    t = text.lower()
    permanent = (
        "403 forbidden",
        "401 unauthorized",
        "access to the resource is denied",
        "denied",
        "forbidden",
        "unauthorized",
        "not found",
        "manifest unknown",
        "name unknown",
        "repository name not known",
    )
    return any(p in t for p in permanent)


def ctr_pull_image(
    ref: str,
    *,
    attempts: int = 4,
    per_image_timeout: int = 1800,
    deadline: float | None = None,
) -> tuple[bool, str]:
    """Pull one image into k3s containerd (k8s.io ns). No-op if already present.

    containerd resumes a pull layer-by-layer, so each retry continues an
    interrupted pull instead of restarting from zero. Each attempt is capped at
    ``per_image_timeout`` and, when given, at the time remaining to ``deadline``
    (an absolute ``time.monotonic()`` instant shared across a whole pre-pull run).
    Transient failures back off between attempts; a permanent auth/not-found
    error fails fast (see ``_is_permanent_pull_error``) rather than retrying.
    """
    normalized = _normalize_ctr_ref(ref)
    if _crictl_image_exists(ref) or _crictl_image_exists(normalized):
        return True, "present"
    last = ""
    for attempt in range(1, attempts + 1):
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False, last or "deadline exceeded before pull"
            timeout = int(min(per_image_timeout, remaining))
        else:
            timeout = per_image_timeout
        try:
            result = subprocess.run(  # noqa: S603
                ["sudo", "k3s", "ctr", "images", "pull", normalized],  # noqa: S607
                capture_output=True,
                text=True,
                timeout=max(1, timeout),
                check=False,
            )
        except subprocess.TimeoutExpired:
            last = f"attempt {attempt} timed out after {timeout}s"
        except Exception as e:
            last = f"attempt {attempt}: {e}"
        else:
            if result.returncode == 0:
                return True, "pulled"
            last = (result.stderr or result.stdout).strip()[:300] or f"exit {result.returncode}"
            if _is_permanent_pull_error(last):
                # Private/missing image or denied: retrying can't fix it. Fail now
                # with the actionable cause instead of exhausting the budget.
                return False, f"{last} (permanent: not retrying - image missing or not public?)"
        # Transient failure: back off before the next attempt (bounded by deadline).
        if attempt < attempts:
            backoff = min(5 * attempt, 30)
            if deadline is not None:
                backoff = min(backoff, max(0, deadline - time.monotonic()))
            if backoff > 0:
                time.sleep(backoff)
    return False, last or "pull failed"


def pull_refs(
    refs: list[str],
    *,
    strict: bool,
    attempts: int = 4,
    per_image_timeout: int = 1800,
    deadline: float | None = None,
) -> bool:
    """Pull a deduped image-ref list into containerd under one shared deadline.

    ``strict=True`` fails closed: raise a ClickException listing the refs left
    unpulled (on a pull failure or once ``deadline`` passes), so the installer
    stops BEFORE helm mutates a release. ``strict=False`` is the deploy-time
    safety net: log per ref and return without raising. Returns True iff every
    ref ended present.
    """
    unpulled: list[str] = []
    for ref in refs:
        ok, detail = ctr_pull_image(
            ref, attempts=attempts, per_image_timeout=per_image_timeout, deadline=deadline
        )
        click.echo(f"  image {ref}: {detail if ok else f'FAILED ({detail})'}")
        if not ok:
            unpulled.append(ref)
    if unpulled and strict:
        raise click.ClickException(
            "image pre-pull failed for: "
            + ", ".join(unpulled)
            + " (registry unreachable or budget exceeded). Re-run on a stable link."
        )
    return not unpulled


def prepull_chart_images(
    chart_path: str | Path,
    *,
    release: str,
    namespace: str,
    render_args: list[str] | None = None,
    strict: bool,
    attempts: int = 1,
    per_image_timeout: int = 120,
    deadline: float | None = None,
) -> bool:
    """Discover one chart's images and pull the absent ones (single-chart helper).

    Used by the in-deploy best-effort net (attempts=1, short timeout). The strict
    ``--stack all`` path aggregates refs across charts and calls pull_refs ONCE
    under a shared deadline, so it does NOT route through here.
    """
    refs = chart_image_refs(
        chart_path, release=release, namespace=namespace, render_args=render_args
    )
    return pull_refs(
        refs,
        strict=strict,
        attempts=attempts,
        per_image_timeout=per_image_timeout,
        deadline=deadline,
    )


# ---------------------------------------------------------------------------
# Model pre-flight: the vLLM/scribe pods run HF_HUB_OFFLINE=1, so the model
# weights must already be a COMPLETE local snapshot before deploy. The image
# pre-pull above only covers container images; a missing or half-pulled model
# is invisible to it and surfaces only as a 900 s helm --wait collapsing into
# an opaque "context deadline exceeded" while vLLM CrashLoopBackOffs. Catch it
# here in milliseconds, with a fix the operator can act on.
# ---------------------------------------------------------------------------


def chart_vllm_model_id(chart_path: str | Path) -> str | None:
    """Return the vLLM model repo-id the offline pod will demand.

    Reads ``vllm.model.id`` from the chart's values.yaml. Neither GPU profile
    overrides the id (shared and dedicated only retune memory knobs), so the
    chart default is authoritative. Returns None if the file or key is absent
    so the caller can skip the gate rather than fail a chart that has no vLLM.
    """
    values = Path(chart_path) / "values.yaml"
    try:
        doc = yaml.safe_load(values.read_text()) or {}
    except OSError, yaml.YAMLError:
        return None
    model = (doc.get("vllm") or {}).get("model") or {}
    model_id = model.get("id")
    return str(model_id) if model_id else None


def assert_gpu_driver_baseline() -> None:
    """Hard-block the deploy when the NVIDIA driver is below the validated baseline.

    The FP8 vLLM stack assumes driver >= the baseline (it is what unblocked the
    SM121 FP4-CUTLASS kernels on GB10); an older driver CrashLoopBackOffs the pod
    at kernel load regardless of model presence, surfacing only as a deploy
    timeout. Fail fast here with the fix instead. ``_check_nvidia_driver`` reads
    the floor from ``minimum_versions``.
    """
    from meeting_scribe.k3s._checks import _check_nvidia_driver

    ok, detail = _check_nvidia_driver()
    if not ok:
        raise click.ClickException(
            f"NVIDIA driver does not meet the baseline (>= {NVIDIA_DRIVER_MAJOR_MIN}): {detail}.\n"
            f"  The FP8 vLLM stack will CrashLoopBackOff on a driver below this baseline.\n"
            f"  Fix: sddc gb10 firmware apply  (updates the driver; may require a reboot),\n"
            f"  or: sddc gb10 remediate --component driver"
        )


def nvidia_runtime_mode() -> str | None:
    """The nvidia-container-runtime mode, or None if the config is absent/unreadable."""
    import re

    try:
        text = Path("/etc/nvidia-container-runtime/config.toml").read_text()
    except OSError:
        return None
    m = re.search(r'(?m)^\s*mode\s*=\s*"([^"]+)"', text)
    return m.group(1) if m else None


def assert_gpu_runtime_ready() -> None:
    """Hard-block the deploy unless the nvidia-container-runtime is in legacy mode.

    The charts request the GPU via ``runtimeClassName: nvidia`` +
    ``NVIDIA_VISIBLE_DEVICES``. In the toolkit's default ``auto`` mode the runtime
    can resolve that to CDI mode and inject the built-in
    ``management.nvidia.com/gpu=all`` device, which ``nvidia-ctk cdi generate``
    cannot produce (only ``nvidia.com/gpu``), so the container fails to CREATE
    (``StartError``, exit 128) and CrashLoopBackOffs with no log. Legacy mode
    injects via the prestart hook and never touches CDI, so it is immune."""
    mode = nvidia_runtime_mode()
    if mode is None:
        return  # toolkit not installed yet; the install path sets the mode.
    if mode != "legacy":
        raise click.ClickException(
            f"nvidia-container-runtime mode is '{mode}', not 'legacy'. In auto/CDI "
            f"mode the GPU container fails to CREATE (StartError: unresolvable CDI "
            f"devices management.nvidia.com/gpu=all) and CrashLoopBackOffs.\n"
            f"  Fix: sudo nvidia-ctk config --in-place --set nvidia-container-runtime.mode=legacy\n"
            f"  or:  sddc gb10 remediate --component gpu_runtime"
        )


def assert_offline_model_cached(model_id: str) -> None:
    """Fail fast if ``model_id`` is not a complete snapshot in the offline cache.

    Resolves the model through huggingface_hub's own offline path
    (``local_files_only=True``), the exact code the pod runs under
    HF_HUB_OFFLINE. A pass means the pod will find every shard; a partial or
    empty pull raises here before the bounded helm --wait, with the one
    actionable fix. Internet access does not help: the chart pins offline mode,
    so the weights must be local first.
    """
    hub = str(paths.hf_hub_cache_dir())
    try:
        from huggingface_hub import snapshot_download

        snapshot_download(repo_id=model_id, cache_dir=hub, local_files_only=True)
    except Exception as exc:
        raise click.ClickException(
            f"vLLM model '{model_id}' is not fully cached at {hub}.\n"
            f"  The pod runs HF_HUB_OFFLINE=1 and will CrashLoopBackOff "
            f"(LocalEntryNotFoundError) without a complete local snapshot.\n"
            f"  Internet access does not fix this: the chart pins offline mode, "
            f"so the weights must be pulled to disk first.\n"
            f"  Fix: meeting-scribe gb10 pull-models --include-shared\n"
            f"  (resolver said: {type(exc).__name__}: {str(exc)[:200]})"
        ) from exc


# ---------------------------------------------------------------------------
# Deploy failure diagnostics: turn an opaque helm "context deadline exceeded"
# into the actionable per-pod cause (ImagePullBackOff, Pending on GPU, ...).
# ---------------------------------------------------------------------------


def _fmt_terminated(name: str, terminated: dict | None, *, last: bool) -> str | None:
    """Format a container's terminated state with exit code + message, or None.

    The message is the diagnosis when there is no log: a StartError (the container
    never ran, e.g. an unresolvable GPU device) produces no container log, so this
    terminated message IS the cause. For a crashlooping pod that cause lives in
    ``lastState.terminated`` (``last=True``), not the current ``state``."""
    if not terminated or terminated.get("reason") in (None, "Completed"):
        return None
    code = terminated.get("exitCode")
    msg = terminated.get("message", "")
    extra = f" (exit {code})" if code is not None else ""
    if msg:
        extra += f": {msg.strip()[:240]}"
    return f"{name}: {'last ' if last else ''}{terminated['reason']}{extra}"


def _pod_blocking_reasons(pod: dict) -> list[str]:
    """Extract the waiting/terminated/unschedulable reasons from a pod's status."""
    reasons: list[str] = []
    status = pod.get("status", {})
    statuses = (status.get("initContainerStatuses") or []) + (status.get("containerStatuses") or [])
    for cs in statuses:
        name = cs.get("name")
        state = cs.get("state", {})
        waiting = state.get("waiting")
        if waiting and waiting.get("reason"):
            msg = waiting.get("message", "")
            reasons.append(f"{name}: {waiting['reason']}{(' - ' + msg[:120]) if msg else ''}")
        # Current terminated state, plus lastState: a CrashLoopBackOff pod's
        # CURRENT state is `waiting`, but the actual cause (StartError + message,
        # exit code) is in lastState.terminated. Surface both so the failure names
        # itself inline instead of needing a manual `kubectl describe`.
        for term in (
            _fmt_terminated(name, state.get("terminated"), last=False),
            _fmt_terminated(name, cs.get("lastState", {}).get("terminated"), last=True),
        ):
            if term:
                reasons.append(term)
    for cond in status.get("conditions", []) or []:
        if (
            cond.get("type") == "PodScheduled"
            and cond.get("status") == "False"
            and cond.get("reason")
        ):
            reasons.append(f"scheduling: {cond['reason']} {cond.get('message', '')[:120]}".strip())
    return reasons


def _pod_is_crashing(reasons: list[str]) -> bool:
    """True when a pod's blocking reasons indicate a container that ran and died
    (CrashLoopBackOff / Error), as opposed to one still pulling or unschedulable.
    Those are the pods whose own log holds the cause, so they get a log dump."""
    return any(("CrashLoopBackOff" in r) or r.endswith(": Error") for r in reasons)


def _dump_crash_log(namespace: str, pod_name: str, *, tail: int = 30) -> None:
    """Print the crashing container's log so the cause is not opaque.

    Prefers ``--previous`` (the run that actually died; the live container is
    usually mid-restart with no output yet), falling back to the current log.
    Best-effort: any kubectl failure is swallowed, the phase line already
    printed by the caller stands on its own.
    """
    for prev in (["--previous"], []):
        try:
            result = subprocess.run(  # noqa: S603
                _sudo_if_needed(
                    ["kubectl", "logs", "-n", namespace, pod_name, "--tail", str(tail), *prev]
                ),
                capture_output=True,
                text=True,
                timeout=20,
                env=_env_for_kubeconfig(),
                check=False,
            )
        except Exception:
            continue
        if result.returncode == 0 and result.stdout.strip():
            label = "previous" if prev else "current"
            click.secho(f"    --- {pod_name} ({label}) log, last {tail} lines ---", fg="yellow")
            for line in result.stdout.strip().splitlines()[-tail:]:
                click.echo(f"    {line}")
            return
    # No log at all: the container never produced output (it failed to START, not
    # mid-run). The cause is the terminated reason/message printed above, not a log.
    click.secho(
        f"    (no container log for {pod_name}: it failed to start, see the reason above)",
        fg="yellow",
    )


def dump_pod_diagnostics(namespace: str) -> None:
    """Print each pod's phase + blocking reason so an opaque helm timeout is actionable."""
    try:
        result = subprocess.run(  # noqa: S603
            _sudo_if_needed(["kubectl", "get", "pods", "-n", namespace, "-o", "json"]),
            capture_output=True,
            text=True,
            timeout=20,
            env=_env_for_kubeconfig(),
            check=False,
        )
        if result.returncode != 0:
            click.secho(
                f"  (could not read pods in {namespace}: {result.stderr.strip()[:160]})",
                fg="yellow",
            )
            return
        items = json.loads(result.stdout).get("items", [])
    except Exception as e:
        click.secho(f"  (pod diagnostics unavailable: {e})", fg="yellow")
        return
    if not items:
        click.secho(f"  no pods in namespace {namespace} (helm created none).", fg="yellow")
        return
    click.secho(f"\n  --- {namespace} pod diagnostics ---", bold=True)
    for pod in items:
        name = pod.get("metadata", {}).get("name", "?")
        phase = pod.get("status", {}).get("phase", "Unknown")
        reasons = _pod_blocking_reasons(pod)
        click.echo(f"  {name:50s} {phase}" + (("  " + "; ".join(reasons)) if reasons else ""))
        if _pod_is_crashing(reasons):
            _dump_crash_log(namespace, name)


# ---------------------------------------------------------------------------
# Rollout-keyed fast-fail waiter. Replaces helm --wait (which blocks opaquely
# and, crucially, on a namespace-wide pod poll could pass on a STALE rollout
# because the old ReplicaSet is Ready before the new generation starts). This
# keys readiness on each workload's observedGeneration so it only passes when the
# NEW revision is rolled out, and aborts the instant a pod CrashLoopBackOffs.
# ---------------------------------------------------------------------------


def _kubectl_json(args: list[str]) -> list[dict]:
    """Run a read-only ``kubectl ... -o json`` and return ``.items`` (best-effort)."""
    try:
        result = subprocess.run(  # noqa: S603
            _sudo_if_needed(["kubectl", *args, "-o", "json"]),
            capture_output=True,
            text=True,
            timeout=20,
            env=_env_for_kubeconfig(),
            check=False,
        )
        if result.returncode != 0:
            return []
        return json.loads(result.stdout).get("items", [])
    except Exception:
        return []


def _rollout_complete(obj: dict) -> bool:
    """True when a Deployment/StatefulSet has fully rolled out its CURRENT
    generation. Mirrors ``kubectl rollout status``: the controller must have
    observed the current generation, every desired replica must be updated, ready
    and (Deployment) available, with no leftover old replicas / (StatefulSet) the
    current revision must equal the update revision."""
    kind = obj.get("kind", "")
    meta = obj.get("metadata", {})
    spec = obj.get("spec", {})
    status = obj.get("status", {})
    gen = meta.get("generation")
    observed = status.get("observedGeneration")
    if gen is not None and (observed is None or observed < gen):
        return False  # controller has not yet seen the new spec
    desired = spec.get("replicas", 1)
    ready = status.get("readyReplicas") or 0
    updated = status.get("updatedReplicas") or 0
    if ready < desired or updated < desired:
        return False
    if kind == "Deployment":
        total = status.get("replicas") or 0
        available = status.get("availableReplicas") or 0
        return total == updated and available >= desired
    if kind == "StatefulSet":
        cur = status.get("currentRevision")
        upd = status.get("updateRevision")
        return cur is None or upd is None or cur == upd
    return True


def _find_crashing_pod(namespace: str) -> tuple[str, list[str]] | None:
    """Return (name, reasons) for the first pod that ran and died
    (CrashLoopBackOff/Error), or None. Its own log holds the cause."""
    for pod in _kubectl_json(["get", "pods", "-n", namespace]):
        reasons = _pod_blocking_reasons(pod)
        if _pod_is_crashing(reasons):
            return pod.get("metadata", {}).get("name", "?"), reasons
    return None


def wait_for_rollout(namespace: str, timeout: int, *, poll_interval: int = 5) -> None:
    """Wait for every Deployment/StatefulSet in ``namespace`` to roll out its
    current generation, aborting early (with the crash log) if any pod
    CrashLoopBackOffs. Raises ``ClickException`` on crash or timeout."""
    import time

    deadline = time.time() + timeout
    while time.time() < deadline:
        crashing = _find_crashing_pod(namespace)
        if crashing:
            name, reasons = crashing
            click.secho(f"\n  pod {name} is failing: {'; '.join(reasons)}", fg="red")
            _dump_crash_log(namespace, name)
            raise click.ClickException(
                f"deploy aborted: {name} entered {'; '.join(reasons)} (crash log above). "
                f"Not waiting out the {timeout}s timeout."
            )
        workloads = _kubectl_json(["get", "deploy,statefulset", "-n", namespace])
        if workloads and all(_rollout_complete(w) for w in workloads):
            return
        time.sleep(poll_interval)
    dump_pod_diagnostics(namespace)
    raise click.ClickException(
        f"deploy did not roll out within {timeout}s (no pod crashed; see diagnostics above)."
    )
