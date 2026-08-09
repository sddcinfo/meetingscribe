"""meeting-scribe k3s - public cluster lifecycle for the GB10 appliance.

This group owns the k3s lifecycle so a blank or existing GB10 is stood up /
upgraded entirely from the public repos, with no private monorepo dependency:

    meeting-scribe k3s install      - install k3s + NVIDIA toolkit + helm + kubeconfig
    meeting-scribe k3s images-load  - import locally-built images into containerd (offline)
    meeting-scribe k3s images-pull  - pull chart images from the registry (online, pre-deploy)
    meeting-scribe k3s deploy        - helm install/upgrade meeting-scribe and/or autosre
    meeting-scribe k3s enable        - health-gated restart onto the k8s backends
    meeting-scribe k3s status        - cluster health summary

``deploy --stack all`` drives BOTH charts (meeting-scribe backends + the shared
autosre vLLM/proxies). Backend endpoints are chart-pinned ClusterIP constants
(``cluster_ips.py``); ``enable`` verifies them and restarts, nothing is written.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import click

from meeting_scribe import cluster_ips
from meeting_scribe.cli import cli
from meeting_scribe.k3s import _autoswe, _core, _pins, _predeploy
from meeting_scribe.runtime.diarization_target import persist_intent, target_diarization_enabled

# Placeholder substituted for the real HF token during IMAGE DISCOVERY only. The
# meeting-scribe chart renders the token into a Secret, so rendering with the real
# value would leak it into captured `helm template` stdout. The image set does not
# depend on the token value, only on pyannote.enabled, so a redacted token is safe.
_REDACTED_PLACEHOLDER = "REDACTED"  # var name avoids the S105 password heuristic

_AUTOSRE_NS = "autosre"
_AUTOSRE_RELEASE = "autosre"
# Host-side autoswe units that drive GPU/coding load; stopped + disabled (staged
# retirement) so they yield to the k3s orchestrator workload. (The autosre vLLM is
# NOT touched - meeting-scribe needs it for translation.) The k8s namespace + profile
# ConfigMap constants now live in k3s/_autoswe.py with the reconcile/CAS logic.
_AUTOSWE_UNITS = ("autoswe-monitor.service", "autoswe.service")


def _stop_autoswe() -> None:
    """Yield the GPU to meeting-scribe by scaling the autoswe orchestrator to 0.

    meeting-scribe is the priority customer product. autoswe (the autonomous SWE
    loop) is expendable and competes for the shared GPU, so when meeting-scribe comes
    up we reconcile the orchestrator StatefulSet to 0 replicas (ONLY the orchestrator,
    by component label - never journey-server, a separate Deployment that must stay
    up) and retire the legacy host units. Best effort + idempotent - never fails the
    deploy. The shared autosre vLLM is left running (translation depends on it).
    """
    click.secho("\n=== Pausing autoswe (meeting-scribe takes GPU priority) ===", bold=True)
    path, ok = _autoswe.reconcile_autoswe(0)
    click.echo(
        f"  autoswe orchestrator -> 0 via {path}: {'ok' if ok else 'noop/failed (best effort)'}"
    )
    # Staged host-unit retirement: stop + disable the legacy units (disabled+inactive).
    _autoswe.disable_autoswe_host_units(_AUTOSWE_UNITS)


def _start_autoswe() -> None:
    """Hand the GPU to autoswe (DEDICATED mode): scale the orchestrator StatefulSet to 1.

    Symmetric to _stop_autoswe. Reconciles ONLY the orchestrator (by component label)
    to 1 replica via the autoswe chart (helm upgrade --reuse-values, so a later upgrade
    does not revert it), falling back to a label-scoped kubectl scale if the chart is
    not present. The in-pod Lease guarantees a single writer regardless."""
    click.secho("\n=== Starting autoswe orchestrator (dedicated GPU) ===", bold=True)
    path, ok = _autoswe.reconcile_autoswe(1)
    click.echo(
        f"  autoswe orchestrator -> 1 via {path}: {'ok' if ok else 'noop/failed (best effort)'}"
    )


# ---------------------------------------------------------------------------
# GPU profile gate - meeting-scribe (shared) XOR autoswe (dedicated)
# ---------------------------------------------------------------------------
# The single autosre vLLM runs in one of two mutually-exclusive profiles, gated
# here so only ONE of {meeting-scribe, autoswe} owns the GPU at a time:
# * SHARED (meeting-scribe): gpuMemoryUtilization 0.60 - leaves headroom for the
# scribe ASR/TTS/pyannote pods' live GPU allocations (0.70 oversubscribed the
# unified pool under meeting load and starved ASR). The chart default.
# * DEDICATED (autoswe): 0.80 / longer ctx / more seqs (~96 GiB) - max
# coding throughput, no room for scribe.
SHARED_PROFILE = "shared"
DEDICATED_PROFILE = "dedicated"
_SHARED_GPU_UTIL = "0.60"
# helm --set overrides that turn the chart's shared default into the dedicated
# profile. Shared = chart defaults (no overrides).
_DEDICATED_VLLM_OVERRIDES = [
    "--set",
    "vllm.model.gpuMemoryUtilization=0.80",
    "--set",
    "vllm.model.maxModelLen=131072",
    "--set",
    "vllm.model.maxNumSeqs=8",
]


def _record_gpu_profile(profile: str, owner: str) -> None:
    """Record the active GPU profile in the gpu-profile ConfigMap (single source of
    truth) via a resourceVersion compare-and-swap, so a concurrent writer's update
    (meeting-scribe vs autosre) is never lost. Best effort - never fails the deploy."""
    ok = _autoswe.record_gpu_profile_cas(profile, owner)
    click.echo(
        f"  GPU profile marker set: {profile} (owner={owner}){'' if ok else ' [CAS failed, best effort]'}."
    )


def _live_autosre_gpu_util() -> str | None:
    """Return the deployed autosre release's EFFECTIVE vLLM gpuMemoryUtilization.

    None = autosre isn't deployed (no release), the helm read failed, or the value
    could not be determined. Used to decide whether a redeploy is needed to switch
    profiles (avoids reloading the 35B needlessly).

    Reads ``--all`` so a release running on chart defaults still reports its
    effective util. A defaults-only release omits the key from a plain ``helm get
    values``, which previously fell back to ``_SHARED_GPU_UTIL`` and masked a real
    profile mismatch (the redeploy would be skipped and the pod left at the old
    util). A missing key now returns None (force a redeploy) rather than the
    sentinel.
    """
    r = subprocess.run(  # noqa: S603
        _core._sudo_if_needed(
            ["helm", "get", "values", _AUTOSRE_RELEASE, "-n", _AUTOSRE_NS, "--all", "-o", "json"]
        ),
        capture_output=True,
        text=True,
        timeout=15,
        env=_core._env_for_kubeconfig(),
        check=False,
    )
    if r.returncode != 0:
        return None
    try:
        vals = json.loads(r.stdout)
        util = vals.get("vllm", {}).get("model", {}).get("gpuMemoryUtilization")
    except json.JSONDecodeError, AttributeError:
        return None
    return str(util) if util is not None else None


def _scale_scribe_down() -> None:
    """Scale the meeting-scribe backend pods to 0 (yield GPU to autoswe/dedicated)."""
    r = subprocess.run(  # noqa: S603
        _core._sudo_if_needed(
            ["kubectl", "scale", "-n", _core.K3S_NAMESPACE, "deploy", "--all", "--replicas=0"]
        ),
        capture_output=True,
        text=True,
        timeout=60,
        env=_core._env_for_kubeconfig(),
        check=False,
    )
    click.echo(
        f"  meeting-scribe backends scaled to 0: {(r.stdout or r.stderr).strip()[:160] or 'ok'}"
    )


def _activate_shared_mode(wait_timeout: int) -> None:
    """Gate the GPU to SHARED (meeting-scribe) mode: pause autoswe + autosre@0.70.

    Mutually exclusive with dedicated/autoswe mode. Pauses autoswe, then ensures
    the autosre vLLM runs the shared 0.70 profile (redeploying it only if it's
    currently on the dedicated profile - a redeploy reloads the 35B). Records the
    profile marker.
    """
    click.secho("\n=== Gating GPU → SHARED (meeting-scribe) mode ===", bold=True)
    _stop_autoswe()
    util = _live_autosre_gpu_util()
    if util is None:
        click.echo("  autosre not deployed - deploying it at the shared 0.70 profile.")
        _deploy_autosre(wait_timeout, profile=SHARED_PROFILE)
    elif util != _SHARED_GPU_UTIL:
        click.secho(
            f"  autosre vLLM is at {util} (dedicated) - redeploying at shared {_SHARED_GPU_UTIL} "
            "(reloads the 35B, ~min) to free GPU for the scribe pods.",
            fg="yellow",
        )
        _deploy_autosre(wait_timeout, profile=SHARED_PROFILE)
    else:
        click.echo(f"  autosre vLLM already at shared {_SHARED_GPU_UTIL}.")
    _record_gpu_profile(SHARED_PROFILE, "meeting-scribe")


def _activate_dedicated_mode(wait_timeout: int) -> None:
    """Gate the GPU to DEDICATED (autoswe) mode: scribe down + autosre@0.80.

    Mutually exclusive with shared/meeting-scribe mode. Scales the scribe backends
    to 0 (they can't share the GPU with the dedicated vLLM), then deploys autosre
    on the dedicated profile. Records the marker.
    """
    click.secho("\n=== Gating GPU → DEDICATED (autoswe) mode ===", bold=True)
    _scale_scribe_down()
    _deploy_autosre(wait_timeout, profile=DEDICATED_PROFILE)
    _record_gpu_profile(DEDICATED_PROFILE, "autoswe")
    _start_autoswe()  # hand the freed GPU to the orchestrator (scale StatefulSet to 1)


@cli.group()
def k3s() -> None:
    """Manage the single-node k3s cluster (install / deploy / enable / status)."""


# ---------------------------------------------------------------------------
# install
# ---------------------------------------------------------------------------


@k3s.command()
@click.option("--force", is_flag=True, help="Re-install even if already present.")
def install(force: bool) -> None:
    """Install k3s + NVIDIA Container Toolkit + helm + operator kubeconfig.

    \b
    Idempotent. Steps:
      1. Install k3s binary + service (config.yaml CIDRs + disabled addons)
      2. Operator kubeconfig (kubectl/helm without sudo, every context)
      3. NVIDIA Container Toolkit for k3s' embedded containerd
      4. helm v3 (linux-arm64) if missing
      5. Mask standalone docker/containerd (k3s is the only runtime)
    """
    # --- Step 1: k3s ----------------------------------------------------
    if not force and _core._k3s_service_active():
        click.echo("[1/5] k3s service already active - reconciling config ...")
        if _core.reconcile_k3s_config():
            click.echo("  config.yaml changed - k3s restarted (disabled addons removed).")
        else:
            click.echo("  config.yaml already current.")
    else:
        click.echo("[1/5] Installing k3s ...")
        ok, detail = _core._install_k3s()
        if not ok:
            raise click.ClickException(f"k3s install failed: {detail}")
        click.echo(f"  {detail}")

    # --- Step 2: operator kubeconfig (idempotent) -----------------------
    ok, detail = _core._setup_operator_kubeconfig()
    click.echo(f"  {detail}" if ok else f"  WARNING: operator kubeconfig not set up: {detail}")

    # --- Step 3: NVIDIA Container Toolkit -------------------------------
    if not force and shutil.which("nvidia-ctk"):
        # Toolkit present, but STILL ensure the runtime is in legacy mode (the
        # toolkit's default `auto` mode requests an unresolvable CDI device on a
        # fresh box, so GPU pods StartError). This must run on the already-present
        # path too, or a re-run never fixes the mode.
        click.echo("[3/5] NVIDIA Container Toolkit already installed.")
        ok, detail = _core._ensure_nvidia_gpu_runtime()
        click.echo(f"  {detail}")
        if not ok:
            raise click.ClickException(f"NVIDIA GPU runtime setup failed: {detail}")
    else:
        ok, detail = _core._install_nvidia_container_toolkit()
        if not ok:
            raise click.ClickException(f"NVIDIA Container Toolkit install failed: {detail}")
        click.echo(f"[3/5] {detail}")

    # --- Step 4: helm ---------------------------------------------------
    ok, detail = _core._ensure_helm()
    if not ok:
        raise click.ClickException(f"helm install failed: {detail}")
    click.echo(f"[4/5] {detail}")

    # --- Step 5: k3s-only invariant -------------------------------------
    if _core.mask_legacy_container_runtimes():
        click.echo("[5/5] masked standalone docker/containerd (k3s containerd is authoritative).")
    else:
        click.echo("[5/5] no standalone docker/containerd to mask.")

    # --- Verify ---------------------------------------------------------
    click.echo("\nVerifying k3s node status ...")
    result = subprocess.run(  # noqa: S603
        _core._sudo_if_needed(["kubectl", "get", "nodes", "-o", "wide"]),
        capture_output=True,
        text=True,
        timeout=30,
        env=_core._env_for_kubeconfig(),
        check=False,
    )
    if result.returncode == 0:
        click.echo(result.stdout)
    else:
        click.echo(f"  WARNING: kubectl get nodes failed: {result.stderr[:200]}")
        click.echo("  This may be expected if k3s is still booting. Retry in 30s.")

    click.echo("\nk3s install complete.")


# ---------------------------------------------------------------------------
# images-load (offline: import locally-built images into containerd)
# ---------------------------------------------------------------------------


@k3s.command(name="images-load")
@click.option(
    "--stack",
    type=click.Choice(["meeting-scribe", "autosre", "all"], case_sensitive=False),
    default="all",
    show_default=True,
    help="Which stack's images to (re)build + load.",
)
@click.option("--tag", default=None, help="Image tag (default: each repo's package version).")
@click.option(
    "--no-build",
    is_flag=True,
    help="Skip the rebuild; load already-built images only (e.g. staged tarballs).",
)
def images_load(stack: str, tag: str | None, no_build: bool) -> None:
    """Rebuild images from source + load into k3s containerd (offline / local rebuild).

    By default this is a TRUE rebuild: each repo's ``images build`` (rootless
    ``buildah bud`` from its ``containers/``/``docker/`` tree) followed by
    ``images load`` (``buildah push docker-archive | k3s ctr import``, no docker
    daemon). That is the "refresh + rebuild locally"
    path - it never touches ghcr and produces fresh bits, so a from-scratch local
    test exercises the real build, not a cached pull. ``--no-build`` loads
    prebuilt images only. The online path needs none of this (chart
    ``pullPolicy: IfNotPresent`` pulls from ghcr).
    """
    stacks = ["meeting-scribe", "autosre"] if stack == "all" else [stack]
    for s in stacks:
        console_name = "meeting-scribe" if s == "meeting-scribe" else "autosre"
        console = shutil.which(console_name)
        if not console:
            raise click.ClickException(
                f"{console_name} console not found on PATH - is the {s} venv built / on PATH?"
            )
        verbs = ["load"] if no_build else ["build", "load"]
        for verb in verbs:
            argv = [console, "images", verb]
            if tag:
                argv += ["--tag", tag]
            click.secho(f"\n=== {s} images {verb} ===", bold=True)
            r = subprocess.run(argv, check=False)  # noqa: S603
            if r.returncode != 0:
                raise click.ClickException(f"{s} images {verb} failed (exit {r.returncode}).")
    click.secho("images-load complete.", fg="green")


# ---------------------------------------------------------------------------
# images-pull (online: pull chart images into containerd before deploy)
# ---------------------------------------------------------------------------


@k3s.command(name="images-pull")
@click.option(
    "--stack",
    type=click.Choice(["meeting-scribe", "autosre", "all"], case_sensitive=False),
    default="all",
    show_default=True,
    help="Which stack's images to pre-pull from the registry.",
)
@click.option(
    "--enable-diarization",
    is_flag=True,
    help="Include the pyannote image (meeting-scribe stack).",
)
@click.option(
    "--values-file",
    type=click.Path(exists=True, path_type=Path),
    default=None,
    help="Custom Helm values file (meeting-scribe stack) - affects which images render.",
)
def images_pull(stack: str, enable_diarization: bool, values_file: Path | None) -> None:
    """Pre-pull chart container images into k3s containerd (online).

    \b
    The online counterpart to ``images-load`` (offline). Run it while the box still
    has internet so the big images (the ~10 GB vLLM image, the 24-27 GB scribe
    ASR/TTS images) land in containerd BEFORE deploy, keeping the bounded helm
    ``--wait`` for model load only. Refs are aggregated + deduped across the
    selected stacks and pulled under ONE shared budget (``PREPULL_BUDGET_S``); it
    fails closed if any image cannot be pulled within that budget.
    """
    stacks = ["autosre", "meeting-scribe"] if stack == "all" else [stack]
    refs: list[str] = []
    seen: set[str] = set()
    for s in stacks:
        inputs = resolve_deploy_inputs(
            s, enable_diarization=enable_diarization, values_file=values_file
        )
        if not inputs.chart_path.exists():
            raise click.ClickException(
                f"{s} helm chart not found: {inputs.chart_path}. "
                "Run `meeting-scribe k3s install` (or clone the repo) first."
            )
        for ref in _predeploy.chart_image_refs(
            inputs.chart_path,
            release=inputs.release,
            namespace=inputs.namespace,
            render_args=inputs.render_args,
        ):
            if ref not in seen:
                seen.add(ref)
                refs.append(ref)

    click.secho(
        f"\n=== Pre-pulling {len(refs)} image(s) for stack '{stack}' into containerd ===",
        bold=True,
    )
    # ONE shared deadline for the whole operation so `--stack all` can never exceed
    # PREPULL_BUDGET_S regardless of how many charts/images it spans.
    deadline = time.monotonic() + _core.PREPULL_BUDGET_S
    _predeploy.pull_refs(refs, strict=True, attempts=4, per_image_timeout=1800, deadline=deadline)
    click.secho("images-pull complete.", fg="green")


# ---------------------------------------------------------------------------
# deploy
# ---------------------------------------------------------------------------


@k3s.command()
@click.option(
    "--stack",
    type=click.Choice(["meeting-scribe", "autosre", "all"], case_sensitive=False),
    default="meeting-scribe",
    show_default=True,
    help="Which stack to deploy.",
)
@click.option(
    "--wait-timeout",
    default=_core.DEFAULT_DEPLOY_WAIT_TIMEOUT,
    show_default=True,
    type=int,
    help="Helm --wait timeout (seconds).",
)
@click.option(
    "--values-file",
    type=click.Path(exists=True, path_type=Path),
    default=None,
    help="Custom Helm values file (meeting-scribe stack).",
)
@click.option(
    "--enable-diarization/--no-enable-diarization",
    default=None,
    help="Enable pyannote speaker diarization (requires HF_TOKEN env var). When "
    "omitted, the persisted target intent (or chart default) is used, so a "
    "redeploy preserves the box's diarization choice.",
)
@click.option(
    "--profile",
    type=click.Choice([SHARED_PROFILE, DEDICATED_PROFILE], case_sensitive=False),
    default=SHARED_PROFILE,
    show_default=True,
    help="autosre vLLM GPU profile: shared (meeting-scribe) or dedicated (autoswe). "
    "Only meaningful for --stack autosre.",
)
def deploy(
    stack: str,
    wait_timeout: int,
    values_file: Path | None,
    enable_diarization: bool | None,
    profile: str,
) -> None:
    """Deploy meeting-scribe and/or autosre via Helm - GPU-profile gated.

    \b
    --stack meeting-scribe Deploy scribe backends (GATES the GPU to SHARED mode)
    --stack autosre Deploy only autosre (--profile shared|dedicated)
    --stack all Shared mode: autosre@0.70 + scribe backends

    The single autosre vLLM runs ONE of two mutually-exclusive profiles, so only
    meeting-scribe OR autoswe owns the GPU at a time:
      * meeting-scribe / --stack all → SHARED: pause autoswe, autosre@0.70 (room
        for ASR/TTS/pyannote), deploy scribe.
      * --stack autosre --profile dedicated (autoswe) → scribe backends scaled to
        0, autosre@0.80 (max coding throughput).
    After deployment, cut over: `autosre start` (translate vLLM up + warm) then
    `meeting-scribe k3s enable` (ASR/TTS/DIARIZE).
    """
    if stack in ("meeting-scribe", "all"):
        # SHARED mode: gate the GPU (pause autoswe + autosre@0.70) then scribe.
        _activate_shared_mode(wait_timeout)
        _deploy_meeting_scribe(values_file, wait_timeout, enable_diarization)
    elif profile == DEDICATED_PROFILE:
        # DEDICATED (autoswe) mode: scribe down + autosre@0.80.
        _activate_dedicated_mode(wait_timeout)
    else:
        # autosre alone at the shared profile (no scribe, no autoswe gating).
        _deploy_autosre(wait_timeout, profile=SHARED_PROFILE)
        _record_gpu_profile(SHARED_PROFILE, "autosre")


@dataclass(frozen=True)
class DeployInputs:
    """The chart + the SANITIZED render args that fix a stack's container-image set.

    ``render_args`` is for image DISCOVERY (helm template) only and never carries a
    real secret; the deploy path keeps its own real-token handling. Both the deploy
    pre-pull net and the `images-pull` command resolve through here, so they can
    never disagree on which images a stack will run.
    """

    stack: str
    release: str
    namespace: str
    chart_path: Path
    render_args: list[str]


def resolve_deploy_inputs(
    stack: str,
    *,
    enable_diarization: bool = False,
    values_file: Path | None = None,
) -> DeployInputs:
    """Resolve chart + image-discovery render args for a stack (single source of truth)."""
    if stack == "autosre":
        # autosre renders the same image set regardless of uid/profile overrides.
        # Disable the vLLM preempt configmap for image DISCOVERY: that template
        # hard-`fail`s when its patch file is absent (it is injected via
        # --set-file only on the real deploy path), and it carries no container
        # images, so turning it off cannot change the discovered image set. The
        # deploy path supplies the patch file and keeps preempt on.
        return DeployInputs(
            stack="autosre",
            release=_AUTOSRE_RELEASE,
            namespace=_AUTOSRE_NS,
            chart_path=_core._autosre_helm_chart_path(),
            render_args=["--set", "vllm.preempt.enabled=false"],
        )
    if stack == "meeting-scribe":
        render: list[str] = []
        if enable_diarization:
            # The pyannote workload (and its image) renders only with pyannote
            # enabled; the token feeds a Secret only, so a redacted value suffices.
            render += [
                "--set",
                "pyannote.enabled=true",
                "--set",
                f"huggingface.token={_REDACTED_PLACEHOLDER}",
            ]
        if values_file is not None:
            render += ["--values", str(values_file)]
        return DeployInputs(
            stack="meeting-scribe",
            release=_core.K3S_RELEASE,
            namespace=_core.K3S_NAMESPACE,
            chart_path=_core._helm_chart_path(),
            render_args=render,
        )
    raise click.ClickException(f"unknown stack: {stack}")


def _values_file_pyannote_enabled(values_file: Path | None) -> bool | None:
    """Read ``pyannote.enabled`` from a custom values file, or None if the file is
    absent or does not set it. Feeds the values-tier of the diarization target
    precedence (below an explicit flag, above persisted intent)."""
    if values_file is None:
        return None
    try:
        import yaml

        doc = yaml.safe_load(Path(values_file).read_text()) or {}
    except OSError, ValueError:
        return None
    pyannote = doc.get("pyannote") if isinstance(doc, dict) else None
    if isinstance(pyannote, dict) and "enabled" in pyannote:
        return bool(pyannote["enabled"])
    return None


def _prepull_net(inputs: DeployInputs) -> None:
    """Best-effort: pull any still-absent chart images before the bounded helm --wait.

    After the explicit online step (`k3s images-pull` / provision 4c) every image is
    already local, so this is near-instant. If an image is missing AND the registry
    is unreachable at deploy time, it fails fast (1 attempt, short per-image timeout)
    and lets helm + the failure diagnostics surface the real cause, rather than
    hanging. It NEVER aborts the deploy.
    """
    try:
        _predeploy.prepull_chart_images(
            inputs.chart_path,
            release=inputs.release,
            namespace=inputs.namespace,
            render_args=inputs.render_args,
            strict=False,
            attempts=1,
            per_image_timeout=120,
        )
    except Exception as e:
        # the net must never break a deploy
        click.secho(f"  image pre-pull net skipped ({e}); helm will pull inline.", fg="yellow")


def _deploy_meeting_scribe(
    values_file: Path | None, wait_timeout: int, enable_diarization: bool | None
) -> None:
    chart_path = _core._helm_chart_path()
    if not chart_path.exists():
        raise click.ClickException(
            f"Helm chart not found: {chart_path}. Run `meeting-scribe k3s install` first."
        )

    # Resolve the EFFECTIVE target diarization state (explicit flag > values file >
    # persisted intent > chart default) and persist it FIRST, before any gate can
    # fail, so a post-failure status/remediation run reads the box's intent rather
    # than the chart default and rebuilds the correct model set.
    diarization = target_diarization_enabled(
        explicit_flag=enable_diarization,
        values_inputs=_values_file_pyannote_enabled(values_file),
    )
    persist_intent(diarization)

    # Mirror the resolved diarization state into the PERSISTENT Helm overlay
    # (k3s-values.yaml) - the source of truth that every later helm_upgrade (the
    # web/CLI enable toggle, a re-deploy) renders from. This deploy passes the
    # token through an ephemeral --values file below; without also writing the
    # overlay, the FIRST toggle renders pyannote.enabled=false + an empty token
    # (dropping it from the release). Keep the overlay in sync with this deploy.
    from meeting_scribe.infra import deployment as _dep

    _dep.write_k3s_overlay({"pyannote": {"enabled": diarization}})

    extra_set: list[str] = []
    hf_values_path: Path | None = None
    if diarization:
        hf_token = os.environ.get("HF_TOKEN", "")
        if not hf_token:
            raise click.ClickException(
                "--enable-diarization requires HF_TOKEN env var (HuggingFace token with pyannote EULA accepted)."
            )
        # Persist the token to the overlay too (the toggle path reads it there).
        # Authoritative write (not the backfill helper): a re-deploy with a
        # rotated token must update the overlay, not keep the stale one.
        _dep.write_k3s_overlay({"huggingface": {"token": hf_token}})
        # Pass the token via a mode-0600 values file, never `--set` on argv:
        # --set would expose the secret in `ps`, /proc, and subprocess logging.
        fd, tmp = tempfile.mkstemp(prefix="ms-hf-", suffix=".yaml")
        with os.fdopen(fd, "w") as f:
            f.write(f"huggingface:\n  token: {json.dumps(hf_token)}\n")
        hf_values_path = Path(tmp)
        extra_set += ["--set", "pyannote.enabled=true", "--values", str(hf_values_path)]

    # The chart mounts the HF cache as a durable hostPath (no PVC). Verify it is
    # present + writable BEFORE helm upgrade, so a mis-pointed/unprovisioned cache
    # is caught here rather than silently re-downloading weights into a pod-local
    # dir on first start. Writability is checked for the POD identity (the
    # operator uid the chart runs as), not the invoking user: deploy may run
    # from a different account than the one the pods write the cache as.
    from meeting_scribe import paths

    pod_uid, pod_gid = _pins.pod_runtime_identity()
    hf_cache = paths.hf_cache_dir()
    if not paths.is_writable_for(hf_cache, pod_uid, pod_gid):
        raise click.ClickException(
            f"HF model-cache hostPath {hf_cache} is missing or not writable by the pod "
            f"identity (uid {pod_uid}) - provision it (`meeting-scribe host-setup`) before "
            "deploying, or weights re-download into the pod."
        )

    click.secho("\n=== Deploying meeting-scribe ===", bold=True)
    click.echo(f"Chart: {chart_path}")
    click.echo(f"Namespace: {_core.K3S_NAMESPACE}")

    # Gate before the bounded helm --wait: an old driver, a missing GPU CDI spec,
    # or a missing model each CrashLoopBackOff the pods, which would otherwise
    # surface only as a timeout.
    _predeploy.assert_gpu_driver_baseline()
    _predeploy.assert_gpu_runtime_ready()
    from meeting_scribe.recipes import required_model_ids

    scribe_models = required_model_ids(include_shared=False, diarization_enabled=diarization)
    for model_id in scribe_models:
        click.echo(f"scribe model: {model_id}")
        _predeploy.assert_offline_model_cached(model_id)
    click.secho("  driver baseline + scribe model weights OK.", fg="green")

    # Safety net: pull any image still absent so the bounded helm --wait below
    # covers only model load, not a multi-GB registry pull (see _prepull_net).
    _prepull_net(
        resolve_deploy_inputs(
            "meeting-scribe", enable_diarization=diarization, values_file=values_file
        )
    )

    # Pinned-ClusterIP guard: heal pre-pin Services, refuse stolen pins.
    _core._ensure_pinned_clusterips(_pins.SCRIBE_PINS)

    try:
        ok, detail = _core._helm_install_chart(
            release=_core.K3S_RELEASE,
            chart_path=str(chart_path),
            namespace=_core.K3S_NAMESPACE,
            values_file=str(values_file) if values_file else None,
            wait_timeout=wait_timeout,
            extra_args=extra_set,
        )
    finally:
        if hf_values_path is not None:
            hf_values_path.unlink(missing_ok=True)
    if not ok:
        _predeploy.dump_pod_diagnostics(_core.K3S_NAMESPACE)
        raise click.ClickException(f"Helm apply failed (meeting-scribe): {detail[:500]}")

    click.echo(f"Helm applied: {detail[:200]}")
    click.echo("Waiting for meeting-scribe rollout (aborts early on CrashLoopBackOff) ...")
    _predeploy.wait_for_rollout(_core.K3S_NAMESPACE, wait_timeout)
    click.secho("meeting-scribe deploy complete.", fg="green")


def _deploy_autosre(wait_timeout: int, profile: str = SHARED_PROFILE) -> None:
    chart_path = _core._autosre_helm_chart_path()
    if not chart_path.exists():
        raise click.ClickException(
            f"autosre Helm chart not found: {chart_path}. Clone the autosre repo to ~/autosre first."
        )

    # Pod securityContext must run as the OPERATOR's actual uid so the hostPath
    # mounts (/data/autosre, /data/dropbox) are writable. The chart defaults to
    # 1000, but a fresh delladmin gets a dynamic uid - derive it at deploy time.
    # provision runs deploy AS the operator, so os.getuid() is correct;
    # SDDC_OPERATOR_UID overrides for non-operator invocations.
    _uid_env = os.environ.get("SDDC_OPERATOR_UID")
    uid = int(_uid_env) if _uid_env else os.getuid()
    uid_set = [
        "--set",
        f"proxy.runAsUser={uid}",
        "--set",
        f"proxy.runAsGroup={uid}",
        "--set",
        f"proxy.fsGroup={uid}",
        "--set",
        f"dropbox.runAsUser={uid}",
        "--set",
        f"dropbox.runAsGroup={uid}",
        "--set",
        f"dropbox.fsGroup={uid}",
    ]

    # Inject the vLLM priority-preemption monkeypatch from its single source in
    # the autosre package - no duplicated copy in the chart. Without it,
    # --scheduling-policy=priority only reorders the WAITING queue and live
    # translation (priority -10) gets starved behind long coder requests.
    preempt_py = chart_path.parent.parent / "autosre" / "backends" / "vllm_priority_preempt.py"
    if preempt_py.exists():
        uid_set += ["--set-file", f"vllm.preempt.patchPy={preempt_py}"]
    else:
        click.secho(
            f"  WARNING: preempt patch not found at {preempt_py} - vLLM priority preemption stays OFF",
            fg="yellow",
        )

    # GPU profile: shared = chart defaults (0.70); dedicated = autoswe overrides.
    if profile == DEDICATED_PROFILE:
        uid_set += _DEDICATED_VLLM_OVERRIDES

    click.secho(f"\n=== Deploying autosre ({profile} profile) ===", bold=True)
    click.echo(f"Chart: {chart_path}")
    click.echo(f"Namespace: {_AUTOSRE_NS}")
    click.echo(f"Operator uid (pod runAsUser): {uid}")
    click.echo(f"vLLM GPU profile: {profile}")

    # Safety net: pull any image still absent so the bounded helm --wait below
    # covers only the 35B model load, not the ~10 GB vLLM image pull.
    _prepull_net(resolve_deploy_inputs("autosre"))

    # Gate before the bounded helm --wait: an old driver, a missing GPU CDI spec,
    # or a missing model each CrashLoopBackOff the vLLM pod, which would otherwise
    # surface only as a timeout collapsing into an opaque "context deadline exceeded".
    _predeploy.assert_gpu_driver_baseline()
    _predeploy.assert_gpu_runtime_ready()
    model_id = _predeploy.chart_vllm_model_id(chart_path)
    if model_id:
        click.echo(f"vLLM model: {model_id}")
        _predeploy.assert_offline_model_cached(model_id)
        click.secho("  driver baseline + model weights present in offline cache.", fg="green")

    # Pinned-ClusterIP guard: heal pre-pin Services, refuse stolen pins.
    _core._ensure_pinned_clusterips(_pins.AUTOSRE_PINS)

    ok, detail = _core._helm_install_chart(
        release=_AUTOSRE_RELEASE,
        chart_path=str(chart_path),
        namespace=_AUTOSRE_NS,
        values_file=None,
        wait_timeout=wait_timeout,
        extra_args=uid_set,
    )
    if not ok:
        _predeploy.dump_pod_diagnostics(_AUTOSRE_NS)
        raise click.ClickException(f"Helm apply failed (autosre): {detail[:500]}")

    click.echo(f"Helm applied: {detail[:200]}")
    click.echo("Waiting for autosre rollout (aborts early on CrashLoopBackOff) ...")
    _predeploy.wait_for_rollout(_AUTOSRE_NS, wait_timeout)

    # /health readiness never triggers Inductor/FlashInfer JIT codegen, so
    # without this the first USER request after a roll eats ~25s of compile.
    # Warm here, where the pod is actually replaced. The endpoint is the
    # chart-pinned ClusterIP constant: no lookup needed.
    from meeting_scribe.infra.health import warmup_vllm_chat

    click.echo("Warming vLLM (first-completion JIT) ...")
    ok, elapsed, warm_detail = warmup_vllm_chat(cluster_ips.K3S_TRANSLATE_URL)
    if ok:
        click.secho(f"  vLLM warmed in {elapsed:.1f}s ({warm_detail})", fg="green")
    else:
        click.secho(
            f"  WARNING: vLLM warmup failed after {elapsed:.1f}s: {warm_detail} - "
            "first live request will pay the JIT cost (or the server is unhealthy)",
            fg="yellow",
        )

    click.secho("autosre deploy complete.", fg="green")
    click.echo("\nRun `autosre status` to verify host clients see the pinned endpoints.")


# ---------------------------------------------------------------------------
# enable (health-gate the pinned backends, then restart onto them)
# ---------------------------------------------------------------------------


@k3s.command()
def enable() -> None:
    """Health-gated restart of meeting-scribe onto the k8s backend pods.

    Backend endpoints are chart-pinned ClusterIP constants (cluster_ips.py),
    so there is nothing to resolve or write: this verifies the pinned pods
    answer, regenerates the unit, and restarts.

    \b
    Steps:
      1. Detect pyannote state from the deployed Helm release
      2. Health-check the pinned backend endpoints (abort on failure)
      3. Regenerate meeting-scribe.service from the current template
      4. Restart meeting-scribe.service
    """
    click.echo("=== k3s enable: health-gated restart onto k8s backends ===")

    # 1. pyannote state.
    pyannote_enabled = _core._helm_pyannote_enabled()
    click.echo(f"\n[1/4] pyannote: {'enabled' if pyannote_enabled else 'disabled'}")

    # 2. Health-check the pinned endpoints before touching anything.
    click.echo("\n[2/4] Health-checking pinned backend endpoints ...")
    endpoints: dict[str, str] = {
        "vllm-asr": cluster_ips.K3S_ASR_URL,
    }
    # TTS is brought up on demand (idle-scaled to 0 until interpretation / audio-out
    # is wanted), so only gate the cutover on it when its deployment is actually
    # scaled up. When idle-scaled the server scales + inits it on first demand.
    tts_replicas = _core._deploy_replicas(_core.K3S_NAMESPACE, "meeting-scribe-tts")
    if tts_replicas and tts_replicas > 0:
        endpoints["tts"] = cluster_ips.K3S_TTS_URL
    else:
        click.echo("  tts: idle-scaled (on demand) - skipping health gate")
    if pyannote_enabled:
        endpoints["pyannote"] = cluster_ips.K3S_DIARIZE_URL
    failed = []
    for name, url in endpoints.items():
        ok, detail = _core._health_check_endpoint(url)
        click.echo(f"  {name} ({url}): {'OK' if ok else f'FAIL ({detail})'}")
        if not ok:
            failed.append(name)
    if failed:
        raise click.ClickException(
            f"Endpoints not healthy: {', '.join(failed)}. Fix pod health before retrying."
        )

    # 3. Regenerate the unit (drops any stale Docker deps).
    click.echo("\n[3/4] Regenerating meeting-scribe.service ...")
    try:
        _core._reinstall_meeting_scribe_unit()
        click.echo("  Unit regenerated and daemon-reload complete.")
    except Exception as e:
        click.echo(f"  WARNING: unit regeneration failed: {e!s} - using existing unit.")

    # 4. Restart.
    click.echo("\n[4/4] Restarting meeting-scribe.service ...")
    ok, detail = _core._systemd_restart_unit("meeting-scribe.service")
    if not ok:
        raise click.ClickException(
            f"meeting-scribe restart failed: {detail[:300]}. Check `meeting-scribe k3s status`."
        )
    click.echo("  Restarted OK.")

    click.echo("\nk3s enable complete. meeting-scribe is now using k8s backend pods.")


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


@k3s.command()
def status() -> None:
    """Show k8s cluster health summary (nodes, pods, services, helm)."""
    click.echo("=== k3s status ===\n")
    click.echo("--- Nodes ---")
    _run_kubectl(["get", "nodes", "-o", "wide"])
    for ns in (_core.K3S_NAMESPACE, _AUTOSRE_NS):
        click.echo(f"\n--- Pods ({ns}) ---")
        _run_kubectl(["get", "pods", "-n", ns, "-o", "wide"])
        click.echo(f"\n--- Services ({ns}) ---")
        _run_kubectl(["get", "services", "-n", ns])
    click.echo("\n--- Helm Releases ---")
    _run_helm(["list", "-A"])


def _run_kubectl(args: list[str]) -> None:
    try:
        result = subprocess.run(  # noqa: S603
            _core._sudo_if_needed(["kubectl"] + args),
            capture_output=True,
            text=True,
            timeout=15,
            env=_core._env_for_kubeconfig(),
        )
        click.echo(
            result.stdout.strip()
            if result.returncode == 0
            else f"  (kubectl failed: {result.stderr[:100]})"
        )
    except FileNotFoundError:
        click.echo("  kubectl not found")
    except subprocess.TimeoutExpired:
        click.echo("  kubectl timed out")


def _run_helm(args: list[str]) -> None:
    try:
        result = subprocess.run(  # noqa: S603
            _core._sudo_if_needed(["helm"] + args),
            capture_output=True,
            text=True,
            timeout=15,
            env=_core._env_for_kubeconfig(),
        )
        click.echo(
            result.stdout.strip()
            if result.returncode == 0
            else f"  (helm failed: {result.stderr[:100]})"
        )
    except FileNotFoundError:
        click.echo("  helm not found")
    except subprocess.TimeoutExpired:
        click.echo("  helm timed out")
