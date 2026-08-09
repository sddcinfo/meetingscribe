"""meeting-scribe upgrade - self-upgrade the appliance to the latest PUBLIC release.

The ONLY steady-state operation that touches the internet. The appliance is
**versionless**: the public release repos are wipe-and-republished, so their
``main`` HEAD *is* "latest". The box syncs by fetching + hard-resetting to
``origin/main`` (wipe-and-replace, never a ``git pull``, never a tag), then
refreshes the host venvs, helm-upgrades both stacks (pulling the new image tag),
re-runs the cluster cutovers, and validates. Every git mutation is identity-gated
so non-ours ``/data`` content is never clobbered.

Usage:
  meeting-scribe upgrade               # sync → venv → helm → enable → validate
  meeting-scribe upgrade --check       # read-only: is the update path wired? (no changes)
  meeting-scribe upgrade --no-pull     # redeploy current on-disk source (local dev change)
  meeting-scribe upgrade --offline     # build+load images locally instead of pulling
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import click

from meeting_scribe import paths
from meeting_scribe.cli import cli
from meeting_scribe.cli.operator_ctx import operator_command
from meeting_scribe.k3s._core import (
    DEFAULT_DEPLOY_WAIT_TIMEOUT,
    PREPULL_BUDGET_S,
    _env_for_kubeconfig,
    _sudo_if_needed,
)
from meeting_scribe.k3s.git_sync import (
    fetch_main,
    is_dirty,
    origin_url,
    private_refs,
    public_repo_url,
    remote_has_main,
    remote_main_sha,
    sync_to_main,
)

# The DATA-bearing stack - only its checkout carries meetings/ + the durable-root
# stamp, so the rollback-floor + idle guards apply to it specifically.
_DATA_STACK = "meetingscribe"

# (helm release, k8s namespace) pairs rolled together as one transaction.
_RELEASES: tuple[tuple[str, str], ...] = (
    ("meeting-scribe", "meeting-scribe"),
    ("autosre", "autosre"),
)


def _git_head(repo: Path) -> str | None:
    r = subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), "rev-parse", "HEAD"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,  # noqa: S607
    )
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def _helm_revision(release: str, namespace: str) -> int | None:
    """Current deployed revision of a Helm release, or None if not installed."""
    cmd = _sudo_if_needed(
        ["helm", "list", "-n", namespace, "--filter", f"^{release}$", "-o", "json"]
    )
    r = subprocess.run(  # noqa: S603
        cmd, capture_output=True, text=True, env=_env_for_kubeconfig(), check=False, timeout=30
    )
    if r.returncode != 0:
        return None
    try:
        items = json.loads(r.stdout)
        return int(items[0]["revision"]) if items else None
    except json.JSONDecodeError, KeyError, ValueError, IndexError:
        return None


def _snapshot(repos: list[tuple[str, Path]]) -> dict:
    """Capture pre-upgrade state for a clean rollback: git HEADs + helm revisions."""
    return {
        "heads": {name: _git_head(path) for name, path in repos},
        "revs": {rel: _helm_revision(rel, ns) for rel, ns in _RELEASES},
    }


def _rollback(snap: dict, repos: list[tuple[str, Path]], ms: str) -> None:
    """Restore the pre-upgrade state: reset each clone, helm-rollback both releases, re-enable.

    Best-effort - every step runs even if an earlier one fails, so a partial
    upgrade never leaves the box on mixed source/venv/chart versions.
    """
    click.secho("\n=== Rolling back to the pre-upgrade state ===", bold=True, fg="yellow")
    repo_paths = dict(repos)
    for name, sha in snap["heads"].items():
        path = repo_paths.get(name)
        if not (path and sha):
            continue
        # Rollback floor: once the durable-root stamp exists, never reset the
        # DATA stack to a build that predates stamp-awareness - it would resolve
        # the legacy repo-local default and lose sight of the migrated /data.
        if (
            name == _DATA_STACK
            and paths.read_stamp() is not None
            and not _ref_is_stamp_aware(path, sha)
        ):
            click.secho(
                f"  {name}: refusing rollback to {sha[:12]} - predates the durable-storage "
                f"stamp (would strand /data). Leaving code at the current release.",
                fg="yellow",
            )
            continue
        r = subprocess.run(  # noqa: S603
            ["git", "-C", str(path), "reset", "--hard", sha],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
        )
        click.echo(
            f"  {name}: git reset --hard {sha[:12]} ({'ok' if r.returncode == 0 else 'FAILED'})"
        )
        # Reinstall the (now-old) source so the host venv matches the rolled-back code.
        try:
            _refresh_venv(name, path)
        except click.ClickException as e:
            click.secho(f"  {name}: venv rollback reinstall failed: {e}", fg="red")
    for rel, ns in _RELEASES:
        rev = snap["revs"].get(rel)
        if not rev:
            continue
        cmd = _sudo_if_needed(
            ["helm", "rollback", rel, str(rev), "-n", ns, "--wait", "--timeout", "300s"]
        )
        r = subprocess.run(  # noqa: S603
            cmd, capture_output=True, text=True, env=_env_for_kubeconfig(), check=False, timeout=360
        )
        click.echo(
            f"  {rel}: helm rollback → rev {rev} ({'ok' if r.returncode == 0 else 'FAILED'})"
        )
    # Health-gate the pinned backends and restart onto the rolled-back pods
    # (endpoints are static ClusterIP constants; the enables write nothing).
    # `autosre start` replaced the k3s-only-retired `autosre k3s enable`:
    # scale vLLM to 1, wait for the rollout, warm it.
    autosre = _console("autosre")
    if autosre:
        subprocess.run([autosre, "start"], check=False)  # noqa: S603
    subprocess.run([ms, "k3s", "enable"], check=False)  # noqa: S603
    click.secho("  rollback complete - appliance restored to the pre-upgrade release.", fg="yellow")


# Appliance stacks that carry a Helm chart + host package. Each tuple is
# (hyphen-free repo name, dir-aliases) - the alias covers a legacy ~/auto-sre
# checkout from before the autosre slug migration.
_STACKS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("meetingscribe", ()),
    ("autosre", ("auto-sre",)),
)


def _step(label: str, description: str) -> None:
    click.secho(f"\n[{label}] {description}", bold=True)


def _repo_path(name: str, dir_aliases: tuple[str, ...] = ()) -> Path | None:
    """Resolve a repo checkout on the appliance (/data/repos, ~/<name>, monorepo, /opt)."""
    for n in (name, *dir_aliases):
        for cand in (
            paths.repo_root() / n,
            Path.home() / n,
            Path.home() / "sddcinfo" / "repos" / n,
            Path(f"/opt/{n}"),
        ):
            if (cand / ".git").exists():
                return cand
    return None


def _console(name: str) -> str | None:
    """Resolve a CLI console on PATH, falling back to the repo venv binary."""
    found = shutil.which(name)
    if found:
        return found
    repo = name if name != "meeting-scribe" else "meetingscribe"
    for base in (paths.repo_root(), Path.home()):
        venv_bin = base / repo / ".venv" / "bin" / name
        if venv_bin.exists():
            return str(venv_bin)
    return None


def _sync_to_release(name: str, path: Path) -> str:
    """Fetch + hard-reset the clone to the latest ``origin/main`` (versionless).

    The public repos are wipe-and-republished, so ``main`` HEAD is "latest" and a
    fast-forward pull can never work; reset is the only thing that survives the
    model. Identity-gated (refuses a foreign clone) and refuses a dirty tree so
    local edits are never clobbered silently. Returns the new HEAD sha.
    """
    click.echo(f"  {name}: fetch + reset --hard to latest origin/main ...")
    changed = sync_to_main(path, name)
    sha = _git_head(path) or "?"
    if changed:
        click.secho(f"  {name}: updated to {sha[:12]}", fg="green")
    else:
        click.secho(f"  {name}: already at latest ({sha[:12]})", fg="green")
    return sha


def _ref_is_stamp_aware(path: Path, ref: str) -> bool:
    """True if ``ref``'s tree contains the durable-root stamp capability marker.

    Used by the rollback floor: a build whose ``paths.py`` lacks the marker
    cannot read the stamp and would strand the migrated ``/data``.
    """
    r = subprocess.run(  # noqa: S603
        ["git", "-C", str(path), "show", f"{ref}:src/meeting_scribe/paths.py"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    return r.returncode == 0 and paths.DATA_ROOT_STAMP_CAPABILITY in r.stdout


def _assert_target_above_floor(name: str, path: Path) -> None:
    """Refuse syncing the DATA stack to an ``origin/main`` that lacks stamp
    awareness once a durable-root stamp exists (it would strand ``/data``).

    Versionless equivalent of the old release-tag floor: we only ever move
    forward to ``origin/main`` HEAD, so the single check that matters is whether
    that HEAD's ``paths.py`` carries the stamp-capability marker. The fetch
    updates the tracking ref only (no working-tree reset), so it is safe to run
    before the mutation guards.
    """
    if name != _DATA_STACK or paths.read_stamp() is None:
        return
    fetch_main(path)
    if not _ref_is_stamp_aware(path, "origin/main"):
        raise click.ClickException(
            f"{name}: the latest origin/main predates the durable-storage stamp and would "
            f"strand the migrated /data - refusing.\n"
            f"  (stamp capability marker: {paths.DATA_ROOT_STAMP_CAPABILITY})"
        )


def _assert_idle() -> None:
    """Refuse to upgrade (→ restart/migrate) while in-flight work is recording or
    finalizing - checks the live active-meeting marker + durable on-disk markers."""
    from meeting_scribe.server_support import storage_migration
    from meeting_scribe.server_support.active_meeting import _get_interrupted_meeting

    reasons: list[str] = []
    active = _get_interrupted_meeting()
    if active:
        reasons.append(f"a meeting is currently active/recording: {active}")
    reasons.extend(storage_migration.scan_busy())
    if reasons:
        joined = "\n".join(f"  - {r}" for r in reasons)
        raise click.ClickException(
            "appliance is busy - refusing to upgrade (would interrupt in-flight work):\n"
            f"{joined}\n  Wait for it to finish, then retry."
        )


def _provision_durable_dirs() -> None:
    """Best-effort: provision the durable DATA root (privileged) so the post-reset
    boot's self-heal can migrate into it. If it can't (no sudo), the startup
    resolver falls back to legacy and the preflight surfaces remediation."""
    import getpass

    from meeting_scribe.cli import host_setup

    try:
        host_setup.ensure_data_root(getpass.getuser())
    except Exception as exc:
        click.secho(f"  WARN: durable-dir provisioning skipped: {exc}", fg="yellow")


def _assert_durable_outside_repo() -> None:
    """Hard gate for the wipe path: refuse unless ALL durable DATA/CONFIG resolves
    OUTSIDE the code tree (and a migration stamp proves DATA was relocated)."""
    problems: list[str] = []
    if paths.read_stamp() is None:
        problems.append(
            "no durable-root stamp - DATA has not been relocated off the code tree yet "
            "(run a normal `meeting-scribe upgrade` first)"
        )
    candidates = (
        ("meetings", paths.meetings_dir()),
        ("diagnostics", paths.diagnostics_dir()),
        ("hf-cache", paths.hf_cache_dir()),
        ("config", paths.stamp_file().parent),
    )
    for label, p in candidates:
        if paths.is_inside_project_root(p):
            problems.append(f"{label} resolves INSIDE the code tree ({p})")
    if problems:
        joined = "\n".join(f"  - {x}" for x in problems)
        raise click.ClickException(
            f"refusing to wipe CODE - DATA/CONFIG is not fully separated from it:\n{joined}"
        )


def _git_clean(name: str, path: Path) -> None:
    """Remove ALL untracked CODE cruft (incl. .venv). Safe only after
    :func:`_assert_durable_outside_repo` proves DATA lives outside the tree."""
    click.echo(f"  {name}: git clean -fdx (removing all untracked CODE) ...")
    r = subprocess.run(  # noqa: S603
        ["git", "-C", str(path), "clean", "-fdx"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,  # noqa: S607
    )
    if r.returncode != 0:
        raise click.ClickException(f"{name}: git clean failed: {r.stderr.strip()[:200]}")


def _bootstrap_venv(name: str, path: Path) -> None:
    """Rebuild the repo's .venv from scratch (it was just removed by git clean)."""
    boot = path / "bootstrap.sh"
    if not boot.exists():
        raise click.ClickException(f"{name}: no bootstrap.sh at {path} - cannot rebuild .venv")
    click.echo(f"  {name}: rebuilding .venv via bootstrap.sh ...")
    r = subprocess.run(["bash", str(boot)], cwd=str(path), timeout=1800, check=False)  # noqa: S603, S607
    if r.returncode != 0:
        raise click.ClickException(f"{name}: bootstrap.sh failed (exit {r.returncode})")


def _refresh_venv(name: str, repo: Path) -> None:
    """Reinstall the released package into the repo's host .venv.

    A git reset updates the chart + source tree but NOT the wheel-installed host
    Python. Reinstall so host code matches the synced release; deps refresh from
    the lockfile when present.
    """
    venv = repo / ".venv"
    pip = venv / "bin" / "pip"
    if not pip.exists():
        click.secho(f"  {name}: no .venv at {venv} - skipping host-package refresh.", fg="yellow")
        return
    lock = repo / "requirements.lock"
    if lock.exists():
        click.echo(f"  {name}: pip install -r requirements.lock ...")
        r = subprocess.run([str(pip), "install", "-r", str(lock)], timeout=900, check=False)  # noqa: S603
        if r.returncode != 0:
            raise click.ClickException(f"{name}: lockfile dep install failed")
    click.echo(f"  {name}: reinstalling host package from synced source ...")
    no_deps = ["--no-deps"] if lock.exists() else []
    r = subprocess.run(  # noqa: S603
        [str(pip), "install", "--force-reinstall", *no_deps, str(repo)], timeout=600, check=False
    )
    if r.returncode != 0:
        raise click.ClickException(f"{name}: host package reinstall failed")
    click.secho(f"  {name}: host package reinstalled into {venv}", fg="green")


def _run_check() -> None:
    """Read-only preflight: assert the GitHub update path is fully wired."""
    click.secho("\n=== meeting-scribe upgrade --check (read-only preflight) ===", bold=True)
    problems: list[str] = []
    for name, aliases in _STACKS:
        path = _repo_path(name, aliases)
        if path is None:
            problems.append(f"{name}: no checkout found (expected {paths.repo_root() / name}).")
            continue
        want = public_repo_url(name)
        have = origin_url(path)
        if have != want:
            problems.append(f"{name}: origin is {have!r}, expected public {want!r}.")
        leaked = private_refs(path)
        if leaked:
            problems.append(
                f"{name}: non-public refs present (reclone needed): {', '.join(leaked[:5])}"
            )
        if is_dirty(path):
            problems.append(f"{name}: working tree dirty - reset would be refused.")
        reachable, has_main, err = remote_has_main(path)
        if not reachable:
            problems.append(f"{name}: origin unreachable - {err}")
        elif not has_main:
            problems.append(f"{name}: origin advertises no main branch.")
        else:
            local = _git_head(path) or ""
            remote = remote_main_sha(path) or ""
            if local and remote and local == remote:
                status = f"current ({local[:12]})"
            elif remote:
                status = f"update available (local {local[:12]} -> remote {remote[:12]})"
            else:
                status = "main reachable"
            click.secho(
                f"  ✓ {name}: origin={want} ({status}), tree clean, public-only.", fg="green"
            )
    if problems:
        for p in problems:
            click.secho(f"  ✗ {p}", fg="red")
        raise click.ClickException(
            "update path is NOT ready - fix the above before `meeting-scribe upgrade`."
        )
    click.secho(
        "\n✓ update path ready - `meeting-scribe upgrade` can pull from GitHub.",
        fg="green",
        bold=True,
    )


@cli.command()
@click.option(
    "--check",
    "check_only",
    is_flag=True,
    help="Read-only preflight: is the GitHub update path wired? (no changes)",
)
@click.option(
    "--no-pull", is_flag=True, help="Skip the release sync (redeploy the current on-disk source)."
)
@click.option(
    "--offline", is_flag=True, help="Build+load images locally instead of pulling from ghcr."
)
@click.option("--no-validate", is_flag=True, help="Skip the post-upgrade validation gate.")
@click.option(
    "--enable-diarization", is_flag=True, help="Deploy pyannote diarization (requires HF_TOKEN)."
)
@click.option(
    "--wait-timeout",
    default=DEFAULT_DEPLOY_WAIT_TIMEOUT,
    show_default=True,
    type=int,
    help="Helm --wait timeout (seconds).",
)
@operator_command
def upgrade(
    check_only: bool,
    no_pull: bool,
    offline: bool,
    no_validate: bool,
    enable_diarization: bool,
    wait_timeout: int,
) -> None:
    """Self-upgrade to the latest public release (sync → venv → helm → enable → validate).

    \b
    Steps:
      1. sync meetingscribe + autosre to the latest public main HEAD (fetch + reset)
      2. refresh host venvs from the synced source
      3. (--offline) build+load images into containerd
      4. helm upgrade both stacks - chart tag bump rolls pods (online: pulls new tag)
      5. re-run the enables (health-gate the pinned backends + restart hosts)
      6. validate (meeting-scribe validate --customer-flow)
    """
    if check_only:
        _run_check()
        return

    ms = _console("meeting-scribe")
    if not ms:
        raise click.ClickException(
            "meeting-scribe console not found - is the venv built / on PATH?"
        )

    click.secho(
        "\n=== meeting-scribe upgrade (self-upgrade to latest public release) ===", bold=True
    )

    # Resolve checkouts up front - snapshot, sync, and rollback all need them.
    repos: list[tuple[str, Path]] = []
    for name, aliases in _STACKS:
        path = _repo_path(name, aliases)
        if path is None:
            click.secho(f"  WARNING: {name} checkout not found - skipping.", fg="yellow")
            continue
        repos.append((name, path))
    if not repos:
        raise click.ClickException(
            "no repo checkouts found to upgrade (expected under /data/repos)"
        )

    # Pre-mutation guard: prove the target release is reachable + pullable BEFORE
    # we reset/venv/helm anything, so we never half-mutate against a dead remote.
    if not no_pull:
        for name, path in repos:
            reachable, has_main, err = remote_has_main(path)
            if not reachable or not has_main:
                raise click.ClickException(
                    f"{name}: latest origin/main not reachable/pullable ({err or 'no main branch'}) "
                    "- aborting before any change."
                )

    # Durable-storage guards, BEFORE any mutation/reset:
    # - idle gate: never interrupt a live recording / finalize / reprocess;
    # - rollback floor: never downgrade the DATA stack below stamp-awareness.
    _assert_idle()
    if not no_pull:
        for name, path in repos:
            _assert_target_above_floor(name, path)

    # Provision the durable DATA root (privileged) so the post-reset boot's
    # self-heal can migrate into it. Idempotent + best-effort.
    _provision_durable_dirs()

    # Snapshot the pre-upgrade state, then run the upgrade as a transaction:
    # any mid-flight failure rolls source + venvs + both helm releases back.
    snap = _snapshot(repos)
    try:
        _do_upgrade(
            ms,
            repos,
            no_pull=no_pull,
            offline=offline,
            no_validate=no_validate,
            enable_diarization=enable_diarization,
            wait_timeout=wait_timeout,
        )
    except Exception as exc:
        click.secho(f"\n✗ upgrade failed mid-flight: {exc}", fg="red", bold=True)
        _rollback(snap, repos, ms)
        raise

    click.secho(
        "\n✓ upgrade complete - appliance is on the latest public release.", fg="green", bold=True
    )


@cli.command()
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.option(
    "--wait-timeout",
    default=DEFAULT_DEPLOY_WAIT_TIMEOUT,
    show_default=True,
    type=int,
    help="Helm --wait timeout (seconds).",
)
@operator_command
def reinstall(yes: bool, wait_timeout: int) -> None:
    """Wipe the CODE checkout(s) and redeploy the latest release - DATA + CONFIG preserved.

    \b
    The codified "delete all code, redeploy latest, keep data/config" path, and the
    ONLY command allowed to `git clean -fdx` / delete the tree. Refuses unless the
    durable-root stamp is set and meetings/diagnostics/HF-cache/config all resolve
    OUTSIDE the code tree. Sequence: guard → idle → stop → (per repo) reset-to-main
    + git clean -fdx + bootstrap .venv → redeploy (images/helm/cutover/validate).
    """
    ms = _console("meeting-scribe")
    if not ms:
        raise click.ClickException(
            "meeting-scribe console not found - is the venv built / on PATH?"
        )

    click.secho("\n=== meeting-scribe reinstall (wipe CODE, preserve DATA + CONFIG) ===", bold=True)

    _assert_durable_outside_repo()
    _assert_idle()

    repos: list[tuple[str, Path]] = []
    for name, aliases in _STACKS:
        path = _repo_path(name, aliases)
        if path is None:
            click.secho(f"  WARNING: {name} checkout not found - skipping.", fg="yellow")
            continue
        repos.append((name, path))
    if not repos:
        raise click.ClickException("no repo checkouts found to reinstall")

    if not yes:
        click.confirm(
            "This DELETES all CODE (repo working trees + .venvs) and rebuilds from the latest "
            "release. DATA (/data) + CONFIG (~/.config) are preserved. Continue?",
            abort=True,
        )

    _provision_durable_dirs()
    click.echo("  stopping meeting-scribe service ...")
    subprocess.run([ms, "stop"], check=False, timeout=120)  # noqa: S603

    # Everything past the stop runs with the front-end DOWN, and reinstall
    # deliberately has no snapshot to roll back to (the wipe is the point).
    # What we CAN do on any mid-flight failure (sync error before the wipe,
    # venv rebuild, image pull, helm) is try to bring the service back and
    # tell the operator exactly where things stand; a pre-wipe failure
    # restarts cleanly, a post-wipe one may need the re-run anyway.
    try:
        for name, path in repos:
            _step("wipe", f"{name}: reset to latest release + git clean -fdx + rebuild .venv")
            _sync_to_release(name, path)
            _git_clean(name, path)
            _bootstrap_venv(name, path)

        # Redeploy the freshly-rebuilt on-disk source (no_pull: we already synced).
        _do_upgrade(
            ms,
            repos,
            no_pull=True,
            offline=False,
            no_validate=False,
            enable_diarization=False,
            wait_timeout=wait_timeout,
        )
    except Exception as exc:
        click.secho(f"\n✗ reinstall failed mid-flight: {exc}", fg="red", bold=True)
        click.echo("  attempting to restart meeting-scribe so the appliance is not left down ...")
        subprocess.run([ms, "start"], check=False, timeout=120)  # noqa: S603
        raise click.ClickException(
            "reinstall failed mid-flight; a best-effort service restart was attempted "
            "(it may itself fail if the code tree was already wiped). Re-run "
            "'meeting-scribe reinstall' once the underlying error is fixed."
        ) from exc

    click.secho(
        "\n✓ reinstall complete - CODE rebuilt from the latest release; DATA + CONFIG intact.",
        fg="green",
        bold=True,
    )


def _do_upgrade(
    ms: str,
    repos: list[tuple[str, Path]],
    *,
    no_pull: bool,
    offline: bool,
    no_validate: bool,
    enable_diarization: bool,
    wait_timeout: int,
) -> None:
    """Steps 1-6 of the upgrade. Raises on any failure (caller rolls back)."""
    # ── 1: sync source to latest origin/main ─────────────────────────────────
    _step("1/6", "Sync source to latest public main HEAD (fetch + reset --hard)")
    if no_pull:
        click.secho("  --no-pull: redeploying current on-disk source.", fg="yellow")
    else:
        for name, path in repos:
            _sync_to_release(name, path)

    # ── 2: refresh host venvs ────────────────────────────────────────────────
    _step("2/6", "Refresh host venvs from synced source")
    if no_pull:
        click.secho("  --no-pull: leaving host venvs as-is.", fg="yellow")
    else:
        for name, path in repos:
            _refresh_venv(name, path)

    # ── 3: image staging (offline build+load, or online pre-pull) ────────────
    # Pre-pull the new image tags into containerd BEFORE the bounded helm --wait
    # in step 4, so the wait covers only model load. Runs with an outer timeout
    # above the strict pull budget so the runner cannot cut a slow pull off early.
    if offline:
        _step("3/6", "Build + load images into k3s containerd (offline)")
        _run([ms, "k3s", "images-load", "--stack", "all"])
    else:
        _step("3/6", "Pre-pull new image tags into containerd (online)")
        prepull = [ms, "k3s", "images-pull", "--stack", "all"]
        if enable_diarization:
            prepull.append("--enable-diarization")
        _run(prepull, timeout=PREPULL_BUDGET_S + 300)

    # ── 4: helm upgrade both stacks ──────────────────────────────────────────
    _step("4/6", "helm upgrade both stacks (chart tag bump rolls pods)")
    ms_deploy = [
        ms,
        "k3s",
        "deploy",
        "--stack",
        "meeting-scribe",
        "--wait-timeout",
        str(wait_timeout),
    ]
    if enable_diarization:
        ms_deploy.append("--enable-diarization")
    _run([ms, "k3s", "deploy", "--stack", "autosre", "--wait-timeout", str(wait_timeout)])
    _run(ms_deploy)

    # ── 5: re-run the enables (health-gate the pinned backends + restart) ────
    # `autosre start` replaced the k3s-only-retired `autosre k3s enable`:
    # scale vLLM to 1, wait for the rollout, warm it.
    _step("5/6", "Re-run enables (autosre start → meeting-scribe k3s enable)")
    autosre = _console("autosre")
    if autosre:
        _run([autosre, "start"])
    else:
        click.secho("  autosre console not found - skipping its health gate.", fg="yellow")
    _run([ms, "k3s", "enable"])
    # Host admin surfaces must move to the new code too, or :4443 keeps
    # serving the pre-upgrade venv until someone notices (the R2R box shipped
    # back running a weeks-old console this way). Rewrite the net-daemon unit
    # (cutover env is derived at render time) and reinstall + restart the
    # standalone console from the refreshed sddc-cli venv.
    _run([ms, "install-service-net", "--no-start"])
    subprocess.run(
        ["systemctl", "--user", "restart", "meeting-scribe-net.service"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    from meeting_scribe.cli.provision import _install_admin_console

    _install_admin_console()
    # Bring the host apt deps forward first. A box upgrading from a release cut
    # before a package was added to host-setup (x11-utils and gstreamer1.0-nice
    # for the physical desktop) never picks it up otherwise, and the desktop
    # install below hard-fails on the missing xdpyinfo binary. This helper is
    # idempotent (skips packages already present) and non-fatal (warns on a
    # failed apt), so re-running it every upgrade is safe.
    from meeting_scribe.cli import host_setup as _host_setup

    _host_setup._install_apt_packages()
    # Browser remote desktop: re-vendor the daemon from the refreshed source and
    # reconcile its units + the headless 1080p config (idempotent). Without this
    # an upgraded box keeps running the pre-upgrade vendored daemon. This is a
    # peripheral console feature, so a failure here (e.g. an offline box that
    # could not apt-install its deps above) must NOT roll back an otherwise
    # successful core upgrade: warn and carry on.
    try:
        _run([ms, "remote-desktop", "physical", "install", "--no-start"])
    except click.ClickException as exc:
        click.secho(f"  ! remote-desktop physical install skipped: {exc.message}", fg="yellow")
        click.secho(
            "    core upgrade unaffected; re-run `meeting-scribe remote-desktop "
            "physical install` once the missing dependency is present.",
            fg="yellow",
        )
    # Reboot auto-heal: (re)install the boot pod-reconcile units so an upgraded box
    # gains (or refreshes) the k3s GPU-backend self-heal on the next reboot. Older
    # boxes provisioned before this was wired never got the units. Idempotent.
    _run([ms, "k3s", "install-reconcile-service"])

    # ── 6: validate ──────────────────────────────────────────────────────────
    if no_validate:
        click.secho("\n[6/6] --no-validate: skipping post-upgrade validation.", fg="yellow")
    else:
        _step("6/6", "Validate (meeting-scribe validate --customer-flow)")
        _run([ms, "validate", "--customer-flow"])


def _run(argv: list[str], timeout: int = 1800) -> None:
    click.echo(f"  $ {' '.join(argv)}")
    r = subprocess.run(argv, timeout=timeout, check=False)  # noqa: S603
    if r.returncode != 0:
        raise click.ClickException(f"`{' '.join(argv[:3])} …` failed (exit {r.returncode})")
