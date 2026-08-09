"""gb10 sub-group: provision + lifecycle for the GB10 model containers."""

from __future__ import annotations

import os
import sys

import click

from meeting_scribe.cli import cli
from meeting_scribe.cli._common import DEFAULT_LOCAL_HOST, DEFAULT_PORT


@cli.group()
def gb10() -> None:
    """GB10 infrastructure helpers - HF model prefetch + k3s backend health."""


@gb10.command()
@click.option(
    "--host",
    envvar="SCRIBE_GB10_HOST",
    default=DEFAULT_LOCAL_HOST,
    help="GB10 IP address (default: localhost)",
)
def setup(host: str) -> None:
    """Provision a GB10 node: pull HuggingFace models into the local cache.

    Container images come from the k3s charts (ghcr / `images load`); this only
    pre-fetches the HF model weights the pods read from the shared cache.
    """
    from meeting_scribe.infra.containers import ModelPullError, pull_models
    from meeting_scribe.infra.runner import get_runner
    from meeting_scribe.recipes import required_model_ids
    from meeting_scribe.runtime.diarization_target import target_diarization_enabled

    ssh = get_runner(host)

    if not ssh.is_reachable():
        click.secho(f"Cannot reach GB10 at {host}", fg="red")
        sys.exit(1)

    click.secho(f"Connected to GB10 at {host}", fg="green")

    # Scope to the box's target config so a no-diarization box never attempts the
    # gated pyannote pull (which 403s without an accepted EULA).
    model_ids = required_model_ids(
        include_shared=False, diarization_enabled=target_diarization_enabled()
    )
    click.echo(f"Pulling {len(model_ids)} models...")
    try:
        pull_models(ssh, model_ids)
    except ModelPullError as exc:
        click.secho(f"  ✗ {exc.model_id}: {exc.hint}", fg="red")
        sys.exit(1)
    click.secho("Models downloaded", fg="green")


@gb10.command("status")
@click.option(
    "--host",
    envvar="SCRIBE_GB10_HOST",
    default=DEFAULT_LOCAL_HOST,
    help="GB10 IP address (default: localhost)",
)
def gb10_status(host: str) -> None:
    """Check health of all k3s backend services on the GB10."""
    import asyncio

    from meeting_scribe.infra.health import check_all_services
    from meeting_scribe.infra.runner import is_local

    # Health check services (hit localhost when running on the GB10 itself)
    click.echo("Service health:")
    health_host = "localhost" if is_local(host) else host
    results = asyncio.run(check_all_services(health_host))
    for name, svc_status in results.items():
        color = "green" if svc_status.healthy else "red"
        model_info = f" ({svc_status.model})" if svc_status.model else ""
        click.secho(
            f"  {name}: {'healthy' if svc_status.healthy else 'unhealthy'}{model_info}", fg=color
        )


@gb10.command("pull-models")
@click.option(
    "--host",
    envvar="SCRIBE_GB10_HOST",
    default=DEFAULT_LOCAL_HOST,
    help="GB10 IP address (default: localhost)",
)
@click.option(
    "--include-shared/--no-include-shared",
    default=True,
    help=(
        "Include recipes flagged `mode: shared` (the autosre-owned "
        "translation model). Default ON - customer-install GB10s "
        "always run autosre locally and need the model pre-cached "
        "to avoid `LocalEntryNotFoundError` crash-loops on first "
        "boot. Pass --no-include-shared on a dev box that explicitly "
        "doesn't run autosre to skip the ~35 GB Qwen3.6 download."
    ),
)
@click.option(
    "--include-diarization/--no-include-diarization",
    default=None,
    help=(
        "Include the gated diarization model (pyannote community-1). When "
        "omitted, the box's target diarization state (persisted intent or chart "
        "default) decides, so a no-diarization box does NOT attempt the gated "
        "pull its operator never accepted the EULA for. Pass the flag to override."
    ),
)
def pull_models_cmd(host: str, include_shared: bool, include_diarization: bool | None) -> None:
    """Download the required models to the GB10's HuggingFace cache."""
    import os
    import sys

    from meeting_scribe.cli._common import PROJECT_ROOT
    from meeting_scribe.hf_preflight import validate_hf_access
    from meeting_scribe.infra.containers import ModelPullError
    from meeting_scribe.infra.containers import pull_models as _pull
    from meeting_scribe.infra.runner import get_runner
    from meeting_scribe.recipes import all_model_ids, required_model_ids
    from meeting_scribe.runtime.diarization_target import target_diarization_enabled

    # Scope the pull set to the box's TARGET config: the gated diarization model
    # is only included when diarization is the target state (this is the gated 403
    # + segfault the customer hit when --include-shared pulled pyannote anyway).
    diarization = target_diarization_enabled(explicit_flag=include_diarization)
    model_ids = required_model_ids(include_shared=include_shared, diarization_enabled=diarization)

    hf_token = os.environ.get("HF_TOKEN", "")
    if not hf_token:
        dotenv = PROJECT_ROOT / ".env"
        if dotenv.exists():
            for line in dotenv.read_text().splitlines():
                line = line.strip()
                if line.startswith("HF_TOKEN="):
                    hf_token = line.partition("=")[2].strip().strip("'\"")
                    break
    if not hf_token:
        click.secho(
            "HF_TOKEN not configured. Run `meeting-scribe setup` first to "
            "validate your token + accept gated-model EULAs.",
            fg="red",
        )
        sys.exit(1)
    click.echo(f"Validating HF_TOKEN ({hf_token[:6]}…) against {len(model_ids)} model(s)…")
    report = validate_hf_access(hf_token, model_ids)
    if not report.ok:
        click.secho(report.render(), fg="red", err=True)
        sys.exit(1)

    # validate_hf_access uses model_info, which a gated repo can pass on metadata
    # alone while the file download stays 403. auth_check enforces the authorized
    # list, so fail FAST here with the EULA link rather than mid-download.
    gated_in_set = [m for m in model_ids if m in set(all_model_ids(gated_only=True))]
    if gated_in_set and not _gated_access_ok(gated_in_set, hf_token):
        sys.exit(1)

    ssh = get_runner(host)

    click.echo(f"Pulling {len(model_ids)} models to {host}:/data/huggingface...")
    for mid in model_ids:
        click.echo(f"  {mid}")
    try:
        _pull(ssh, model_ids)
    except ModelPullError as exc:
        click.secho(f"\n  ✗ {exc.model_id}: {exc.hint}", fg="red", err=True)
        sys.exit(1)
    click.secho("All models downloaded and verified offline", fg="green")


def _gated_access_ok(gated_ids: list[str], hf_token: str) -> bool:
    """Confirm the token is on each gated repo's authorized list via auth_check.

    Returns False (after printing the EULA link) on the first repo the token
    cannot access. Falls through to True if auth_check is unavailable, leaving the
    per-model download catch as the backstop."""
    from huggingface_hub import HfApi

    api = HfApi(token=hf_token)
    auth_check = getattr(api, "auth_check", None)
    if auth_check is None:
        return True
    for model_id in gated_ids:
        try:
            auth_check(model_id)
        except Exception:
            click.secho(
                f"  ✗ {model_id}: this gated model is not accessible with your token.\n"
                f"    Accept the EULA at https://huggingface.co/{model_id}, then re-run\n"
                f"    (or pass --no-include-diarization if this box does not run diarization).",
                fg="red",
                err=True,
            )
            return False
    return True


@gb10.command("verify-models")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
@click.argument("models", nargs=-1)
def verify_models_cmd(as_json: bool, models: tuple[str, ...]) -> None:
    """Verify model snapshots resolve OFFLINE in this box's local HF cache.

    Runs locally against ``/data/huggingface`` (the offline pods' cache). With no
    MODELS argument, checks the box's target required set; otherwise checks exactly
    the listed model ids. Exits nonzero if any is missing or incomplete. Used by
    the remote pull path to verify on the TARGET, not the caller."""
    import json
    import sys

    from meeting_scribe import paths
    from meeting_scribe.infra.containers import verify_offline_resolves
    from meeting_scribe.recipes import required_model_ids
    from meeting_scribe.runtime.diarization_target import target_diarization_enabled

    hub = str(paths.hf_hub_cache_dir())
    model_ids = list(models) or required_model_ids(
        include_shared=True, diarization_enabled=target_diarization_enabled()
    )
    results = {m: verify_offline_resolves(m, hub) for m in model_ids}
    all_ok = all(ok for ok, _ in results.values())
    if as_json:
        click.echo(
            json.dumps(
                {
                    "ok": all_ok,
                    "models": {m: {"ok": ok, "detail": d} for m, (ok, d) in results.items()},
                }
            )
        )
    else:
        for m, (ok, detail) in results.items():
            click.secho(
                f"  {'OK     ' if ok else 'MISSING'} {m}" + ("" if ok else f"  ({detail})"),
                fg="green" if ok else "red",
            )
    if not all_ok:
        sys.exit(1)


@gb10.command("start")
@click.option("--port", "-p", default=DEFAULT_PORT, help="Server port")
@click.option("--debug", is_flag=True, help="Enable debug logging")
@click.pass_context
def gb10_start(ctx: click.Context, port: int, debug: bool) -> None:
    """Start meeting-scribe server with GB10 profile.

    Binds to 0.0.0.0 so the server is accessible from the WiFi hotspot.
    """
    from meeting_scribe.cli.lifecycle import start

    os.environ["SCRIBE_PROFILE"] = "gb10"
    os.environ.setdefault("SCRIBE_HOST", "0.0.0.0")  # noqa: S104
    click.echo("Starting with GB10 profile (Qwen3-ASR, vLLM, pyannote)...")
    click.echo(f"  Bind: 0.0.0.0:{port} (accessible from hotspot)")

    # ctx.invoke runs the target command in the live click.Context so
    # its click.echo output reaches the terminal. The previous
    # CliRunner().invoke(...) was Click's *test* harness - it captured
    # stdout/stderr into a Result object and silently swallowed every
    # status message, masking failures behind exit code 0.
    ctx.invoke(start, port=port, foreground=True, debug=debug)
