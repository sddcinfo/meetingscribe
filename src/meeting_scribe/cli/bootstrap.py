"""meeting-scribe bootstrap - the operator-context runner (clone + venvs → provision).

This is the hand-off target of the thin ``bootstrap.sh`` stub, invoked as::

    sudo -u delladmin /opt/meeting-scribe-bootstrap/.venv/bin/python3 \\
        -m meeting_scribe bootstrap [--offline] [--enable-diarization]

It runs AS the ``delladmin`` operator and does only what must happen in the
operator's own account before a working operator console exists:

  1. clone the public repos into ``<repo_root>/<name>`` (``/data/repos`` by
     default), versionless: each is cloned/refreshed to the latest ``origin/main``
     (wipe-and-replace, never ``git pull``, never a tag) and identity-gated so a
     foreign ``/data`` path is never clobbered,
  2. build the host venvs, ordered (meetingscribe first, then autosre, so the
     autosre console exists before provision calls ``autosre start``); the
     full sddc stack (sddc-cli, autoswe) installs too so ``sddc``/``autoswe`` land
     on PATH for the operator,
  3. ``os.execv`` the operator console ``meeting-scribe provision …`` - from that
     point ``PROJECT_ROOT`` is the operator checkout and provision owns the rest.

Repo tiers: the **demo pair** (meetingscribe, autosre) and the **gates**
(sddc-cli, provisioning) MUST succeed - the demo + ``sddc gb10 serve`` depend on
them. **autoswe** is best-effort (installed idle, off the demo path).

It is DELIBERATELY NOT wrapped in ``@operator_command``: it already runs as the
operator, and its whole job is to *build* the console that ``@operator_command``
would otherwise re-exec into (which doesn't exist yet on a fresh box). The staged
venv at ``/opt/meeting-scribe-bootstrap`` stays in place as the recovery entry.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import click

from meeting_scribe import paths
from meeting_scribe.cli import cli
from meeting_scribe.k3s.git_sync import (
    clone_or_refresh,
    public_repo_url,
    set_origin_to_public,
)

# Clone order matters: meetingscribe owns the provision/k3s lifecycle and is
# os.execv'd at the end; autosre must exist before provision's autosre cutover.
_DEMO_REPOS = ("meetingscribe", "autosre")
# Gates: the demo + `sddc gb10 serve` need these, so a failure aborts bootstrap.
# sddc-cli builds a venv + `sddc` shim; provisioning is asset-only (no venv).
_SDDC_REPO = "sddc-cli"
_PROVISIONING_REPO = "provisioning"
# Best-effort: installed idle, off the demo path. Gets a venv + `autoswe` shim
# + idle systemd units.
_AUTOSWE_REPO = "autoswe"

# Local-source override for "refresh REBUILD so WE can test it locally": when the
# stub stages the dev checkouts to a world-readable dir and exports this, we clone
# the operator repos from there instead of the public release. Each repo seeds
# from ``<seed>/<name>`` if that's a git repo; otherwise it falls back to public.
_SEED_DIR_ENV = "MEETING_SCRIBE_SEED_DIR"


def _run(argv: list[str], *, cwd: Path | None = None, timeout: int = 1200) -> None:
    click.echo(f"  $ {' '.join(argv)}")
    r = subprocess.run(argv, cwd=str(cwd) if cwd else None, timeout=timeout, check=False)  # noqa: S603
    if r.returncode != 0:
        raise click.ClickException(f"`{' '.join(argv[:3])} …` failed (exit {r.returncode})")


def _seed_source(name: str) -> Path | None:
    """A local git checkout to clone ``name`` from, or None for the public release."""
    seed = os.environ.get(_SEED_DIR_ENV)
    if not seed:
        return None
    candidate = Path(seed) / name
    return candidate if (candidate / ".git").exists() else None


def _clone_or_sync(name: str, dest: Path) -> None:
    """Ensure ``dest`` is ``name`` at latest (local seed if set, else public main).

    Public path is versionless + identity-safe (``clone_or_refresh``: clone, or
    fetch + hard-reset to ``origin/main``, refusing to clobber foreign content).
    A local-seed source clones the dev checkout verbatim so the operator runs the
    EXACT code under test - the local-rebuild path.
    """
    seed = _seed_source(name)
    if seed is not None:
        if (dest / ".git").exists():
            # Redeploy onto an already-provisioned box: hard-refresh the
            # existing checkout to the seed's HEAD. Previously this branch left
            # ``dest`` as-is and only the venv was rebuilt, so a local-seed
            # redeploy silently shipped the STALE prior code (the 2026-06-17
            # ":443 kept running old code after a green redeploy" trap). The
            # whole point of the local-seed path is to run the EXACT code under
            # test, so a redeploy MUST move the checkout, not skip it.
            click.secho(f"  {name}: refresh {dest} from local seed {seed}", fg="cyan")
            _sync_from_seed(name, dest, seed)
            return
        click.secho(f"  {name}: SEED from local checkout {seed} (local rebuild)", fg="cyan")
        dest.parent.mkdir(parents=True, exist_ok=True)
        _run(["git", "clone", str(seed), str(dest)])
        return
    click.echo(f"  {name}: clone/refresh to latest origin/main ({public_repo_url(name)})")
    clone_or_refresh(name, dest)


def _sync_from_seed(name: str, dest: Path, seed: Path) -> None:
    """Hard-refresh OUR existing clone ``dest`` to the local seed's HEAD.

    Fetch the seed's checked-out commit by PATH (not via ``origin`` - a
    seed-cloned ``dest`` may point ``origin`` at the seed dir) and reset onto it,
    preserving the seed's branch name. Then normalise ``origin`` back to the
    public repo so a later public ``meeting-scribe upgrade`` still resolves.
    """
    branch = (
        subprocess.run(  # noqa: S603
            ["git", "-C", str(seed), "rev-parse", "--abbrev-ref", "HEAD"],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        or "HEAD"
    )
    _run(["git", "-C", str(dest), "fetch", "--no-tags", str(seed), branch])
    if branch == "HEAD":
        _run(["git", "-C", str(dest), "reset", "--hard", "FETCH_HEAD"])
    else:
        _run(["git", "-C", str(dest), "checkout", "-B", branch, "FETCH_HEAD"])
    set_origin_to_public(dest, name)


def _venv_interpreter_ok(venv: Path) -> bool:
    """True if the venv's interpreter still resolves and executes.

    A venv built against an interpreter that was later removed or re-pinned
    leaves a dangling ``.venv/bin/python`` (``Path.exists()`` is False for a
    broken symlink). Reusing such a venv makes the next ``pip`` call fail with a
    confusing ``FileNotFoundError``; we rebuild from scratch instead.
    """
    py = venv / "bin" / "python"
    if not py.exists():
        return False
    try:
        return subprocess.run([str(py), "-c", ""], check=False).returncode == 0  # noqa: S603
    except OSError:
        # Not executable / vanished mid-check / exec failure: treat as unusable.
        return False


def _build_venv(name: str, repo: Path) -> None:
    """Create ``repo/.venv`` with the staged interpreter + install the package.

    Lockfile-first (pin every transitive), falling back to a plain editable
    install when the lockfile can't resolve on this arch - the same strategy the
    old shell bootstrap used after the 2026-05-01 aarch64 cusparselt mismatch.
    """
    venv = repo / ".venv"
    if venv.exists() and not _venv_interpreter_ok(venv):
        click.secho(
            f"  {name}: .venv interpreter unusable (stale/dangling) - rebuilding", fg="yellow"
        )
        shutil.rmtree(venv, ignore_errors=True)
    if not venv.exists():
        click.echo(f"  {name}: creating .venv ({sys.executable})")
        _run([sys.executable, "-m", "venv", str(venv)])
    pip = str(venv / "bin" / "pip")
    _run([pip, "install", "--upgrade", "--quiet", "pip"])
    lock = repo / "requirements.lock"
    locked_ok = False
    if lock.exists():
        click.echo(f"  {name}: installing from requirements.lock")
        r = subprocess.run([pip, "install", "--quiet", "-r", str(lock)], timeout=1800, check=False)  # noqa: S603
        if r.returncode == 0:
            _run([pip, "install", "--quiet", "--no-deps", "-e", str(repo)])
            locked_ok = subprocess.run([pip, "check"], check=False).returncode == 0  # noqa: S603
    if not locked_ok:
        click.secho(f"  {name}: lockfile path unavailable - plain editable install", fg="yellow")
        _run([pip, "install", "-e", str(repo)])
    click.secho(f"  {name}: host venv ready at {venv}", fg="green")


def _install_console_shim(console: str, repo: Path) -> None:
    """Symlink ``~/.local/bin/<console>`` to the repo venv's console script.

    meeting-scribe's existing resolvers look for ``sddc`` on PATH / ``~/.local/bin``
    / mise shims; a venv-only console is invisible to them without this shim. The
    venv console carries its own interpreter shebang, so a symlink is sufficient.
    """
    src = repo / ".venv" / "bin" / console
    if not src.exists():
        raise click.ClickException(f"{console} console not built at {src}")
    bindir = Path.home() / ".local" / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    link = bindir / console
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to(src)
    click.secho(f"  {console}: shim → {src}", fg="green")


def _ensure_lifeline() -> None:
    """Stand up the operator lifeline (:4443 console + remote support), best-effort.

    Never fatal: a lifeline hiccup (no internet, sddc shim missing on a staged
    box) must not block the demo bring-up, so EVERY failure mode is caught and
    reported as a warning.
    """
    click.secho("\n[lifeline] :4443 console + remote support (best-effort)", bold=True)
    try:
        _run([str(Path.home() / ".local" / "bin" / "sddc"), "gb10", "ensure-lifeline"], timeout=900)
    except (click.ClickException, subprocess.SubprocessError, OSError) as exc:
        click.secho(f"  lifeline: incomplete ({exc}) - continuing", fg="yellow")


def _install_autoswe(repo: Path) -> None:
    """Best-effort autoswe: venv + ``autoswe`` shim + idle systemd units.

    Off the demo path; a failure here is logged and tolerated so it never blocks
    the meeting-scribe demo bring-up.
    """
    _build_venv(_AUTOSWE_REPO, repo)
    _install_console_shim("autoswe", repo)
    # Render the systemd --user units for the resolved repo root (idle: not
    # enabled/started). Tolerate a missing user bus inside a staged/test env.
    autoswe = Path.home() / ".local" / "bin" / "autoswe"
    r = subprocess.run([str(autoswe), "install-units"], check=False, timeout=120)  # noqa: S603
    if r.returncode != 0:
        click.secho("  autoswe: install-units returned non-zero (units left unwired)", fg="yellow")


def _lock_data_perms(root: Path) -> None:
    """Remove group-write from the deployed code tree.

    The clones are owned by the operator (this command runs as the operator), so
    owner writes - i.e. THIS deploy - still work; only group members lose write.
    That closes the path where a developer account in the operator's group could
    hand-edit /data directly (a developer account sat in the delladmin group; the
    files shipped group-writable, so prod meeting-scribe + sddc-cli were found
    hand-patched in 2026-06, freezing deploys). After this, /data changes only via
    a deploy (this command, under sudo) - never an ad-hoc edit. Best-effort: a
    failure warns, never aborts the bootstrap.
    """
    r = subprocess.run(  # noqa: S603
        ["chmod", "-R", "g-w", str(root)],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,  # noqa: S607
    )
    if r.returncode == 0:
        click.secho(f"  perms: group-write removed under {root} (deploy-only writes)", fg="green")
    else:
        click.secho(f"  perms: chmod g-w {root} failed ({r.stderr.strip()[:120]})", fg="yellow")


@cli.command()
@click.option(
    "--offline", is_flag=True, help="Forward --offline to provision (build+load images locally)."
)
@click.option(
    "--enable-diarization", is_flag=True, help="Forward --enable-diarization to provision."
)
@click.option(
    "--no-provision",
    is_flag=True,
    help="Clone + build venvs only; don't exec provision (testing / staged install).",
)
def bootstrap(offline: bool, enable_diarization: bool, no_provision: bool) -> None:
    """Clone the operator's repos + build their venvs, then exec ``provision``.

    Runs as the ``delladmin`` operator (the bootstrap.sh stub invokes it via
    ``sudo -u delladmin``). Clones into ``<repo_root>/<name>`` (``/data/repos``),
    builds the demo + sddc venvs, installs the ``sddc``/``autoswe`` shims, then
    ``os.execv``s the operator's ``meeting-scribe`` console to run ``provision``.
    """
    root = paths.repo_root()
    click.secho(
        f"\n=== meeting-scribe bootstrap (operator={Path.home().name}, repos={root}) ===", bold=True
    )

    # 1+2: demo pair - clone + venv, in order. REQUIRED.
    for name in _DEMO_REPOS:
        click.secho(f"\n[{name}] clone + venv (demo)", bold=True)
        repo = root / name
        _clone_or_sync(name, repo)
        _build_venv(name, repo)
    # autosre's vLLM bring-up (`autosre start`, run during provision and any
    # later re-cutover) is operator-invoked, so give it the same
    # ~/.local/bin console shim as sddc. Without it the operator can only reach
    # `autosre` via its venv path.
    _install_console_shim("autosre", root / "autosre")

    # sddc-cli GATE: clone + venv + `sddc` shim. A failure aborts the bootstrap.
    click.secho(f"\n[{_SDDC_REPO}] clone + venv + shim (gate)", bold=True)
    sddc_repo = root / _SDDC_REPO
    _clone_or_sync(_SDDC_REPO, sddc_repo)
    _build_venv(_SDDC_REPO, sddc_repo)
    _install_console_shim("sddc", sddc_repo)

    # provisioning GATE: asset-only clone (the gb10-provision Helm chart `sddc
    # gb10 serve` consumes). No venv/package. A failure aborts the bootstrap.
    click.secho(f"\n[{_PROVISIONING_REPO}] clone (gate, assets only)", bold=True)
    _clone_or_sync(_PROVISIONING_REPO, root / _PROVISIONING_REPO)

    # Operator lifeline BEST-EFFORT: the :4443 console + cloudflared + the
    # remote-support registration, now that the fresh `sddc` exists. Runs here
    # (not only in `sddc gb10 onboard`) so "re-run bootstrap.sh" is the single
    # customer recovery instruction for remote support: the re-run pulls the
    # latest code above, then this converges registration from any state
    # (`sddc remote bootstrap` is idempotent + preserve-active).
    _ensure_lifeline()

    # autoswe BEST-EFFORT: installed idle, off the demo path.
    click.secho(f"\n[{_AUTOSWE_REPO}] clone + venv + idle units (best-effort)", bold=True)
    try:
        _clone_or_sync(_AUTOSWE_REPO, root / _AUTOSWE_REPO)
        _install_autoswe(root / _AUTOSWE_REPO)
    except click.ClickException as exc:
        click.secho(f"  autoswe: skipped ({exc.message}) - not on the demo path", fg="yellow")

    console = root / "meetingscribe" / ".venv" / "bin" / "meeting-scribe"
    if not console.exists():
        raise click.ClickException(
            f"operator console not built at {console} - venv install must have failed."
        )

    _lock_data_perms(root)

    if no_provision:
        click.secho(
            f"\n✓ bootstrap (clones + venvs + shims) complete. Run provision with:\n  {console} provision",
            fg="green",
            bold=True,
        )
        return

    # 3: hand off to the operator console for the rest of the bring-up.
    argv = [str(console), "provision"]
    if offline:
        argv.append("--offline")
    if enable_diarization:
        argv.append("--enable-diarization")
    click.secho(f"\n→ exec {' '.join(argv)}", bold=True)
    os.execv(str(console), argv)  # replaces this process; never returns  # noqa: S606
