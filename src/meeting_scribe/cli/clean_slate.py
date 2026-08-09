"""meeting-scribe clean-slate - tear the appliance down to a TRUE clean slate.

Returns the box to the local equivalent of a freshly-imaged GB10 so the next
``bootstrap`` + ``provision`` rebuilds and re-downloads from NOTHING (no cached
artifacts). By DEFAULT it removes:

* the host meeting-scribe service (stop + uninstall),
* both helm releases (meeting-scribe + autosre),
* k3s itself via ``k3s-uninstall.sh`` (containerd + ALL images),
* the operator's repo clones entirely (re-clone on bootstrap),
* ``/var/lib/meeting-scribe``, ``/etc/meeting-scribe``, and the repo ``.env``,
* the model weights at ``/data/huggingface`` (10 Gbit makes re-download cheap).

It NEVER touches the operator's own account. Scope a partial reset with
``--keep-k3s`` / ``--keep-clones`` / ``--keep-models``; ``--remove-operator``
also ``userdel``s the operator account for the fullest reset.

Destructive; requires ``--yes`` (or an interactive confirmation).
"""

from __future__ import annotations

import getpass
import shutil
import subprocess
from pathlib import Path

import click

from meeting_scribe import paths
from meeting_scribe.cli import cli

# Custom image names (sans registry/tag) to purge from containerd so a rebuild
# is forced. Base/upstream images (vllm, browserless, filebrowser) are left.
_CUSTOM_IMAGE_NAMES = (
    "pyannote-diarize",
    "scribe-tts",
    "scribe-vllm-asr",
    "autosre-proxy",
    "autosre-codex-proxy",
)
_HF_CACHE = paths.hf_cache_dir()
_STATE_DIRS = (Path("/var/lib/meeting-scribe"), Path("/etc/meeting-scribe"))


def _is_ours_clone(clone: Path, name: str) -> bool:
    """True iff ``clone``'s git origin is the public ``sddcinfo/<name>`` repo.

    Gate for destructive removal: foreign content sitting at our target path
    (the box may host unrelated work under /data) must never be wiped.
    """
    from meeting_scribe.k3s import git_sync

    try:
        git_sync.assert_is_ours(clone, name)
        return True
    except Exception:
        return False


def _run(argv: list[str], *, sudo: bool = False) -> subprocess.CompletedProcess[str]:
    if sudo:
        argv = ["sudo", *argv]
    click.echo(f"  $ {' '.join(argv)}")
    return subprocess.run(argv, capture_output=True, text=True, check=False, timeout=300)  # noqa: S603


def _helm_uninstall(release: str, namespace: str) -> None:
    helm = shutil.which("helm")
    if not helm:
        click.secho("  helm not found - skipping release uninstall.", fg="yellow")
        return
    _run([helm, "uninstall", release, "-n", namespace, "--ignore-not-found", "--wait"])


def _purge_images() -> None:
    listing = _run(["k3s", "ctr", "images", "list", "-q"], sudo=True)
    refs = [r for r in listing.stdout.split() if any(name in r for name in _CUSTOM_IMAGE_NAMES)]
    if not refs:
        click.echo("  (no custom images in containerd)")
        return
    for ref in refs:
        _run(["k3s", "ctr", "images", "rm", ref], sudo=True)
    click.echo(f"  removed {len(refs)} custom image ref(s) - next deploy rebuilds/pulls them.")


@cli.command(name="clean-slate")
@click.option(
    "--operator",
    default="delladmin",
    show_default=True,
    help="Operator account whose clones/venvs to wipe.",
)
@click.option("--yes", is_flag=True, help="Proceed without the interactive confirmation.")
@click.option(
    "--keep-k3s", is_flag=True, help="Keep k3s installed; only purge custom images + releases."
)
@click.option(
    "--keep-clones",
    is_flag=True,
    help="Keep the operator's repo clones; wipe only their .venv dirs.",
)
@click.option(
    "--keep-models",
    is_flag=True,
    help="Keep /data/huggingface model weights (skip the re-download).",
)
@click.option(
    "--remove-operator", is_flag=True, help="Also userdel -r the operator account (fullest reset)."
)
def clean_slate(
    operator: str,
    yes: bool,
    keep_k3s: bool,
    keep_clones: bool,
    keep_models: bool,
    remove_operator: bool,
) -> None:
    """Tear the appliance down to a TRUE clean slate for a from-scratch test.

    By DEFAULT wipes everything that isn't the OS or the operator's own
    account: the host service, both helm releases, k3s itself (containerd + all
    images), the operator's repo clones, the state dirs + .env, AND the model
    weights - so the next bootstrap + provision rebuilds and re-downloads from
    nothing (10 Gbit makes that cheap). Use --keep-* to scope a partial reset.
    NEVER touches the current operator's own account.
    """
    if operator == getpass.getuser():
        raise click.ClickException(
            f"refusing to clean-slate the current operator account ({operator})."
        )

    plan = [
        "stop + uninstall the host meeting-scribe service",
        "helm uninstall meeting-scribe + autosre",
    ]
    plan.append(
        "purge custom images from containerd"
        if keep_k3s
        else "run k3s-uninstall.sh (k3s + ALL images)"
    )
    plan.append(
        f"delete {operator}'s repo-clone .venv dirs"
        if keep_clones
        else f"delete {operator}'s repo clones entirely"
    )
    plan.append(f"delete {', '.join(str(p) for p in _STATE_DIRS)} + repo .env")
    plan.append(
        f"KEEP model weights at {_HF_CACHE}"
        if keep_models
        else f"delete model weights at {_HF_CACHE} (re-download)"
    )
    if remove_operator:
        plan.append(f"userdel -r {operator} (account + home)")

    click.secho("\n=== meeting-scribe clean-slate (TRUE clean slate) ===", bold=True, fg="red")
    for p in plan:
        click.echo(f"  • {p}")
    click.echo(f"  operator: {operator}   |   current user: {getpass.getuser()}")
    if not yes and not click.confirm("\nProceed with this destructive teardown?", default=False):
        raise click.ClickException("aborted.")

    # 1. Host service.
    click.secho("\n[1] Host meeting-scribe service", bold=True)
    ms = shutil.which("meeting-scribe")
    if ms:
        _run(["systemctl", "--user", "stop", "meeting-scribe.service"])
        _run([ms, "uninstall-service"])
    else:
        click.secho("  meeting-scribe console not found - skipping.", fg="yellow")

    # 1b. Standalone sddc admin console (:4443). Its units live in the
    # operator's user manager and its unit FILES under the operator's home,
    # so wiping /data/repos alone leaves a unit pointing at a deleted venv
    # that resurrects (and squats :4443 against the net daemon) the moment a
    # reinstalled venv reappears - the 2026-07-02 R2R box hit exactly this.
    # Best-effort stop via the operator's manager, then unconditional
    # unit-file removal so nothing can come back at boot.
    click.secho("\n[1b] Standalone admin console units", bold=True)
    import pwd

    try:
        pw = pwd.getpwnam(operator)
    except KeyError:
        pw = None
        click.secho(f"  operator {operator} not found - skipping console units.", fg="yellow")
    if pw is not None:
        console_units = (
            "sddc-gb10-admin-watchdog.timer",
            "sddc-gb10-admin-watchdog.service",
            "sddc-gb10-admin.service",
        )
        for unit in console_units:
            _run(
                [
                    "sudo",
                    "-u",
                    operator,
                    "env",
                    f"XDG_RUNTIME_DIR=/run/user/{pw.pw_uid}",
                    "systemctl",
                    "--user",
                    "disable",
                    "--now",
                    unit,
                ]
            )
        unit_dir = Path(pw.pw_dir) / ".config" / "systemd" / "user"
        removed = 0
        for unit_file in sorted(unit_dir.glob("sddc-gb10-admin*")):
            _run(["rm", "-f", str(unit_file)], sudo=True)
            removed += 1
        click.echo(f"  removed {removed} console unit file(s).")

    # 2. Helm releases.
    click.secho("\n[2] Helm releases", bold=True)
    _helm_uninstall("meeting-scribe", "meeting-scribe")
    _helm_uninstall("autosre", "autosre")

    # 3. Cluster / images.
    if keep_k3s:
        click.secho("\n[3] Custom container images (keeping k3s)", bold=True)
        _purge_images()
    else:
        click.secho("\n[3] k3s-uninstall.sh (k3s + containerd + all images)", bold=True)
        uninstall = Path("/usr/local/bin/k3s-uninstall.sh")
        if uninstall.exists():
            _run([str(uninstall)], sudo=True)
        else:
            click.secho("  k3s-uninstall.sh not present - skipping.", fg="yellow")

    # 4. Operator clones / venvs (under repo_root(), identity-gated).
    click.secho("\n[4] Operator repo clones/venvs", bold=True)
    root = paths.repo_root()
    ours_by_repo: dict[str, bool] = {}
    for repo in ("meetingscribe", "autosre", "sddc-cli", "autoswe", "provisioning"):
        clone = root / repo
        if not clone.exists():
            continue
        # Never delete a path that is not ours (the box may host unrelated work
        # under /data). Fail CLOSED: a non-git directory at this path (partial
        # clone, corrupted .git, operator scratch dir) must refuse too - the
        # old ``(clone / ".git").exists() and`` precondition short-circuited
        # the ownership check for exactly that case and rm -rf'd it.
        if not _is_ours_clone(clone, repo):
            click.secho(f"  {repo}: {clone} is not our clone - leaving untouched.", fg="yellow")
            continue
        ours_by_repo[repo] = True
        target = clone / ".venv" if keep_clones else clone
        if target.exists():
            _run(["rm", "-rf", str(target)], sudo=True)

    # 5. State dirs + .env.
    click.secho("\n[5] State dirs + .env", bold=True)
    for d in _STATE_DIRS:
        if d.exists():
            _run(["rm", "-rf", str(d)], sudo=True)
    # The .env lives INSIDE the meetingscribe checkout, so it inherits the
    # identity gate from step 4: a foreign directory step 4 just refused
    # to wipe must keep its .env too.
    env = root / "meetingscribe" / ".env"
    if env.exists() and ours_by_repo.get("meetingscribe"):
        _run(["rm", "-f", str(env)], sudo=True)

    # 6. Model weights.
    if keep_models:
        click.secho(f"\n[6] Keeping model weights at {_HF_CACHE}", bold=True)
    else:
        click.secho("\n[6] Model weights", bold=True)
        if _HF_CACHE.exists():
            _run(["rm", "-rf", str(_HF_CACHE)], sudo=True)

    # 7. Operator account (opt-in - fullest reset).
    if remove_operator:
        click.secho(f"\n[7] Remove operator account {operator}", bold=True)
        _run(["pkill", "-u", operator], sudo=True)  # best-effort; ok if no procs
        _run(["loginctl", "disable-linger", operator], sudo=True)
        r = _run(["userdel", "-r", operator], sudo=True)
        if r.returncode != 0:
            click.secho(
                f"  userdel {operator} returned {r.returncode}: {r.stderr.strip()[:160]}",
                fg="yellow",
            )

    click.secho(
        "\n✓ clean-slate complete - re-run bootstrap + `meeting-scribe provision` for a fresh build.",
        fg="green",
        bold=True,
    )
