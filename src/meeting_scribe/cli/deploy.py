"""``meeting-scribe deploy-local`` - stage the current dev commit on the sidecar,
then publish it to prod /data, end to end.

This codifies the previously hand-driven sidecar git sync (a ``git bundle`` +
``git merge --ff-only`` into ``/data/repos/meetingscribe-dev``) that the bash
guard now blocks: code reaches /data only through this sanctioned verb, never
ad-hoc git. The flow:

  1. bundle the source commit clone's ``dev`` HEAD into /tmp (world-readable so
     the service user can read it),
  2. fast-forward the dev sidecar to that commit and restart it (:8080),
  3. publish to prod /data via ``MEETING_SCRIBE_SEED_LOCAL=1 ./bootstrap.sh``
     (the SEED_LOCAL staging gate now passes because the sidecar is at the same
     commit), and
  4. restart the prod server (:443) so it picks up the new code.

The /data clones are owned by the appliance service user. Steps that touch them
run as that user: directly when you already are the operator, otherwise via
``sudo -u <user>`` (the same pattern as ``k3s`` kubeconfig install). ``bootstrap``
itself runs under ``sudo`` as it always has.
"""

from __future__ import annotations

import json
import os
import pwd
import subprocess
from pathlib import Path

import click

from meeting_scribe.cli import cli
from meeting_scribe.cli._common import _DEV_SYSTEMD_UNIT, _SYSTEMD_UNIT, PROJECT_ROOT

_PROD_CLONE = Path("/data/repos/meetingscribe")
_SIDECAR_CLONE = Path("/data/repos/meetingscribe-dev")
# `sddc gb10 dev` overlay marker. When present, the editable mise-global tools
# (e.g. the :4443 admin console) run from /data/repos-dev, so they will NOT pick
# up a deploy-local that only updates /data/repos. We surface that loudly rather
# than let a deploy silently miss the running code (the cross-tree drift that
# left the :4443 console on stale auth after a /data/repos deploy).
_DEV_OVERLAY_MARKER = Path("/data/repos-dev/.active.json")


def _current_user() -> str:
    return pwd.getpwuid(os.getuid()).pw_name


def _owner(path: Path) -> str:
    return pwd.getpwuid(path.stat().st_uid).pw_name


def _as_user_argv(
    user: str | None, argv: list[str], *, env_extra: dict[str, str] | None = None
) -> list[str]:
    """Wrap ``argv`` to run as ``user``.

    Same user (or ``user`` is None) -> run as-is. Different user -> prefix with
    ``sudo -u <user> env XDG_RUNTIME_DIR=/run/user/<uid> [extra...]`` so
    ``systemctl --user`` finds the right manager. Pure (no I/O) so it is unit
    testable.
    """
    if not user or user == _current_user():
        if not env_extra:
            return list(argv)
        return ["env", *[f"{k}={v}" for k, v in env_extra.items()], *argv]
    uid = pwd.getpwnam(user).pw_uid
    prefix = ["sudo", "-u", user, "env", f"XDG_RUNTIME_DIR=/run/user/{uid}"]
    if env_extra:
        prefix += [f"{k}={v}" for k, v in env_extra.items()]
    return [*prefix, *argv]


def _run(
    argv: list[str], *, cwd: Path | None = None, check: bool = True
) -> subprocess.CompletedProcess:
    return subprocess.run(  # noqa: S603
        argv, cwd=str(cwd) if cwd else None, text=True, capture_output=True, check=check
    )


def _warn_if_dev_overlay_active() -> None:
    """Warn if the ``sddc gb10 dev`` overlay shadows the /data/repos we just deployed.

    deploy-local publishes to ``/data/repos``. While the overlay is active the
    editable mise-global tools (the :4443 admin console, CLI wrappers) are
    repointed to ``/data/repos-dev``, so they keep running the OLD code until the
    overlay is refreshed or removed. Best-effort + non-fatal: a missing or
    unreadable marker just means no overlay, so we stay silent.
    """
    try:
        raw = _DEV_OVERLAY_MARKER.read_text(encoding="utf-8")
    except OSError:
        return
    try:
        marker = json.loads(raw)
    except json.JSONDecodeError, ValueError:
        marker = {}
    stacks = marker.get("stacks") if isinstance(marker, dict) else None
    when = marker.get("deployed_at", "unknown") if isinstance(marker, dict) else "unknown"
    click.secho(
        f"  [WARN] the `sddc gb10 dev` overlay is ACTIVE (deployed {when}, "
        f"stacks: {', '.join(stacks) if stacks else 'unknown'}).",
        fg="yellow",
    )
    click.secho(
        "         Editable mise-global tools (e.g. the :4443 admin console) run from "
        "/data/repos-dev, NOT the /data/repos this deploy just updated, so they keep the "
        "OLD code. Exit the overlay with `sddc gb10 dev restore`, or refresh it with "
        "`sddc gb10 dev deploy`.",
        fg="yellow",
    )


def _git_head(repo: Path, *, user: str | None = None) -> str:
    argv = _as_user_argv(user, ["git", "-C", str(repo), "rev-parse", "HEAD"])
    return _run(argv).stdout.strip()


def _validate_source(source: Path) -> None:
    if source.resolve() in {_PROD_CLONE.resolve(), _SIDECAR_CLONE.resolve()}:
        raise click.ClickException(
            f"--source must be a separate commit clone, not {source} (a deployed /data clone)."
        )
    if not (source / "src" / "meeting_scribe").is_dir():
        raise click.ClickException(
            f"--source {source} does not look like a meeting-scribe checkout."
        )
    if not (source / "bootstrap.sh").is_file():
        raise click.ClickException(f"--source {source} has no bootstrap.sh.")
    # Must have a local `dev` ref to publish.
    rc = _run(["git", "-C", str(source), "rev-parse", "--verify", "dev"], check=False).returncode
    if rc != 0:
        raise click.ClickException(f"--source {source} has no local `dev` branch to publish.")


@cli.command("deploy-local")
@click.option("--source", default=None, help="Commit clone to publish (default: this checkout).")
@click.option(
    "--skip-prod", is_flag=True, help="Stage + restart the sidecar only; do not touch prod /data."
)
@click.option(
    "--skip-sidecar",
    is_flag=True,
    help="Publish to prod only; do not touch the sidecar (gate will require it is already current).",
)
def deploy_local(source: str | None, skip_prod: bool, skip_sidecar: bool) -> None:
    """Stage the current dev commit on the sidecar, then publish it to prod."""
    src = Path(source).expanduser().resolve() if source else PROJECT_ROOT.resolve()
    _validate_source(src)
    target = _run(["git", "-C", str(src), "rev-parse", "dev"]).stdout.strip()
    short = target[:9]
    click.secho(f"deploy-local: publishing {src} @ dev={short}", fg="cyan")

    if not skip_sidecar:
        if not _SIDECAR_CLONE.is_dir():
            raise click.ClickException(
                f"no dev sidecar at {_SIDECAR_CLONE}; run `meeting-scribe dev install` first."
            )
        svc = _owner(_SIDECAR_CLONE)
        bundle = Path(f"/tmp/ms-deploy-{short}.bundle")  # noqa: S108
        # Bundle as the current user (reads the source clone), world-readable so
        # the service user can fetch from it.
        _run(["git", "-C", str(src), "bundle", "create", str(bundle), "dev"])
        bundle.chmod(0o644)
        click.echo(f"  bundled dev -> {bundle}")
        # Fast-forward the sidecar to the bundled dev, as the sidecar owner.
        _run(_as_user_argv(svc, ["git", "-C", str(_SIDECAR_CLONE), "fetch", str(bundle), "dev"]))
        ff = _run(
            _as_user_argv(
                svc, ["git", "-C", str(_SIDECAR_CLONE), "merge", "--ff-only", "FETCH_HEAD"]
            ),
            check=False,
        )
        if ff.returncode != 0:
            raise click.ClickException(
                f"sidecar fast-forward failed (diverged?): {ff.stderr.strip()}\n"
                f"Resolve {_SIDECAR_CLONE} manually or reinstall the sidecar."
            )
        got = _git_head(_SIDECAR_CLONE, user=svc)
        if got != target:
            raise click.ClickException(f"sidecar HEAD {got[:9]} != target {short} after merge.")
        click.secho(f"  [OK] sidecar fast-forwarded to {short}", fg="green")
        # Restart the sidecar (clear any start-rate-limit first).
        _run(
            _as_user_argv(svc, ["systemctl", "--user", "reset-failed", _DEV_SYSTEMD_UNIT]),
            check=False,
        )
        r = _run(
            _as_user_argv(svc, ["systemctl", "--user", "restart", _DEV_SYSTEMD_UNIT]), check=False
        )
        if r.returncode != 0:
            raise click.ClickException(
                f"sidecar restart failed: {r.stderr.strip()}\n"
                "If this is a TLS cert SAN error, regen with: "
                f"mise -C {_SIDECAR_CLONE} exec -- meeting-scribe dev install --repo {_SIDECAR_CLONE}"
            )
        click.secho("  [OK] sidecar restarted (:8080)", fg="green")

    if skip_prod:
        click.secho(f"deploy-local: sidecar at {short}; prod skipped.", fg="cyan")
        return

    # Publish to prod /data. bootstrap runs under sudo (root) and seeds /data
    # from the source clone; the SEED_LOCAL staging gate passes because the
    # sidecar is now at this commit. NO_PROVISION keeps it to a code reseed.
    click.secho("  publishing to prod /data (SEED_LOCAL bootstrap)...", fg="cyan")
    bs = _run(
        [
            "sudo",
            "env",
            "MEETING_SCRIBE_SEED_LOCAL=1",
            "MEETING_SCRIBE_NO_PROVISION=1",
            "./bootstrap.sh",
        ],
        cwd=src,
        check=False,
    )
    if bs.returncode != 0:
        raise click.ClickException(
            f"prod SEED_LOCAL bootstrap failed (rc={bs.returncode}). Tail:\n"
            + "\n".join((bs.stdout + bs.stderr).splitlines()[-15:])
        )
    prod_head = _git_head(_PROD_CLONE, user=_owner(_PROD_CLONE))
    if prod_head != target:
        click.secho(
            f"  [WARN] prod HEAD {prod_head[:9]} != target {short} after bootstrap.", fg="yellow"
        )
    # NO_PROVISION does not restart the server; do it so prod picks up new code.
    prod_svc = _owner(_PROD_CLONE)
    r = _run(
        _as_user_argv(prod_svc, ["systemctl", "--user", "restart", _SYSTEMD_UNIT]), check=False
    )
    if r.returncode != 0:
        raise click.ClickException(f"prod server restart failed: {r.stderr.strip()}")
    click.secho(f"  [OK] prod reseeded to {short} + server restarted (:443)", fg="green")
    _warn_if_dev_overlay_active()
    click.secho(f"deploy-local: DONE. sidecar + prod at {short}.", fg="green")


if __name__ == "__main__":  # pragma: no cover
    deploy_local()
