"""``meeting-scribe dev`` - the dev sidecar lifecycle (A2).

A second front-end on ``:8080`` that shares the k3s GPU backends but isolates
its config / state / data / auth / temp from prod (see the A3 env block in
``install_service._dev_environment``). It runs as the same operator user, under
the operator's ``systemctl --user`` manager, from a *separate clone* - so this
group is deliberately NOT an ``@operator_command``: that decorator both
switches user and CDs into the prod operator checkout (``~delladmin/<name>``),
which would discard the dev clone (A1a / A2a).

Verbs: ``install`` / ``uninstall`` / ``up`` / ``down`` / ``restart`` /
``status`` / ``logs``. Backend endpoints are the chart-pinned ClusterIP
constants (``cluster_ips.py``), shared with prod by construction: the old
``sync-backends`` .env mirroring is gone.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import click

from meeting_scribe.cli import cli
from meeting_scribe.cli._common import (
    _DEV_SYSTEMD_UNIT,
    PROJECT_ROOT,
    _ensure_admin_tls_certs,
)
from meeting_scribe.cli.install_service import (
    _daemon_reload_and_enable,
    _render_dev_unit,
    _systemctl_user,
    _user_unit_dir,
    _write_unit_atomic,
)

# The prod public checkout. A dev sidecar must never render a unit whose
# WorkingDirectory resolves here (A2a): that is the operator's prod clone, and
# bouncing into it defeats the whole point of an isolated dev instance.
_PROD_CLONE = Path("/data/repos/meetingscribe")


def _resolve_dev_repo(repo_opt: str | None) -> Path:
    """Resolve + validate the dev clone path (A2a).

    Defaults to the invoking clone (``PROJECT_ROOT``). Refuses the prod clone
    so ``dev install`` can never install a sidecar that runs out of prod's tree.
    """
    repo = Path(repo_opt).expanduser().resolve() if repo_opt else PROJECT_ROOT.resolve()
    if repo == _PROD_CLONE.resolve():
        raise click.ClickException(
            f"refusing to install a dev sidecar from the prod clone {_PROD_CLONE}. "
            "Run `meeting-scribe dev install` from a separate dev checkout "
            "(or pass --repo <dev-checkout>)."
        )
    if not (repo / "src" / "meeting_scribe").is_dir():
        raise click.ClickException(f"--repo {repo} does not look like a meeting-scribe checkout")
    return repo


def _assert_operator_ownership() -> None:
    """Fail fast if the invoking user is not the operator (A-OWN).

    The dev sidecar shares prod's ``/data`` (it mkdirs ``/data/meeting-scribe-dev``
    beside the prod siblings) and reaches the k3s backends, both of which work
    only because prod runs as the operator who owns ``/data`` and can read the
    kubeconfig. If the invoking user cannot write the prod data root, none of
    that holds, so refuse with a clear message rather than installing a unit
    that will hard-fail at boot.
    """
    from meeting_scribe import paths

    root = paths.DURABLE_DATA_ROOT
    if not paths.is_writable_dir(root):
        raise click.ClickException(
            f"dev install must run as the operator who owns {root} (mode 0775). "
            f"The invoking user cannot write {root}; switch to the operator user "
            "(the one prod's systemd --user manager runs as) and re-run."
        )


def _dev_dirs(home: Path) -> list[Path]:
    """Directories the dev unit's env block points at, pre-created at install."""
    cfg = home / ".config-meeting-scribe-dev" / "meeting-scribe"
    return [
        home / ".config-meeting-scribe-dev",
        cfg,  # admin-secret + session-salt live here
        home / ".local" / "state-meeting-scribe-dev" / "var-lib",
        home / ".local" / "share-meeting-scribe-dev",
        home / ".cache" / "meeting-scribe-dev" / "tmp",
        Path("/data/meeting-scribe-dev"),
    ]


@cli.group("dev")
def dev() -> None:
    """Dev sidecar on :8080 sharing the k3s GPU backends (isolated config/state/data)."""


@dev.command("install")
@click.option("--repo", default=None, help="Dev checkout path (default: this clone).")
@click.option("--no-enable", is_flag=True, help="Write the unit but do not enable/start it.")
@click.option("--no-start", is_flag=True, help="Enable for boot but skip starting now.")
@click.option("-q", "--quiet", is_flag=True, help="Reduce output to errors only.")
def dev_install(repo: str | None, no_enable: bool, no_start: bool, quiet: bool) -> None:
    """Install the dev sidecar user unit (A1-A5).

    Runs AS the operator from a separate dev clone. Pre-creates the isolated
    config/state/data/temp dirs, ensures the dev clone's TLS certs, then
    writes + enables ``meeting-scribe-dev.service``. Backend endpoints are
    the chart-pinned ClusterIP constants; nothing is synced into .env.
    """
    if shutil.which("systemctl") is None:
        click.secho("systemctl not found - this OS doesn't use systemd.", fg="red")
        sys.exit(1)

    dev_repo = _resolve_dev_repo(repo)
    _assert_operator_ownership()

    venv_bin = dev_repo / ".venv" / "bin"
    if not (venv_bin / "python3").exists():
        click.secho(
            f"dev venv missing: {venv_bin}/python3\nRun ./bootstrap.sh in {dev_repo} first.",
            fg="red",
        )
        sys.exit(1)

    # A3: pre-create the isolated dirs the env block points at.
    home = Path.home()
    for d in _dev_dirs(home):
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            click.secho(f"could not create dev dir {d}: {e}", fg="red")
            sys.exit(1)
    if not quiet:
        click.secho("[OK] dev config/state/data/temp dirs ready", fg="green")

    # A5: ensure the dev clone's own certs/ pair (SANs cover the AP IP). The
    # helper writes into PROJECT_ROOT/certs, which is this dev clone when run
    # from it. When --repo points elsewhere we still ensure the local certs;
    # the dev unit runs from dev_repo whose certs server.main() loads.
    cert_ok, cert_detail = _ensure_admin_tls_certs()
    if not cert_ok:
        click.secho(f"[WARN] dev TLS certs: {cert_detail}", fg="yellow")
    elif not quiet:
        click.secho(f"[OK] {cert_detail}", fg="green")

    unit_path = _user_unit_dir() / _DEV_SYSTEMD_UNIT
    body = _render_dev_unit(project_root=dev_repo, venv_bin=venv_bin)
    _write_unit_atomic(unit_path, body, quiet)
    _daemon_reload_and_enable(
        _DEV_SYSTEMD_UNIT, no_enable=no_enable, no_start=no_start, quiet=quiet
    )
    if not no_enable and not no_start:
        click.echo(
            "  Verify:  systemctl --user status meeting-scribe-dev.service\n"
            "  API:     curl -k https://localhost:8080/api/status\n"
            "  Logs:    journalctl --user -u meeting-scribe-dev.service -f"
        )


@dev.command("uninstall")
@click.option("-q", "--quiet", is_flag=True, help="Reduce output to errors only.")
def dev_uninstall(quiet: bool) -> None:
    """Stop, disable, and remove the dev sidecar unit (data dirs are left intact)."""
    _systemctl_user("disable", "--now", _DEV_SYSTEMD_UNIT)
    unit_path = _user_unit_dir() / _DEV_SYSTEMD_UNIT
    if unit_path.exists():
        unit_path.unlink()
        if not quiet:
            click.secho(f"[OK] removed {unit_path}", fg="green")
    _systemctl_user("daemon-reload")
    if not quiet:
        click.secho("[OK] dev sidecar uninstalled (config/state/data dirs preserved)", fg="green")


def _dev_control(verb: str) -> None:
    rc, _out, err = _systemctl_user(verb, _DEV_SYSTEMD_UNIT)
    if rc != 0:
        click.secho(f"systemctl --user {verb} {_DEV_SYSTEMD_UNIT} failed: {err}", fg="red")
        sys.exit(rc or 1)
    click.secho(f"[OK] dev sidecar {verb}", fg="green")


@dev.command("up")
def dev_up() -> None:
    """Start the dev sidecar."""
    _dev_control("start")


@dev.command("down")
def dev_down() -> None:
    """Stop the dev sidecar."""
    _dev_control("stop")


@dev.command("restart")
def dev_restart() -> None:
    """Restart the dev sidecar (pick up dev-clone source edits)."""
    _dev_control("restart")


@dev.command("status")
def dev_status() -> None:
    """Show the dev sidecar unit status."""
    rc, out, err = _systemctl_user("status", _DEV_SYSTEMD_UNIT)
    click.echo(out or err)
    sys.exit(0 if rc in (0, 3) else rc)


@dev.command("logs")
@click.option("-f", "--follow", is_flag=True, help="Follow the journal.")
@click.option("-n", "--lines", default=200, help="Number of recent lines.")
def dev_logs(follow: bool, lines: int) -> None:
    """Tail the dev sidecar journal."""
    cmd = ["journalctl", "--user", "-u", _DEV_SYSTEMD_UNIT, "-n", str(lines)]
    if follow:
        cmd.append("-f")
    import subprocess

    subprocess.run(cmd, check=False)  # noqa: S603
