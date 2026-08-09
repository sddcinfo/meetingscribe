"""Shared git helpers for the GB10 appliance update path (bootstrap + upgrade).

The appliance tracks the **public** release repos (anonymous, no credentials,
customer-safe). These repos are wipe-and-republished, so their ``main`` HEAD
*is* "latest" - there is no version to pin. The box is **versionless**: it syncs
by fetching and hard-resetting to ``origin/main`` (wipe-and-replace; never a
fast-forward ``git pull``, never a tag). Every mutation is identity-gated
(``assert_is_ours``) so foreign ``/data`` content is never clobbered.

Single source of truth for the public repo URLs and the fetch/reset/identity
plumbing, shared by ``cli/bootstrap.py`` (clone the stack) and ``cli/upgrade.py``
(online release sync + wipe-and-replace).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

import click

# git fetch/clone are idempotent, so a transient drop on a flaky uplink is worth
# retrying rather than aborting the whole bootstrap (the failure customers hit).
_GIT_NET_ATTEMPTS = 5

# Canonical public release repos. Keys are the hyphen-free repo names - they
# match the appliance clone dirs (``~/meetingscribe``, ``~/autosre``). The k8s
# namespace, the ``meeting-scribe`` console command, and the in-repo
# ``helm/meeting-scribe`` chart dir keep the hyphen as runtime identifiers.
PUBLIC_REPO_URLS: dict[str, str] = {
    "meetingscribe": "https://github.com/sddcinfo/meetingscribe.git",
    "autosre": "https://github.com/sddcinfo/autosre.git",
    "sddc-cli": "https://github.com/sddcinfo/sddc-cli.git",
    "autoswe": "https://github.com/sddcinfo/autoswe.git",
    "provisioning": "https://github.com/sddcinfo/provisioning.git",
}


def public_repo_url(name: str) -> str:
    try:
        return PUBLIC_REPO_URLS[name]
    except KeyError as exc:
        raise click.ClickException(f"no public repo URL known for {name!r}") from exc


def _norm_url(url: str | None) -> str:
    """Normalize a git remote URL for identity comparison (drop trailing
    ``.git`` / ``/`` so ``…/x`` and ``…/x.git`` compare equal)."""
    if not url:
        return ""
    return url.strip().rstrip("/").removesuffix(".git")


def assert_is_ours(repo: Path, name: str) -> None:
    """Identity gate: refuse to mutate a path that is not OUR public clone.

    The GB10 may host unrelated work and ``/data`` is shared, so before any
    fetch/reset/remove we confirm ``origin`` points at ``sddcinfo/<name>``.
    Foreign content (or a non-git dir) aborts loudly rather than being clobbered.
    """
    have = origin_url(repo)
    if have is None:
        raise click.ClickException(
            f"{repo} exists but has no git 'origin' remote; refusing to touch foreign content."
        )
    if _norm_url(have) != _norm_url(public_repo_url(name)):
        raise click.ClickException(
            f"{repo}: origin is {have!r}, not the expected public {public_repo_url(name)!r}; "
            f"refusing to overwrite content that is not ours."
        )


def _git(
    repo: Path, *args: str, timeout: int = 120, check: bool = True
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), *args],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=timeout,
        check=check,
    )


def set_origin_to_public(repo: Path, name: str) -> str:
    """Point the clone's ``origin`` at the public GitHub repo and return the URL."""
    url = public_repo_url(name)
    _git(repo, "remote", "set-url", "origin", url)
    return url


def fetch_main(repo: Path, *, remote: str = "origin", timeout: int = 600) -> None:
    """Fetch ``main`` from the public remote (depth 1; updates the tracking ref only).

    Retried: a fetch is idempotent, so a dropped connection on a flaky link is
    worth re-trying rather than aborting the appliance bring-up.
    """
    last = ""
    for attempt in range(1, _GIT_NET_ATTEMPTS + 1):
        r = _git(repo, "fetch", "--depth", "1", remote, "main", check=False, timeout=timeout)
        if r.returncode == 0:
            return
        last = r.stderr.strip()[:200]
        if attempt < _GIT_NET_ATTEMPTS:
            click.echo(f"  fetch {remote} main: attempt {attempt} failed ({last}); retrying ...")
            time.sleep(attempt * 3)
    raise click.ClickException(f"git fetch {remote} main failed in {repo}: {last}")


def is_dirty(repo: Path) -> bool:
    """True if the working tree has uncommitted changes to tracked files."""
    r = _git(repo, "status", "--porcelain", "--untracked-files=no", check=False)
    return bool(r.stdout.strip())


def _rev(repo: Path, ref: str) -> str | None:
    """Resolve ``ref`` to a commit SHA, or None if it does not resolve."""
    r = _git(repo, "rev-parse", "--verify", "--quiet", ref, check=False)
    sha = r.stdout.strip()
    return sha or None


def head_matches_origin_main(repo: Path) -> bool:
    """True if the checkout's HEAD is exactly the fetched ``origin/main`` tip.

    The public repos are versionless (wipe-and-republished), so "am I current?"
    is just "is my HEAD the same commit as origin/main?". Call ``fetch_main``
    first so ``origin/main`` reflects the live remote; this only reads refs.
    """
    head = _rev(repo, "HEAD")
    remote = _rev(repo, "refs/remotes/origin/main")
    return head is not None and head == remote


def origin_url(repo: Path) -> str | None:
    r = _git(repo, "remote", "get-url", "origin", check=False)
    return r.stdout.strip() if r.returncode == 0 else None


def private_refs(repo: Path) -> list[str]:
    """Refs that should NOT exist on a public-tracking appliance clone.

    A clean public-only clone has exactly ``refs/heads/main``,
    ``refs/remotes/origin/main`` (+ ``origin/HEAD``) and ``refs/tags/v*``.
    Anything else - e.g. a ``dev`` branch or a non-release tag shipped by a
    private bundle - is flagged so the box can be re-cloned.
    """
    allowed_heads = {"main"}
    allowed_remotes = {"origin/main", "origin/HEAD"}
    offenders: list[str] = []
    r = _git(repo, "for-each-ref", "--format=%(refname)", check=False)
    if r.returncode != 0:
        return offenders
    for raw in r.stdout.splitlines():
        ref = raw.strip()
        if not ref:
            continue
        if ref.startswith("refs/heads/"):
            if ref[len("refs/heads/") :] not in allowed_heads:
                offenders.append(ref)
        elif ref.startswith("refs/remotes/"):
            if ref[len("refs/remotes/") :] not in allowed_remotes:
                offenders.append(ref)
        elif ref.startswith("refs/tags/") and not ref[len("refs/tags/") :].startswith("v"):
            offenders.append(ref)
    return offenders


def remote_has_main(
    repo: Path, *, remote: str = "origin", timeout: int = 60
) -> tuple[bool, bool, str]:
    """Read-only reachability probe for ``--check``: (reachable, has_main, error).

    ``git ls-remote`` neither fetches nor mutates; it just confirms the remote is
    reachable and advertises ``main`` (the versionless "latest" the box tracks).
    """
    r = _git(repo, "ls-remote", "--heads", remote, "main", check=False, timeout=timeout)
    if r.returncode != 0:
        return False, False, r.stderr.strip()[:200]
    has_main = any("refs/heads/main" in line for line in r.stdout.splitlines())
    return True, has_main, ""


def remote_main_sha(repo: Path, *, remote: str = "origin", timeout: int = 60) -> str | None:
    """Return the remote ``main`` tip SHA without fetching, or None if unavailable.

    ``git ls-remote`` reads the advertised ref directly, so ``--check`` can tell
    whether the local HEAD already equals the published "latest" (no update due)
    without mutating the clone.
    """
    r = _git(repo, "ls-remote", "--heads", remote, "main", check=False, timeout=timeout)
    if r.returncode != 0:
        return None
    for line in r.stdout.splitlines():
        if "refs/heads/main" in line:
            return line.split("\t", 1)[0].strip() or None
    return None


# ---------------------------------------------------------------------------
# Versionless "latest" sync (origin/main HEAD).
#
# The public repos are wipe-and-republished, so their ``main`` HEAD *is* the
# latest; there is no version to pin. The appliance tracks ``origin/main`` by
# fetch + hard-reset (wipe-and-replace), never ``git pull`` and never a tag.
# Every mutation is identity-gated via ``assert_is_ours`` so foreign ``/data``
# content is never clobbered.
# ---------------------------------------------------------------------------


def sync_to_main(repo: Path, name: str, *, allow_dirty: bool = False) -> bool:
    """Hard-reset OUR clone to the latest ``origin/main`` (wipe-and-replace).

    Returns True if the reset actually moved the checkout, False if it was
    already at ``origin/main`` with a clean tree (nothing to do). The versionless
    repos publish HEAD as "latest", so when the local commit already equals the
    freshly fetched ``origin/main`` we skip the reset: no point re-touching the
    tree, and on a flaky link there is nothing left to pull.
    """
    assert_is_ours(repo, name)
    dirty = is_dirty(repo)
    if not allow_dirty and dirty:
        raise click.ClickException(
            f"{name}: working tree at {repo} has uncommitted changes - refusing to reset.\n"
            f"  Commit/stash/restore it, then retry."
        )
    if dirty:
        # allow_dirty path (re-bootstrap / recovery): the appliance tracks the
        # published origin/main, so local drift is overwritten by design. Say so
        # rather than silently clobbering it.
        click.echo(f"  {name}: discarding uncommitted local changes (resetting to origin/main)")
    set_origin_to_public(repo, name)  # normalize origin to the canonical public URL
    fetch_main(repo)
    if head_matches_origin_main(repo) and not dirty:
        return False
    r = _git(repo, "reset", "--hard", "origin/main", check=False)
    if r.returncode != 0:
        raise click.ClickException(
            f"git reset --hard origin/main failed in {repo}: {r.stderr.strip()[:200]}"
        )
    return True


def clone_or_refresh(name: str, dest: Path, *, timeout: int = 600) -> Path:
    """Ensure ``dest`` is OUR clone of ``name`` at the latest ``origin/main``.

    Absent → ``git clone --depth 1`` the public URL. Present + ours → ``sync_to_main``
    (fetch + hard-reset). Present but **not** ours (foreign content at the path) →
    abort without touching it. This is the single versionless, identity-safe entry
    used by the bootstrap clone tiers and ``install.sh``'s meetingscribe clone.

    As the re-bootstrap / recovery entry it force-cleans OUR clone
    (``allow_dirty=True``): re-running bootstrap is the one recovery path, so it
    must restore a drifted box to the published origin/main instead of aborting
    on local edits. ``assert_is_ours`` still protects foreign ``/data`` content.
    """
    dest = Path(dest)
    if (dest / ".git").exists():
        sync_to_main(dest, name, allow_dirty=True)
        return dest
    if dest.exists() and any(dest.iterdir()):
        raise click.ClickException(
            f"{dest} exists and is not our git clone; refusing to overwrite non-ours content."
        )
    url = public_repo_url(name)
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Clone into a sibling temp dir and rename only on success. An interrupted
    # clone on a flaky link then never leaves a half-populated dir at ``dest``
    # (which the next run would treat as "exists and not ours" and refuse).
    staging = dest.parent / f".{dest.name}.cloning"
    last = ""
    for attempt in range(1, _GIT_NET_ATTEMPTS + 1):
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        r = subprocess.run(  # noqa: S603
            ["git", "clone", "--depth", "1", url, str(staging)],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if r.returncode == 0:
            os.replace(staging, dest)
            return dest
        last = r.stderr.strip()[:200]
        if attempt < _GIT_NET_ATTEMPTS:
            click.echo(f"  clone {name}: attempt {attempt} failed ({last}); retrying ...")
            time.sleep(attempt * 3)
    shutil.rmtree(staging, ignore_errors=True)
    raise click.ClickException(f"git clone {url} -> {dest} failed: {last}")
