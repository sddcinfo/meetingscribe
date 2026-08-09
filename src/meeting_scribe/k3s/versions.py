"""Detect + remediate the appliance's minimum-version / readiness posture.

This logic lives in meetingscribe because it owns the stack, the models, the
preflight checks, and reads autosre's chart. ``sddc gb10 versions`` /
``sddc gb10 remediate`` and the :4443 dashboard are thin shells over the two
entry points here (``collect`` and ``remediate``), so there is one source of
truth and one remediation mapping.

Every component is checked against its AUTHORITATIVE runtime source, never a
mirrored copy: driver/cuda/disk/ram/python/k3s/helm against ``minimum_versions``,
the vLLM image against autosre's ``values.yaml`` on disk, and the required model
set against the recipe closure scoped to the box's target diarization state.
Component keys are slash-free stable slugs so they round-trip through a REST path
or a job argument cleanly.
"""

from __future__ import annotations

import platform
import subprocess

import yaml

from meeting_scribe import minimum_versions as mv
from meeting_scribe import paths
from meeting_scribe.infra.containers import verify_offline_resolves
from meeting_scribe.k3s import _core, _predeploy
from meeting_scribe.k3s._checks import (
    _check_cuda,
    _check_disk_space,
    _check_nvidia_driver,
    _check_ram,
)
from meeting_scribe.recipes import RECIPES_DIR, required_model_ids
from meeting_scribe.runtime.diarization_target import target_diarization_enabled

# recipe model_key -> stable component slug
_MODEL_SLUGS = {
    "translation": "model_coder",
    "asr-vllm": "model_asr",
    "tts": "model_tts",
    "diarization": "model_diarization",
}


def _component(label, required, actual, ok, *, remediable=False, remediation=None):
    return {
        "label": label,
        "required": required,
        "actual": actual,
        "ok": ok,
        "remediable": remediable,
        "remediation": remediation,
    }


def _run(argv: list[str], timeout: int = 15) -> tuple[int, str]:
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)  # noqa: S603
        return r.returncode, (r.stdout or r.stderr).strip()
    except Exception as exc:
        return 1, f"{type(exc).__name__}: {exc}"


# --------------------------------------------------------------------------
# per-component probes
# --------------------------------------------------------------------------


def _probe_driver() -> dict:
    ok, detail = _check_nvidia_driver()
    return _component(
        "NVIDIA driver",
        f">= {mv.NVIDIA_DRIVER_MAJOR_MIN}",
        detail,
        ok,
        remediable=True,
        remediation="driver",
    )


def _probe_cuda() -> dict:
    ok, detail = _check_cuda()
    return _component(
        "CUDA toolkit",
        f">= {mv.CUDA_MAJOR_MIN}.0",
        detail,
        ok,
        remediable=True,
        remediation="driver",
    )


def _probe_gpu_runtime() -> dict:
    """The nvidia-container-runtime must be in legacy mode, or GPU pods StartError
    on the unresolvable management.nvidia.com/gpu=all CDI device."""
    mode = _predeploy.nvidia_runtime_mode()
    if mode is None:
        return _component(
            "GPU runtime mode",
            "legacy",
            "nvidia runtime config not found",
            False,
            remediable=True,
            remediation="gpu_runtime",
        )
    ok = mode == "legacy"
    return _component(
        "GPU runtime mode",
        "legacy",
        mode if ok else f"{mode} (auto/cdi -> StartError on management.nvidia.com/gpu=all)",
        ok,
        remediable=True,
        remediation="gpu_runtime",
    )


def _probe_disk() -> dict:
    ok, detail = _check_disk_space()
    return _component("Disk (/data)", f">= {mv.DISK_MIN_GB} GB free", detail, ok)


def _probe_ram() -> dict:
    ok, detail = _check_ram()
    return _component("RAM", f">= {mv.RAM_MIN_GB} GB available", detail, ok)


def _probe_python() -> dict:
    actual = platform.python_version()
    ok = tuple(int(x) for x in actual.split(".")[:2]) >= tuple(
        int(x) for x in mv.PYTHON_MIN.split(".")[:2]
    )
    return _component("Python", f">= {mv.PYTHON_MIN}", actual, ok)


def _probe_tool(label: str, argv: list[str], required: str) -> dict:
    """A version-reporting tool (k3s/helm). Present-and-reporting is OK; the pinned
    version is shown as 'required' for reference, drift is informational not fatal."""
    rc, out = _run(argv)
    if rc != 0 or not out:
        return _component(label, required, "not installed", False)
    return _component(label, required, out.splitlines()[0].strip(), True)


def _probe_vllm_image() -> dict:
    """The pinned vLLM image (from autosre's values.yaml, the deploy's own source)
    must be present in containerd before deploy."""
    values = _core._autosre_helm_chart_path() / "values.yaml"
    try:
        doc = yaml.safe_load(values.read_text()) or {}
        img = (doc.get("images") or {}).get("vllm") or {}
        repo = img.get("repository", "")
        digest = img.get("digest")
        tag = img.get("tag")
    except OSError, ValueError:
        return _component("vLLM image", "autosre values.yaml", "unreadable chart", False)
    ref = f"{repo}@{digest}" if digest else f"{repo}:{tag}"
    present = _core._crictl_image_exists(ref) or (
        bool(tag) and _core._crictl_image_exists(f"{repo}:{tag}")
    )
    return _component(
        "vLLM image",
        ref,
        "present" if present else "absent from containerd",
        present,
        remediable=True,
        remediation="vllm_image",
    )


def _model_components(hub_dir: str, diarization: bool) -> dict:
    """One component per required model family, scoped to the target config.

    The diarization family requires its gated dependency too; all of a family's
    ids must resolve offline for the component to be OK."""
    required = set(required_model_ids(include_shared=True, diarization_enabled=diarization))
    comps: dict = {}
    for recipe_path in sorted(RECIPES_DIR.glob("*.yaml")):
        try:
            r = yaml.safe_load(recipe_path.read_text()) or {}
        except OSError, ValueError:
            continue
        key, mid = r.get("model_key"), r.get("model_id")
        if not key or not mid:
            continue
        ids = [mid]
        if r.get("gated") and diarization:
            ids += list(r.get("gated_dependencies") or [])
        ids = [m for m in ids if m in required]
        if not ids:
            continue  # not part of this box's target set
        results = [(m, *verify_offline_resolves(m, hub_dir)) for m in ids]
        ok = all(o for _, o, _ in results)
        slug = _MODEL_SLUGS.get(key, "model_" + key.replace("-", "_"))
        actual = "cached" if ok else "; ".join(f"{m}: {d}" for m, o, d in results if not o)
        comps[slug] = _component(
            f"{key} model", ", ".join(ids), actual, ok, remediable=True, remediation=slug
        )
    return comps


def _probe_stack() -> dict:
    """Both namespaces' workloads must have rolled out their current generation."""
    namespaces = [_core.K3S_NAMESPACE, "autosre"]
    unrolled: list[str] = []
    any_workloads = False
    for ns in namespaces:
        workloads = _predeploy._kubectl_json(["get", "deploy,statefulset", "-n", ns])
        any_workloads = any_workloads or bool(workloads)
        for w in workloads:
            if not _predeploy._rollout_complete(w):
                unrolled.append(f"{ns}/{w.get('metadata', {}).get('name', '?')}")
    if not any_workloads:
        return _component(
            "Stack rollout",
            "deployed + ready",
            "no workloads (not deployed)",
            False,
            remediable=True,
            remediation="stack",
        )
    ok = not unrolled
    return _component(
        "Stack rollout",
        "deployed + ready",
        "all rolled out" if ok else "not ready: " + ", ".join(unrolled),
        ok,
        remediable=True,
        remediation="stack",
    )


def collect() -> dict:
    """Build the full required-vs-actual report keyed by stable slug."""
    diar = target_diarization_enabled()
    hub = str(paths.hf_hub_cache_dir())
    comps: dict = {
        "driver": _probe_driver(),
        "cuda": _probe_cuda(),
        "gpu_runtime": _probe_gpu_runtime(),
        "k3s": _probe_tool("k3s", ["k3s", "--version"], mv.K3S_VERSION),
        "helm": _probe_tool("helm", ["helm", "version", "--short"], mv.HELM_VERSION),
        "python": _probe_python(),
        "disk": _probe_disk(),
        "ram": _probe_ram(),
        "vllm_image": _probe_vllm_image(),
    }
    comps.update(_model_components(hub, diar))
    comps["stack"] = _probe_stack()

    failing = [s for s, c in comps.items() if not c["ok"]]
    state = "ok" if not failing else "error"
    summary = (
        "all requirements met" if not failing else f"{len(failing)} not met: {', '.join(failing)}"
    )
    return {"state": state, "summary": summary, "by_component": comps}


# --------------------------------------------------------------------------
# remediation: one codified, idempotent dispatcher shared by the CLI + dashboard
# --------------------------------------------------------------------------

# Ordered for --all: dependencies first; a driver fix may require a reboot, which
# STOPS the pipeline (a deploy on the old driver would just fail the gate again).
_REMEDIATE_ORDER = [
    "driver",
    "gpu_runtime",
    "vllm_image",
    "model_coder",
    "model_asr",
    "model_tts",
    "model_diarization",
    "stack",
]


def _read_gpu_profile() -> str | None:
    try:
        r = subprocess.run(  # noqa: S603
            _core._sudo_if_needed(
                [
                    "kubectl",
                    "get",
                    "configmap",
                    "meeting-scribe-gpu-profile",
                    "-n",
                    "kube-system",
                    "-o",
                    "jsonpath={.data.profile}",
                ]
            ),
            capture_output=True,
            text=True,
            timeout=15,
            env=_core._env_for_kubeconfig(),
            check=False,
        )
        out = r.stdout.strip()
        return out or None
    except Exception:
        return None


def _stack_redeploy_argv(diarization: bool) -> list[str]:
    """State-preserving redeploy: keep the current GPU profile and the target
    diarization choice rather than flipping the box with a blanket --stack all."""
    profile = _read_gpu_profile() or "shared"
    if profile == "dedicated":
        return ["meeting-scribe", "k3s", "deploy", "--stack", "autosre", "--profile", "dedicated"]
    diar_flag = "--enable-diarization" if diarization else "--no-enable-diarization"
    return ["meeting-scribe", "k3s", "deploy", "--stack", "all", diar_flag]


def _remediation_argv(component: str, *, diarization: bool) -> tuple[list[str] | None, str]:
    """Map a component slug to its idempotent fix argv + the terminal status its
    success implies ('ok' or 'reboot_required')."""
    from meeting_scribe.server_support.cli_tools import resolve_sddc

    if component in ("driver", "cuda"):
        return [resolve_sddc(), "gb10", "firmware", "apply"], "reboot_required"
    if component == "apt_baseline":
        return [resolve_sddc(), "gb10", "apt", "ensure", "--apply"], "ok"
    if component == "gpu_runtime":
        return [
            "sudo",
            "nvidia-ctk",
            "config",
            "--in-place",
            "--set",
            "nvidia-container-runtime.mode=legacy",
        ], "ok"
    if component.startswith("model_"):
        argv = ["meeting-scribe", "gb10", "pull-models", "--include-shared"]
        if not diarization:
            argv.append("--no-include-diarization")
        return argv, "ok"
    if component == "vllm_image":
        return ["meeting-scribe", "k3s", "images-load", "--stack", "autosre"], "ok"
    if component == "stack":
        return _stack_redeploy_argv(diarization), "ok"
    return None, "ok"


def remediate(component: str, *, dry_run: bool = False) -> dict:
    """Run the idempotent fix for one component. Returns a result dict with a
    ``status`` of planned/ok/reboot_required/failed/unsupported."""
    diarization = target_diarization_enabled()
    argv, terminal = _remediation_argv(component, diarization=diarization)
    if argv is None:
        return {"component": component, "status": "unsupported", "detail": "no remediation mapped"}
    if dry_run:
        return {"component": component, "status": "planned", "argv": argv, "terminal": terminal}
    rc, out = _run(argv, timeout=7200)
    if rc != 0:
        return {"component": component, "status": "failed", "argv": argv, "detail": out[-1500:]}
    return {
        "component": component,
        "status": "reboot_required" if terminal == "reboot_required" else "ok",
        "argv": argv,
        "detail": out[-1500:],
    }


def remediate_all(*, dry_run: bool = False) -> dict:
    """Remediate every failing component in dependency order, re-checking between
    phases and STOPPING at a reboot-required result (so a deploy is never attempted
    on the old driver)."""
    results: list[dict] = []
    for component in _REMEDIATE_ORDER:
        comp = collect()["by_component"].get(component)
        if comp is None or comp["ok"]:
            continue  # not applicable or already satisfied
        res = remediate(component, dry_run=dry_run)
        results.append(res)
        if res["status"] == "reboot_required":
            results.append(
                {
                    "status": "stopped",
                    "detail": "reboot required; re-run remediate --all after reboot",
                }
            )
            break
        if res["status"] == "failed":
            break
    final = collect()
    return {"results": results, "final_state": final["state"], "final_summary": final["summary"]}
