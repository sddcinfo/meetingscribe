"""Versionless, identity-safe sync helpers (git_sync.clone_or_refresh / sync_to_main).

Exercises the real git plumbing against local "remote" repos (no network):
- clone an absent dest from the public URL,
- wipe-and-replace an existing OUR clone to the latest origin/main,
- REFUSE to touch foreign content (wrong origin, or a non-git dir at the path).

These guard the operator's "never blindly destroy non-ours /data content" rule.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import click
import pytest

from meeting_scribe.k3s import git_sync


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout


def _init_remote(path: Path, *, body: str = "v1") -> Path:
    """A normal repo with one commit on ``main`` to serve as a clone source."""
    path.mkdir(parents=True)
    _git(path, "-c", "init.defaultBranch=main", "init")
    (path / "file.txt").write_text(body)
    _git(path, "add", "-A")
    _git(path, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", "c1")
    # The branch must be named main regardless of the host git default.
    _git(path, "branch", "-M", "main")
    return path


@pytest.fixture
def remote(tmp_path, monkeypatch):
    origin = _init_remote(tmp_path / "remote")
    monkeypatch.setattr(git_sync, "public_repo_url", lambda name: str(origin))
    return origin


def test_clone_or_refresh_clones_absent_dest(remote, tmp_path):
    dest = tmp_path / "clone"
    git_sync.clone_or_refresh("meetingscribe", dest)
    assert (dest / ".git").exists()
    assert (dest / "file.txt").read_text() == "v1"


def test_clone_or_refresh_wipe_and_replace_to_latest_main(remote, tmp_path):
    dest = tmp_path / "clone"
    git_sync.clone_or_refresh("meetingscribe", dest)
    # Advance the remote main; a versionless refresh hard-resets the clone to it.
    (remote / "file.txt").write_text("v2")
    _git(remote, "add", "-A")
    _git(remote, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", "c2")
    git_sync.clone_or_refresh("meetingscribe", dest)
    assert (dest / "file.txt").read_text() == "v2"


def test_clone_or_refresh_force_cleans_dirty_tree(remote, tmp_path):
    """Re-bootstrap is the one recovery path: clone_or_refresh force-resets OUR
    clone over local drift instead of aborting (allow_dirty), so a hand-patched
    box can be restored to the published origin/main."""
    dest = tmp_path / "clone"
    git_sync.clone_or_refresh("meetingscribe", dest)
    # Local drift: a tracked file modified in place (the exact thing that used
    # to make a re-bootstrap refuse).
    (dest / "file.txt").write_text("local-drift")
    assert git_sync.is_dirty(dest)
    git_sync.clone_or_refresh("meetingscribe", dest)  # must NOT raise
    assert (dest / "file.txt").read_text() == "v1"
    assert not git_sync.is_dirty(dest)


def test_sync_to_main_default_refuses_dirty(remote, tmp_path):
    """The bare helper keeps its safety: a dirty tree is refused unless a caller
    explicitly opts into allow_dirty (only the recovery entry does)."""
    dest = tmp_path / "clone"
    git_sync.clone_or_refresh("meetingscribe", dest)
    (dest / "file.txt").write_text("drift")
    with pytest.raises(click.ClickException, match="uncommitted changes"):
        git_sync.sync_to_main(dest, "meetingscribe")


def test_refuses_foreign_git_clone(remote, tmp_path):
    # An existing clone whose origin is NOT ours must never be reset/clobbered.
    dest = tmp_path / "foreign"
    other = _init_remote(tmp_path / "other", body="theirs")
    subprocess.run(["git", "clone", str(other), str(dest)], capture_output=True, check=True)
    with pytest.raises(click.ClickException, match=r"not ours|refusing"):
        git_sync.clone_or_refresh("meetingscribe", dest)
    # Untouched: still on the foreign content.
    assert (dest / "file.txt").read_text() == "theirs"


def test_refuses_non_git_dir_at_path(remote, tmp_path):
    dest = tmp_path / "occupied"
    dest.mkdir()
    (dest / "someone-elses-data.bin").write_text("important")
    with pytest.raises(click.ClickException, match="not our git clone"):
        git_sync.clone_or_refresh("meetingscribe", dest)
    assert (dest / "someone-elses-data.bin").read_text() == "important"


def test_sync_skips_reset_when_already_current(remote, tmp_path):
    # Versionless model: when HEAD already equals origin/main, sync is a no-op.
    dest = tmp_path / "clone"
    git_sync.clone_or_refresh("meetingscribe", dest)
    assert git_sync.head_matches_origin_main(dest) is True
    changed = git_sync.sync_to_main(dest, "meetingscribe")
    assert changed is False


def test_sync_resets_when_remote_advanced(remote, tmp_path):
    dest = tmp_path / "clone"
    git_sync.clone_or_refresh("meetingscribe", dest)
    (remote / "file.txt").write_text("v2")
    _git(remote, "add", "-A")
    _git(remote, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", "c2")
    changed = git_sync.sync_to_main(dest, "meetingscribe")
    assert changed is True
    assert (dest / "file.txt").read_text() == "v2"


def test_remote_main_sha_matches_clone_head(remote, tmp_path):
    dest = tmp_path / "clone"
    git_sync.clone_or_refresh("meetingscribe", dest)
    head = _git(dest, "rev-parse", "HEAD").strip()
    assert git_sync.remote_main_sha(dest) == head


def test_clone_cleans_stale_staging(remote, tmp_path):
    # A leftover temp clone dir from a prior interrupted run must not block a
    # fresh clone; it is removed and the real clone lands at dest.
    dest = tmp_path / "clone"
    stale = dest.parent / f".{dest.name}.cloning"
    stale.mkdir()
    (stale / "junk").write_text("partial")
    git_sync.clone_or_refresh("meetingscribe", dest)
    assert (dest / "file.txt").read_text() == "v1"
    assert not stale.exists()


def test_failed_clone_leaves_no_dest(tmp_path, monkeypatch):
    # On a clone that never succeeds, dest must not be created (so the next run
    # does not see a half-populated dir and refuse it as "not ours").
    monkeypatch.setattr(git_sync, "public_repo_url", lambda name: str(tmp_path / "does-not-exist"))
    monkeypatch.setattr(git_sync, "_GIT_NET_ATTEMPTS", 2)
    monkeypatch.setattr(git_sync.time, "sleep", lambda *_a: None)
    dest = tmp_path / "clone"
    with pytest.raises(click.ClickException, match="git clone"):
        git_sync.clone_or_refresh("meetingscribe", dest)
    assert not dest.exists()
    assert not (dest.parent / f".{dest.name}.cloning").exists()


def test_fetch_main_retries_then_succeeds(tmp_path, monkeypatch):
    calls = {"n": 0}
    real_git = git_sync._git

    def flaky(repo, *args, **kw):
        if args[:1] == ("fetch",):
            calls["n"] += 1
            if calls["n"] < 3:
                return subprocess.CompletedProcess(args, 1, "", "the remote end hung up")
        return real_git(repo, *args, **kw)

    repo = _init_remote(tmp_path / "r")
    _git(repo, "remote", "add", "origin", str(_init_remote(tmp_path / "up")))
    monkeypatch.setattr(git_sync, "_git", flaky)
    monkeypatch.setattr(git_sync.time, "sleep", lambda *_a: None)
    git_sync.fetch_main(repo)
    assert calls["n"] == 3


def test_assert_is_ours_normalizes_dot_git(tmp_path, monkeypatch):
    repo = _init_remote(tmp_path / "r")
    _git(repo, "remote", "add", "origin", "https://github.com/sddcinfo/meetingscribe")
    monkeypatch.setattr(
        git_sync, "public_repo_url", lambda name: "https://github.com/sddcinfo/meetingscribe.git"
    )
    git_sync.assert_is_ours(repo, "meetingscribe")  # .git suffix mismatch tolerated


def test_assert_is_ours_rejects_no_origin(tmp_path, monkeypatch):
    repo = _init_remote(tmp_path / "r")
    monkeypatch.setattr(git_sync, "public_repo_url", lambda name: "https://github.com/sddcinfo/x")
    with pytest.raises(click.ClickException, match="no git 'origin'"):
        git_sync.assert_is_ours(repo, "meetingscribe")
