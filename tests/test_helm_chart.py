"""Drift contract for the meeting-scribe Helm chart.

Locks in invariants that regressed before (2026-05-28): the chart
appVersion drifting from the project version, `annotations: null`
rendering (toYaml of an undefined value), and GPU deployments missing
`runtimeClassName: nvidia`. Renders the chart with `helm template` and
asserts against the parsed output. Skipped when `helm` is not on PATH;
CI installs helm so the contract is enforced there.
"""

from __future__ import annotations

import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
CHART_DIR = REPO_ROOT / "helm" / "meeting-scribe"

pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="helm not on PATH")


def _render(*set_args: str) -> list[dict]:
    """`helm template` the chart and return the parsed manifests."""
    cmd = ["helm", "template", "ms", str(CHART_DIR)]
    for s in set_args:
        cmd += ["--set", s]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, f"helm template failed:\n{result.stderr}"
    return [d for d in yaml.safe_load_all(result.stdout) if isinstance(d, dict)]


def _deployments(docs: list[dict]) -> list[dict]:
    return [d for d in docs if d.get("kind") == "Deployment"]


def _services(docs: list[dict]) -> list[dict]:
    return [d for d in docs if d.get("kind") == "Service"]


def test_pyannote_service_matches_runtime_url() -> None:
    """The pyannote Service name + port must match ``pyannote_cluster_url()``.

    The runtime dials a hardcoded ``http://{release}-pyannote:8001`` derived in
    deployment.py; pin it against the rendered chart so the constant and the
    Service can't silently drift (e.g. a port bump in values.yaml).
    """
    from meeting_scribe.infra import deployment

    # The render must use the SAME release name the runtime deploys under.
    cmd = [
        "helm",
        "template",
        deployment.K3S_RELEASE,
        str(CHART_DIR),
        "--set",
        "pyannote.enabled=true",
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, f"helm template failed:\n{result.stderr}"
    docs = [d for d in yaml.safe_load_all(result.stdout) if isinstance(d, dict)]
    svc = next(
        (
            s
            for s in _services(docs)
            if s["metadata"]["name"] == f"{deployment.K3S_RELEASE}-pyannote"
        ),
        None,
    )
    assert svc is not None, "no pyannote Service rendered with pyannote.enabled=true"
    port = svc["spec"]["ports"][0]["port"]
    assert deployment.pyannote_cluster_url() == f"http://{deployment.K3S_RELEASE}-pyannote:{port}"


def test_appversion_matches_pyproject() -> None:
    """Chart appVersion tracks the meeting-scribe package version."""
    chart = yaml.safe_load((CHART_DIR / "Chart.yaml").read_text())
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())
    assert chart["appVersion"] == pyproject["project"]["version"], (
        f"Chart.yaml appVersion {chart['appVersion']!r} != pyproject "
        f"version {pyproject['project']['version']!r}"
    )


def test_no_null_pod_annotations() -> None:
    """`annotations:` must never render as a bare null (the toYaml-of-nil bug)."""
    for doc in _deployments(_render("pyannote.enabled=true")):
        meta = doc["spec"]["template"].get("metadata", {})
        assert meta.get("annotations", {}) is not None, (
            f"{doc['metadata']['name']} renders annotations: null - "
            "wrap podAnnotations in {{- with }}"
        )


def test_gpu_deployments_set_runtime_class() -> None:
    """Every Deployment that requests the GPU (NVIDIA_VISIBLE_DEVICES) must
    also set runtimeClassName: nvidia, or the NVIDIA container runtime never
    injects the device."""
    for doc in _deployments(_render("pyannote.enabled=true")):
        pod = doc["spec"]["template"]["spec"]
        env_names = {e.get("name") for c in pod.get("containers", []) for e in (c.get("env") or [])}
        if "NVIDIA_VISIBLE_DEVICES" in env_names:
            assert pod.get("runtimeClassName") == "nvidia", (
                f"{doc['metadata']['name']} sets NVIDIA_VISIBLE_DEVICES but "
                "lacks runtimeClassName: nvidia"
            )


def test_gpu_deployments_have_startup_probe() -> None:
    """Every GPU backend Deployment must template a startupProbe.

    Without it a pod that comes back Unknown/never-ready after a host reboot is
    not restarted on its own (the reboot-zombie). pyannote and vllm-asr probe
    their existing /health (both already gate on model/engine readiness). TTS
    probes the deep /health/startup, because the TTS /health returns 200 while
    the model is still loading and so is not a valid startup gate on its own.
    The TTS probe is values-gated (default-off, see
    test_tts_startup_probe_is_values_gated), so render it with the gate on here.
    The cuBLAS GEMM gate is enforced by the cuda-ready initContainer.
    """
    expected = {
        "ms-pyannote": ("/health", 8001),
        "ms-tts": ("/health/startup", 8002),
        "ms-vllm-asr": ("/health", 8003),
    }
    docs = {
        d["metadata"]["name"]: d
        for d in _deployments(
            _render("pyannote.enabled=true", "tts.replicaCount=1", "tts.startupProbeEnabled=true")
        )
    }
    for name, (path, port) in expected.items():
        assert name in docs, f"Deployment {name} not rendered"
        container = docs[name]["spec"]["template"]["spec"]["containers"][0]
        probe = container.get("startupProbe")
        assert probe is not None, f"{name} is missing a startupProbe"
        http = probe.get("httpGet", {})
        assert http.get("path") == path, f"{name} startupProbe path {http.get('path')!r}"
        assert http.get("port") == port, f"{name} startupProbe port {http.get('port')!r}"
        # Generous failure budget so a cold model load is not killed mid-load.
        assert probe.get("failureThreshold", 0) >= 30, f"{name} startupProbe budget too tight"


def test_cuda_ready_init_gates_on_real_gpu() -> None:
    """The cuda-ready initContainer must fail closed until the GPU is genuinely
    compute-ready: it asserts a device is visible (device_count) and runs a
    modest 1024x1024 cuBLAS GEMM. A 128x128 matmul was too small to reliably
    trip the post-reboot CUBLAS_STATUS_INTERNAL_ERROR. Bigger than 1024 would
    add GPU memory pressure when all three pods init at once.
    """
    docs = {
        d["metadata"]["name"]: d
        for d in _deployments(_render("pyannote.enabled=true", "tts.replicaCount=1"))
    }
    for name in ("ms-pyannote", "ms-tts", "ms-vllm-asr"):
        assert name in docs, f"Deployment {name} not rendered"
        inits = docs[name]["spec"]["template"]["spec"].get("initContainers", [])
        cuda = next((c for c in inits if c.get("name") == "cuda-ready"), None)
        assert cuda is not None, f"{name} missing cuda-ready initContainer"
        script = "".join(cuda.get("args", []))
        assert "device_count" in script, f"{name} cuda-ready does not assert device_count"
        assert "1024" in script, f"{name} cuda-ready does not use a 1024 matmul"


def test_pyannote_liveness_failure_threshold() -> None:
    """pyannote cold model load is 4-6 min; a tight liveness budget loops the
    pod mid-load. Liveness failureThreshold must be 12 (~2 min past the
    initialDelay), not the old 3 (~30s)."""
    docs = {d["metadata"]["name"]: d for d in _deployments(_render("pyannote.enabled=true"))}
    assert "ms-pyannote" in docs, "ms-pyannote not rendered"
    container = docs["ms-pyannote"]["spec"]["template"]["spec"]["containers"][0]
    assert container["livenessProbe"]["failureThreshold"] == 12


def test_tts_startup_probe_is_values_gated() -> None:
    """The TTS startupProbe (deep /health/startup cuBLAS GEMM gate) is on by
    default now that the shipping 2.0.x image serves /health/startup (verified
    live). When it is on, the readiness/liveness initialDelaySeconds drops to 0
    (the startupProbe gates warmup, so the pod is Ready as soon as the GEMM
    passes); when it is off, the conservative 180s delay stays as the fallback."""

    def _tts(*sets: str) -> dict:
        docs = {d["metadata"]["name"]: d for d in _deployments(_render(*sets))}
        assert "ms-tts" in docs, "ms-tts not rendered"
        return docs["ms-tts"]["spec"]["template"]["spec"]["containers"][0]

    on = _tts("tts.replicaCount=1", "tts.startupProbeEnabled=true")
    assert on.get("startupProbe", {}).get("httpGet", {}).get("path") == "/health/startup"
    assert on["readinessProbe"]["initialDelaySeconds"] == 0
    assert on["livenessProbe"]["initialDelaySeconds"] == 0

    off = _tts("tts.replicaCount=1", "tts.startupProbeEnabled=false")
    assert off.get("startupProbe") is None, "TTS startupProbe must be absent when disabled"
    assert off["readinessProbe"]["initialDelaySeconds"] == 180
    assert off["livenessProbe"]["initialDelaySeconds"] == 180


def test_values_default_tts_startup_probe_true() -> None:
    """values.yaml defaults tts.startupProbeEnabled to true: the shipping 2.0.x
    tts image serves /health/startup, so the deep readiness gate (Ready in ~30s,
    not 180s) is the default. Flip to false only for an image that lacks it."""
    values = yaml.safe_load((CHART_DIR / "values.yaml").read_text())
    assert values["tts"]["startupProbeEnabled"] is True


def test_service_clusterips_match_pinned_constants() -> None:
    """The chart's static ClusterIP pins must equal the cluster_ips constants.

    The host app dials the constants; the chart is the deployed truth. This is
    the per-repo half of the appliance registry contract (sddc k3s validate
    enforces the live cluster against the same table).
    """
    from urllib.parse import urlsplit

    from meeting_scribe import cluster_ips

    expected = {
        "ms-pyannote": cluster_ips.K3S_DIARIZE_URL,
        "ms-tts": cluster_ips.K3S_TTS_URL,
        "ms-vllm-asr": cluster_ips.K3S_ASR_URL,
        "ms-tts-trial": cluster_ips.K3S_TTS_TRIAL_URL,
    }
    rendered = {
        s["metadata"]["name"]: s["spec"]
        for s in _services(
            _render("pyannote.enabled=true", "ttsTrial.enabled=true", "huggingface.token=x")
        )
    }
    for name, url in expected.items():
        parts = urlsplit(url)
        assert name in rendered, f"Service {name} not rendered"
        assert rendered[name].get("clusterIP") == parts.hostname, name
        ports = {p["port"] for p in rendered[name]["ports"]}
        assert parts.port in ports, f"{name}: port {parts.port} not exposed"


def test_pinned_clusterips_in_lower_band() -> None:
    """Pins must stay in the allocator's lower band (10.96.0.0/24) and off the
    reserved kubernetes (.1) / kube-dns (.10) addresses."""
    from urllib.parse import urlsplit

    from meeting_scribe import cluster_ips

    seen = set()
    for name in (
        "K3S_DIARIZE_URL",
        "K3S_TTS_URL",
        "K3S_ASR_URL",
        "K3S_TTS_TRIAL_URL",
        "K3S_TRANSLATE_URL",
    ):
        host = urlsplit(getattr(cluster_ips, name)).hostname
        assert host is not None and host.startswith("10.96.0."), name
        last = int(host.rsplit(".", 1)[1])
        assert last not in (1, 10), f"{name} squats a reserved address"
        assert host not in seen, f"{name} duplicates {host}"
        seen.add(host)
