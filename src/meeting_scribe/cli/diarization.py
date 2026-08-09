"""``meeting-scribe diarization …`` - manage the optional, EULA-gated
speaker-diarization (pyannote) add-on from the CLI.

Mirrors the admin REST surface (``routes/admin_models.py``): validate + store a
HuggingFace token, toggle diarization, and download the gated models. The token
is validated before it is persisted and is never echoed.
"""

from __future__ import annotations

import click

from meeting_scribe.cli import cli


@cli.group("diarization")
def diarization_group() -> None:
    """Optional EULA-gated speaker diarization (pyannote)."""


@diarization_group.command("status")
def status_cmd() -> None:
    """Show deployment mode, token/enable state, and gated-model presence."""
    from meeting_scribe.endpoints import resolve_diarize_enabled
    from meeting_scribe.infra import deployment
    from meeting_scribe.recipes import all_model_ids
    from meeting_scribe.routes import admin_models as _am

    enabled = resolve_diarize_enabled()
    gated = all_model_ids(include_shared=True, gated_only=True)

    click.echo(f"  deployment mode : {deployment.deployment_mode()}")
    click.echo(
        f"  diarization     : {'ENABLED' if enabled else 'disabled'} (runtime-config diarize_enabled)"
    )
    click.echo(
        f"  pyannote pod    : {'deployed' if deployment.pyannote_overlay_enabled() else 'not deployed'}"
    )
    click.echo(f"  HF token        : {'set' if _am._token_set() else 'NOT SET'}")
    click.echo("  gated models:")
    for m in gated:
        click.echo(f"    {'[cached]' if _am._model_cached(m) else '[missing]'} {m}")


@diarization_group.command("token")
@click.option("--token", default=None, help="HuggingFace token (prompted, hidden, if omitted).")
@click.option(
    "--force",
    is_flag=True,
    help="Persist even when validation only failed due to network errors.",
)
def token_cmd(token: str | None, force: bool) -> None:
    """Validate a HuggingFace token + EULA acceptance, then store it.

    Stored to ``.env`` (compose) or the persistent Helm values overlay (k3s).
    The token is validated BEFORE it is persisted and never printed back.
    """
    from meeting_scribe.hf_preflight import validate_hf_access
    from meeting_scribe.infra import deployment
    from meeting_scribe.recipes import all_model_ids

    token = token or click.prompt("HuggingFace token", hide_input=True)
    gated = all_model_ids(include_shared=True, gated_only=True)
    click.echo(f"==> Validating token against {len(gated)} gated model(s)…")
    report = validate_hf_access(token, gated)
    if not report.ok and not (force and report.has_only_network_failures):
        click.secho(report.render(), fg="red", err=True)
        raise click.ClickException("token/EULA validation failed (see above)")

    if deployment.is_k3s_mode():
        deployment.write_k3s_overlay({"huggingface": {"token": token}})
        sink = "Helm values overlay"
    else:
        deployment.set_env_var("HF_TOKEN", token)
        sink = ".env"
    if force and report.has_only_network_failures:
        click.secho(f"[WARN] network unverified - token saved to {sink} unverified", fg="yellow")
    else:
        click.secho(f"Token verified for {report.whoami!r} and saved to {sink}.", fg="green")


@diarization_group.command("enable")
@click.option("--on/--off", "enabled", default=True, show_default=True)
def enable_cmd(enabled: bool) -> None:
    """Enable (or --off disable) diarization - authoritative, hot-reloaded.

    Same flow as the web Settings toggle: deploys (enable) or tears down
    (disable) the pyannote pod via ``helm upgrade``, persists the
    ``diarize_enabled`` runtime-config knob, and SIGHUPs the running server so
    it re-inits / stops the backend live - no ``.env``, no restart. The helm op
    runs inline (~1-2 min). Disable frees GPU VRAM (deferred while a full-audio
    diarization job is still running).
    """
    from meeting_scribe import runtime_config
    from meeting_scribe.cli._common import _sighup_running_server
    from meeting_scribe.infra import deployment

    if enabled:
        click.echo("==> Deploying pyannote pod via helm (this takes ~1-2 min)…")
        deployment.apply_diarization_enable()
        _sighup_running_server()
        click.secho("Diarization enabled and applied live (no restart needed).", fg="green")
        return

    # Disable: flip the knob + SIGHUP so the server stops the in-process
    # backend, THEN tear down the pod (gated by the in-use lease).
    runtime_config.instance().set("diarize_enabled", False)
    _sighup_running_server()
    click.echo("==> Tearing down pyannote pod via helm…")
    try:
        torn_down = deployment.apply_diarization_disable_teardown()
    except Exception:
        # Teardown failed; helper restored diarize_enabled=True - re-apply so
        # the server brings the backend back up.
        _sighup_running_server()
        raise
    if torn_down:
        click.secho("Diarization disabled; pod removed (GPU memory freed).", fg="green")
    else:
        click.secho(
            "Diarization disabled; pod teardown deferred (a full-audio diarization "
            "job is still running - it frees automatically when the job finishes).",
            fg="yellow",
        )


@diarization_group.command("add")
def add_cmd() -> None:
    """Download the gated diarization models to the HuggingFace cache."""
    from meeting_scribe.infra import deployment
    from meeting_scribe.infra.containers import pull_models
    from meeting_scribe.infra.local import LocalRunner
    from meeting_scribe.recipes import all_model_ids

    if deployment.is_k3s_mode():
        raise click.ClickException(
            "k3s mode: use the admin UI / `helm upgrade` path to roll the "
            "pyannote pod (CLI add is compose-only)."
        )
    token = deployment.get_hf_token()
    if not token:
        raise click.ClickException("no HF token configured - run `diarization token` first")
    gated = all_model_ids(include_shared=True, gated_only=True)
    click.echo(f"==> Downloading {len(gated)} gated model(s) to the HF cache…")
    pull_models(LocalRunner(), gated, hf_token=token)
    click.secho("Diarization models downloaded.", fg="green")
