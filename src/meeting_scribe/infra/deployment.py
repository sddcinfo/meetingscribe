"""Deployment-mode detection + host control-plane writers.

meeting-scribe runs in one of two modes on the GB10:

  * **compose** - the inference backends are local Docker containers; the host
    service reads ``SCRIBE_DIARIZE`` / ``HF_TOKEN`` from the repo ``.env``.
  * **k3s** - the backends run as k3s pods managed by the Helm chart under
    ``helm/meeting-scribe``; mutable chart values (``huggingface.token``,
    ``pyannote.enabled``) live in a persistent 0600 values overlay that is the
    single source of truth for ``helm upgrade``.

Mode is k3s, always (Docker was eradicated); backend endpoints are the
chart-pinned ClusterIP constants in ``cluster_ips.py``.

Two host-side writers live here:

  * :func:`set_env_var` - atomic replace-or-insert of a single ``KEY=value``
    line in the repo ``.env`` (mode 0600). The naive append used elsewhere is
    wrong because ``cli/lifecycle`` loads ``.env`` with ``env.setdefault`` -
    the FIRST matching line wins, so an appended ``SCRIBE_DIARIZE=true`` after
    a shipped ``SCRIBE_DIARIZE=false`` would be silently ignored.
  * :func:`write_k3s_overlay` - merge keys into the persistent Helm values
    overlay (mode 0600). The HF token is never placed on a command line.
"""

from __future__ import annotations

import contextlib
import fcntl
import logging
import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path

import yaml  # type: ignore[import-untyped]

logger = logging.getLogger(__name__)


class HelmError(RuntimeError):
    """``helm upgrade`` returned a non-zero exit code."""


# Repo root (where ``.env`` + ``helm/`` live). Overridable for tests.
REPO_ROOT: Path | None = None

# k3s Helm release coordinates - must match ``sddc k3s deploy`` (which uses
# release/namespace ``meeting-scribe``) so both writers target one release.
K3S_RELEASE = "meeting-scribe"
K3S_NAMESPACE = "meeting-scribe"
HELM_BIN = "helm"  # overridable for tests
K3S_KUBECONFIG = "/etc/rancher/k3s/k3s.yaml"


def _helm_env() -> dict[str, str]:
    """Env for helm/kubectl: point KUBECONFIG at the k3s admin config.

    The host meeting-scribe service runs as a non-root user; without this the
    helm client falls back to ``localhost:8080`` (the legacy in-cluster API
    default) and reports "cluster unreachable", which is exactly why the
    diarization deploy-on-toggle silently failed. Mirrors the working pattern
    in ``sddc`` (``k3s/_core._env_for_kubeconfig``).
    """
    return {**os.environ, "KUBECONFIG": K3S_KUBECONFIG}


def _helm_cmd(args: list[str]) -> list[str]:
    """Prepend ``sudo -n -E`` when the k3s kubeconfig is not user-readable.

    ``/etc/rancher/k3s/k3s.yaml`` is root:0600, so the service user must elevate
    to read it (the operator account has NOPASSWD sudo). ``-n`` makes sudo fail
    fast instead of hanging on a password prompt in this TTY-less subprocess;
    ``-E`` preserves ``KUBECONFIG`` from :func:`_helm_env`.
    """
    if os.path.exists(K3S_KUBECONFIG) and not os.access(K3S_KUBECONFIG, os.R_OK):
        return ["sudo", "-n", "-E", *args]
    return args


def repo_root() -> Path:
    if REPO_ROOT is not None:
        return REPO_ROOT
    return Path(__file__).resolve().parents[3]


def env_file() -> Path:
    return repo_root() / ".env"


def _xdg_config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "meeting-scribe"


def k3s_overlay_file() -> Path:
    """Persistent 0600 Helm values overlay - the k3s source of truth."""
    return _xdg_config_dir() / "k3s-values.yaml"


# ── deployment-mode detection ────────────────────────────────────


def is_k3s_mode() -> bool:
    """Always True - k3s is the only backend runtime (Docker was eradicated)."""
    return True


def deployment_mode() -> str:
    return "k3s"


# ── .env read / atomic single-line write ─────────────────────────


def read_env() -> dict[str, str]:
    """Parse ``KEY=value`` pairs from the repo ``.env`` (first occurrence wins)."""
    path = env_file()
    if not path.exists():
        return {}
    out: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        if key and key not in out:
            out[key] = val.strip().strip("'\"")
    return out


def set_env_var(key: str, value: str) -> None:
    """Replace the first uncommented ``key=`` line in ``.env`` or append it.

    Atomic (``mkstemp`` → ``os.replace``) and mode 0600. Creating the file if
    absent. Existing comments / ordering are preserved; only the target line is
    rewritten in place (so ``env.setdefault`` loaders see the new value).
    """
    if not key or "=" in key or "\n" in key:
        raise ValueError(f"invalid env key: {key!r}")
    path = env_file()
    new_line = f"{key}={value}"
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    replaced = False
    for i, raw in enumerate(lines):
        stripped = raw.strip()
        if stripped.startswith("#") or "=" not in stripped:
            continue
        existing_key = stripped.partition("=")[0].strip()
        if existing_key == key:
            lines[i] = new_line
            replaced = True
            break
    if not replaced:
        lines.append(new_line)
    payload = "\n".join(lines) + "\n"

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".env-", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        if path.exists():
            shutil.copymode(path, tmp)
        else:
            os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def get_hf_token() -> str | None:
    """Resolve the HF token: process env first, then the repo ``.env``."""
    tok = os.environ.get("HF_TOKEN")
    if tok:
        return tok
    return read_env().get("HF_TOKEN") or None


# ── k3s Helm values overlay (persistent, 0600) ───────────────────


def read_k3s_overlay() -> dict:
    """Return the persisted overlay dict (``{}`` when absent/unreadable)."""
    path = k3s_overlay_file()
    if not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError:
        return {}
    return data if isinstance(data, dict) else {}


def _deep_merge(base: dict, updates: dict) -> dict:
    out = dict(base)
    for k, v in updates.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def helm_chart_dir() -> Path:
    return repo_root() / "helm" / "meeting-scribe"


def helm_upgrade(*, timeout: int = 600) -> tuple[int, str]:
    """``helm upgrade --install`` the chart with the persistent 0600 overlay.

    The overlay (``k3s-values.yaml``) is the sole source of truth for the
    mutable ``huggingface.token`` + ``pyannote.enabled`` values; Helm renders
    the ``-hf-token`` Secret from it. The token only ever appears INSIDE that
    0600 file, passed by path via ``-f`` - never on argv (no ``--set token``,
    no ``kubectl create secret``). Returns ``(returncode, combined_output)``.
    """
    chart = helm_chart_dir()
    overlay = k3s_overlay_file()
    argv = _helm_cmd(
        [
            HELM_BIN,
            "upgrade",
            "--install",
            K3S_RELEASE,
            str(chart),
            "--namespace",
            K3S_NAMESPACE,
            "--create-namespace",
            "--values",
            str(chart / "values.yaml"),
            "--values",
            str(overlay),
            "--wait",
            "--timeout",
            f"{timeout}s",
        ]
    )
    proc = subprocess.run(  # noqa: S603
        argv, capture_output=True, text=True, timeout=timeout + 60, check=False, env=_helm_env()
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def _atomic_write_overlay(data: dict) -> Path:
    """Atomically replace the overlay file with *data* (mode 0600)."""
    payload = yaml.safe_dump(data, default_flow_style=False, sort_keys=True)
    path = k3s_overlay_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".k3s-values-", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return path


def write_k3s_overlay(updates: dict) -> Path:
    """Deep-merge ``updates`` into the persistent overlay (mode 0600).

    The overlay is the only k3s source of truth for mutable chart values; the
    HF token lives here (never on a ``helm --set`` / ``kubectl`` argv). Returns
    the overlay path so callers can hand it to ``helm upgrade -f``.

    Cross-process safety: every mutation + the ``helm upgrade`` that consumes it
    must run under :func:`overlay_helm_lock` so concurrent writers (CLI, web
    routes, add-models) can't lose each other's keys (read-merge-write race) or
    issue concurrent ``helm`` ops on one release. This function does NOT take the
    lock itself - callers hold it across the whole write→helm transaction.
    """
    merged = _deep_merge(read_k3s_overlay(), updates)
    return _atomic_write_overlay(merged)


# ── cross-process serialization + diarization deploy helpers ──────


def _overlay_lock_file() -> Path:
    p = k3s_overlay_file()
    return p.with_name(p.name + ".lock")


@contextlib.contextmanager
def overlay_helm_lock() -> Iterator[None]:
    """Serialize every overlay mutation + ``helm upgrade`` across processes.

    A blocking ``fcntl.flock(LOCK_EX)`` on a sibling ``.lock`` beside the
    overlay file (same pattern as ``server_support/secret_store``). Without it,
    the CLI, the web enable route, the token-save path and add-models can race
    on the read-merge-write overlay (lost-update) and, worse, fire concurrent
    ``helm upgrade`` ops on one release (which Helm rejects).
    """
    path = _overlay_lock_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


PYANNOTE_PORT = 8001


def pyannote_cluster_url() -> str:
    """In-cluster DNS URL for the pyannote Service.

    Derived from the Helm release name so it can't drift from the rendered
    Service (``{release}-pyannote`` on the chart's ``service.pyannote.port``).
    NOTE: this is only resolvable *inside* the cluster. The host meeting-scribe
    service must dial the ClusterIP (:func:`resolve_pyannote_url`) - cluster DNS
    names don't resolve from the host's resolver.
    """
    return f"http://{K3S_RELEASE}-pyannote:{PYANNOTE_PORT}"


def resolve_pyannote_url() -> str:
    """Host-reachable diarization URL: the chart-pinned pyannote ClusterIP.

    The host service runs outside the cluster, so it dials the ClusterIP
    (host-routable via kube-proxy), NOT the cluster DNS name, which the host
    can't resolve. The chart pins the Service IP statically, so this is a
    constant: no kubectl lookup, valid even before the pod is deployed (the
    caller health-gates separately).
    """
    from meeting_scribe import cluster_ips

    return cluster_ips.K3S_DIARIZE_URL


def diarization_models_present() -> tuple[bool, list[str]]:
    """Are the gated pyannote models cached locally? Returns (ok, missing_ids).

    The single gate for enabling diarization on an offline-first appliance: the
    pyannote pod loads its weights from the host HF cache (mounted into the pod),
    so enabling without the models staged only yields a CrashLoop. Checking here
    - the deploy chokepoint shared by the web toggle and the CLI - fails fast
    with a clear message instead. Mirrors ``routes/admin_models._model_cached``.

    Gates on the offline-runtime set (``include_gated_dependencies=False``): the
    gated recipe's own ``model_id`` (community-1), NOT its ``gated_dependencies``
    (``segmentation-3.0``). The dependency is a one-time download-EULA concern
    that provision never stages (``required_model_ids`` excludes it) and that the
    self-contained community-1 pipeline never loads at runtime, so requiring it
    cached would block enable on every box even though diarization works offline.
    See ``recipes.all_model_ids``.
    """
    from meeting_scribe import paths
    from meeting_scribe.recipes import all_model_ids

    root = paths.hf_hub_cache_dir()
    gated = all_model_ids(include_shared=True, gated_only=True, include_gated_dependencies=False)
    missing = [m for m in gated if not (root / ("models--" + m.replace("/", "--"))).is_dir()]
    return (not missing, missing)


def _set_pyannote_enabled_with_helm(enabled: bool, *, timeout: int = 600) -> None:
    """Snapshot → write ``pyannote.enabled`` → ``helm upgrade`` (transactional).

    On helm failure the overlay is rolled back to the pre-write snapshot and a
    :class:`HelmError` is raised, so the persisted overlay never drifts from the
    real cluster state. Caller MUST hold :func:`overlay_helm_lock`.
    """
    snapshot = read_k3s_overlay()
    write_k3s_overlay({"pyannote": {"enabled": enabled}})
    rc, output = helm_upgrade(timeout=timeout)
    if rc != 0:
        _atomic_write_overlay(snapshot)  # roll back - full replace, not merge
        raise HelmError(f"helm upgrade failed (rc={rc}):\n{output[-2000:]}")


def ensure_overlay_token() -> bool:
    """Populate the overlay's ``huggingface.token`` from the canonical source.

    The overlay (``k3s-values.yaml``) is helm's sole source of truth for the
    token, but the token is FIRST known to the box as the ``HF_TOKEN`` env / repo
    ``.env`` (what provision validates and ``setup`` writes). If the overlay
    lacks a token while one is canonically available, a helm render would emit an
    empty ``-hf-token`` Secret and drop it from the release. Backfill it here so
    every helm op carries the token we actually have (also self-heals a box whose
    overlay was wiped, e.g. by a reseed, while ``.env`` kept the token).

    Idempotent: no-op when the overlay already has a token, or none is available.
    Returns True iff it wrote one. Call under ``overlay_helm_lock``.
    """
    if (read_k3s_overlay().get("huggingface") or {}).get("token"):
        return False
    tok = get_hf_token()
    if not tok:
        return False
    write_k3s_overlay({"huggingface": {"token": tok}})
    return True


def apply_diarization_enable(*, timeout: int = 600) -> None:
    """Deploy the pyannote pod and mark diarization enabled (authoritative).

    Announce-after-deploy: the runtime-config knob is committed only after a
    confirmed-Ready ``helm upgrade``, so the SIGHUP reconciler that follows
    connects to a pod that already exists.

    Gated on local model presence: refuses (``HelmError``, no helm op) when the
    pyannote weights aren't staged in the host HF cache, since the pod would
    only CrashLoop. Only ``diarize_enabled`` is persisted: the endpoint is the
    chart-pinned ClusterIP constant, and the ``diarize_url`` runtime-config
    knob stays a never-auto-written manual override.
    """
    from meeting_scribe import runtime_config

    ok, missing = diarization_models_present()
    if not ok:
        raise HelmError(
            "diarization models are not staged locally: "
            + ", ".join(missing)
            + " - stage them (HF cache) before enabling diarization"
        )

    with overlay_helm_lock():
        # Backfill the token into the overlay BEFORE the helm render so enabling
        # never drops a token the box already has (the toggle path renders the
        # token from the overlay only; provision wrote it to .env).
        ensure_overlay_token()
        _set_pyannote_enabled_with_helm(True, timeout=timeout)
        runtime_config.instance().set("diarize_enabled", True)
        # Keep the durable deploy INTENT in sync with the toggle, so a later
        # provision/re-deploy (which resolves diarization from the intent file)
        # does not silently disable a diarization the operator turned on here.
        from meeting_scribe.runtime.diarization_target import persist_intent

        persist_intent(True)


def apply_diarization_disable_teardown(*, timeout: int = 600) -> bool:
    """Tear down the pyannote pod to free GPU VRAM. Caller has already flipped
    ``diarize_enabled`` false + stopped the in-process backend (reconcile).

    Gated by the cross-process in-use lease so an out-of-process reprocess (or
    in-process finalize) full-audio diarization job is never cut off mid-run.

    Returns ``True`` if the pod was torn down, ``False`` if teardown was
    **deferred** because a full-audio job holds the lease (the recovery loop
    retries later). On helm failure the overlay is rolled back AND
    ``diarize_enabled`` is restored to True so the caller can re-init the
    backend, then :class:`HelmError` propagates.
    """
    from meeting_scribe import runtime_config
    from meeting_scribe.runtime.diarization_target import persist_intent

    with overlay_helm_lock():
        # Operator chose off: record the intent immediately (even if the pod
        # teardown below is lease-deferred) so a re-deploy doesn't re-enable it.
        persist_intent(False)
        gate_fd = _try_acquire_teardown_gate()
        if gate_fd is None:
            logger.info("diarization teardown deferred: full-audio job in progress")
            return False
        try:
            try:
                _set_pyannote_enabled_with_helm(False, timeout=timeout)
            except Exception:
                # Overlay already rolled back to enabled=True; restore the
                # desired-on truth so the caller's re-reconcile re-inits.
                # (The endpoint is the pinned constant; nothing else to restore.)
                runtime_config.instance().set("diarize_enabled", True)
                raise
        finally:
            _release_teardown_gate(gate_fd)
        return True


def pyannote_overlay_enabled() -> bool:
    """True when the persisted overlay has ``pyannote.enabled`` truthy."""
    return bool(read_k3s_overlay().get("pyannote", {}).get("enabled"))


# ── full-audio diarization in-use lease (cross-process) ───────────


def diarize_inuse_lock_file() -> Path:
    return _xdg_config_dir() / "diarize-inuse.lock"


@contextlib.contextmanager
def diarize_inuse_lease() -> Iterator[None]:
    """Shared lease held for the duration of a full-audio diarization job.

    Every ``_diarize_full_audio`` caller - in-process finalize AND the
    out-of-process ``meeting-scribe reprocess`` - wraps the job in this lease
    (``flock(LOCK_SH)``). :func:`apply_diarization_disable_teardown` takes the
    matching exclusive lock non-blocking, so teardown defers while any job is in
    flight, regardless of which process started it.
    """
    path = diarize_inuse_lock_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _try_acquire_teardown_gate() -> int | None:
    """Non-blocking exclusive lock on the in-use lease.

    Returns the held fd when no full-audio job is active (teardown may proceed),
    or ``None`` when a shared holder exists (defer teardown). The fd is held by
    the caller across the helm teardown and released via
    :func:`_release_teardown_gate`.
    """
    path = diarize_inuse_lock_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def _release_teardown_gate(fd: int) -> None:
    fcntl.flock(fd, fcntl.LOCK_UN)
    os.close(fd)
