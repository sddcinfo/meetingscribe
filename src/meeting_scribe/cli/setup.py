"""First-run setup + thin top-level aliases that proxy gb10 subcommands.

``meeting-scribe up`` / ``down`` / ``containers`` are kept as top-level
aliases of ``meeting-scribe gb10 up|down|status`` so the most common
operator commands stay one word.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys

import click

from meeting_scribe.cli import cli
from meeting_scribe.cli._common import (
    DEFAULT_LOCAL_HOST,
    PROJECT_ROOT,
    _ensure_admin_tls_certs,
    _ensure_port80_bind,
)


def _hf_token_in_dotenv(path) -> bool:
    """True iff ``path`` already contains a non-empty HF_TOKEN= line."""
    try:
        if not path.exists():
            return False
        for line in path.read_text().splitlines():
            line = line.strip()
            if line.startswith("HF_TOKEN=") and line.partition("=")[2].strip():
                return True
    except OSError:
        return False
    return False


@cli.command("setup")
def first_run_setup():
    """First-time setup - install dependencies, configure credentials, pull models."""
    click.secho("=== Meeting Scribe Setup ===", fg="cyan", bold=True)
    click.echo()

    issues: list[str] = []

    # 1. Check / create .venv
    venv_dir = PROJECT_ROOT / ".venv"
    if venv_dir.exists():
        click.secho("[OK] .venv exists", fg="green")
    else:
        click.echo("Creating virtual environment...")
        result = subprocess.run(  # noqa: S603
            [sys.executable, "-m", "venv", str(venv_dir)],
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            click.secho("[OK] .venv created", fg="green")
        else:
            click.secho("[FAIL] Could not create .venv", fg="red")
            issues.append("venv creation failed")

    # 2. Check pip install -e .
    pip_bin = venv_dir / "bin" / "pip"
    if pip_bin.exists():
        result = subprocess.run(  # noqa: S603
            [str(pip_bin), "show", "meeting-scribe"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 0:
            click.secho("[OK] meeting-scribe installed (editable)", fg="green")
        else:
            click.echo("Installing meeting-scribe in editable mode...")
            result = subprocess.run(  # noqa: S603
                [str(pip_bin), "install", "-e", str(PROJECT_ROOT)],
                capture_output=True,
                text=True,
                timeout=300,
            )
            if result.returncode == 0:
                click.secho("[OK] meeting-scribe installed", fg="green")
            else:
                click.secho("[FAIL] pip install failed", fg="red")
                issues.append("pip install -e . failed")
    else:
        issues.append(".venv/bin/pip not found")

    # 3. Check HF_TOKEN - and validate it against every gated model
    # meeting-scribe will download. Plan §1.3 call site #3
    # (interactive/advisory: network errors warn-only, token/EULA
    # failures hard-fail, all-OK saves token to .env).
    dotenv = PROJECT_ROOT / ".env"
    hf_token = os.environ.get("HF_TOKEN", "")
    if not hf_token and dotenv.exists():
        for line in dotenv.read_text().splitlines():
            line = line.strip()
            if line.startswith("HF_TOKEN="):
                hf_token = line.partition("=")[2].strip()
                break

    if not hf_token:
        click.secho("[MISSING] HF_TOKEN not configured.", fg="yellow")
        click.echo(
            "\nMeeting-scribe needs a Hugging Face READ token. Only the two\n"
            'pyannote models below are gated - you MUST click "Agree and access\n'
            'repository" on each one (in a browser, while logged in to the same\n'
            "HF account) BEFORE pasting the token here. The Qwen models in the\n"
            "stack are Apache-2.0 open-weight and download with the same token\n"
            "without per-model acceptance:\n"
        )
        # Recipe-driven (gated_only=True picks up `gated: true` recipes plus
        # any `gated_dependencies` siblings), so adding a new gated model
        # auto-extends the prompt.
        try:
            from meeting_scribe.recipes import all_model_ids

            for mid in all_model_ids(include_shared=True, gated_only=True):
                click.echo(f"  https://huggingface.co/{mid}")
        except Exception:
            # Hard-fallback list - only used if recipes import fails.
            for mid in (
                "pyannote/speaker-diarization-community-1",
                "pyannote/segmentation-3.0",
            ):
                click.echo(f"  https://huggingface.co/{mid}")
        click.echo(
            "\nMint a token at: https://huggingface.co/settings/tokens\n"
            '(role "read" is sufficient; "write" is unnecessary).\n'
        )
        token = click.prompt(
            "Paste the token here, or press Enter to skip",
            default="",
            show_default=False,
        ).strip()
        if not token:
            issues.append("HF_TOKEN not configured (needed for model downloads)")
        else:
            hf_token = token

    if hf_token:
        # Validate against gated-model list before persisting to .env.
        # Only the gated models actually need EULA checks; open-weight
        # models pass any valid token, so probing them adds latency
        # without information.
        from meeting_scribe.hf_preflight import validate_hf_access
        from meeting_scribe.recipes import all_model_ids

        click.echo(f"\nValidating HF_TOKEN ({hf_token[:6]}…) against gated models…")
        report = validate_hf_access(hf_token, all_model_ids(include_shared=True, gated_only=True))
        if report.ok:
            click.secho(f"[OK] HF_TOKEN verified for {len(report.results)} model(s)", fg="green")
            if not _hf_token_in_dotenv(dotenv):
                with open(dotenv, "a") as f:
                    f.write(f"\nHF_TOKEN={hf_token}\n")
                click.secho("[OK] HF_TOKEN saved to .env (mode 0600)", fg="green")
                os.chmod(dotenv, 0o600)
        elif report.has_only_network_failures:
            # Advisory site: log yellow + save token + flag in issues.
            click.secho(report.render(), fg="yellow", err=True)
            click.secho(
                "[WARN] Network unreachable from this host - token saved unverified. "
                "The customer-side probe (during `sddc gb10 onboard` stage 2.5) is "
                "the authoritative gate.",
                fg="yellow",
            )
            if not _hf_token_in_dotenv(dotenv):
                with open(dotenv, "a") as f:
                    f.write(f"\nHF_TOKEN={hf_token}\n")
                os.chmod(dotenv, 0o600)
            issues.append("HF_TOKEN saved but not verified - network unreachable")
        else:
            # Token invalid OR EULA missing OR not-found → don't save, hard-fail.
            click.secho(report.render(), fg="red", err=True)
            issues.append("HF_TOKEN failed validation - see above for the model URL(s) to accept")

    # 4. TLS certs
    ok, detail = _ensure_admin_tls_certs()
    if ok:
        click.secho(f"[OK] {detail}", fg="green")
    else:
        click.secho(f"[FAIL] {detail}", fg="red")
        issues.append("TLS cert generation failed")

    # 5. Port 80 bind capability for the in-process guest HTTP listener
    granted, detail = _ensure_port80_bind()
    if granted:
        click.secho(f"[OK] Python can bind port 80 ({detail})", fg="green")
    else:
        click.secho("[WARN] Port 80 bind capability not granted", fg="yellow")
        for line in detail.splitlines():
            click.echo(f"  {line}")
        issues.append("port 80 bind capability not granted (guest listener will fail)")

    # 6. Docker
    if shutil.which("docker"):
        result = subprocess.run(
            ["docker", "info"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 0:
            click.secho("[OK] Docker is available", fg="green")
        else:
            click.secho("[WARN] Docker installed but not running or no permission", fg="yellow")
            issues.append("Docker not accessible (check daemon / group membership)")
    else:
        click.secho("[MISSING] Docker not found", fg="yellow")
        issues.append("Docker not installed")

    # Summary
    click.echo()
    if issues:
        click.secho(f"Setup complete with {len(issues)} issue(s):", fg="yellow")
        for issue in issues:
            click.echo(f"  - {issue}")
    else:
        click.secho("Setup complete! All checks passed.", fg="green")
    click.echo()
    click.echo("Next steps:")
    click.echo("  meeting-scribe gb10 up      # Start model containers")
    click.echo("  meeting-scribe start         # Start the server")


@cli.command()
@click.option(
    "--enable-diarization/--no-enable-diarization",
    default=None,
    help="Enable pyannote diarization (requires HF_TOKEN). Omitted keeps the "
    "box's persisted intent / chart default.",
)
@click.pass_context
def up(ctx, enable_diarization):
    """Bring meeting-scribe fully up: deploy the k3s backends, then cut over.

    Two canonical steps, so a single ``up`` leaves the box actually serving (not
    just the pods scheduled):

      1. ``k3s deploy`` - gate the GPU to SHARED mode and Helm-deploy the scribe
         backends (ASR/TTS, plus pyannote when enabled), waiting for rollout.
      2. ``k3s enable`` - health-check the pinned endpoints, regenerate the unit,
         and restart the front-end so it actually dials the freshly-up pods.

    Idempotent: safe to re-run, a no-op when already up. Step 2 restarts the
    server via ``systemctl --user``, so run this as the appliance operator.
    """
    from meeting_scribe.cli.k3s import deploy, enable

    ctx.invoke(deploy, stack="meeting-scribe", enable_diarization=enable_diarization)
    ctx.invoke(enable)


@cli.command()
@click.pass_context
def down(ctx):
    """Scale the meeting-scribe model backends to 0 (alias for the scribe-down path)."""
    from meeting_scribe.cli.k3s import _scale_scribe_down

    _scale_scribe_down()


@cli.command()
@click.option("--host", envvar="SCRIBE_GB10_HOST", default=DEFAULT_LOCAL_HOST)
def containers(host):
    """Check container status (alias for gb10 status)."""
    from meeting_scribe.cli.gb10 import gb10_status

    gb10_status.callback(host=host)


@cli.command("factory-reset")
@click.option("--yes", is_flag=True, help="Skip confirmation prompt.")
def factory_reset_cmd(yes: bool) -> None:
    """Wipe admin credentials so the box re-derives its deterministic defaults.

    Atomically:
      * bumps ``auth-version`` (every existing admin cookie fails verify)
      * removes ``setup-complete`` + the LIVE HMACs (admin password,
        guest PIN) + any custom ``admin-login-password``
      * clears the AP password from the persisted settings store and
        leaves ``wifi_mode=admin`` so the AP comes back on the next boot

    A subsequent ``meeting-scribe restart`` re-runs ``ensure_claimed()``,
    re-minting the deterministic ``DellMeetingAdmin<pin>`` credential and
    bringing the admin AP back up - zero-touch recovery.
    """
    from meeting_scribe import setup_state

    if not yes:
        click.confirm(
            "This will reset the admin password to the deterministic default. Continue?",
            abort=True,
        )

    # No rotating-secret artifact to regenerate beyond what
    # setup_state.factory_reset already handles internally.
    regenerate_secrets = None

    # Clear any custom AP password persisted in settings_store, but keep
    # wifi_mode=admin so the next boot brings the AP back up (the AP is
    # how the operator reaches the box to sign in after a reset).
    try:
        from meeting_scribe.server_support.settings_store import (
            _save_settings_override,
        )

        _save_settings_override({"admin_password": "", "wifi_mode": "admin"})
    except Exception as exc:
        click.secho(f"warning: could not clear settings_store: {exc}", fg="yellow")

    setup_state.factory_reset(regenerate_secrets=regenerate_secrets)
    click.secho("[OK] factory reset complete", fg="green")
    click.echo("Run `meeting-scribe restart` to bring the box back up with default creds.")
