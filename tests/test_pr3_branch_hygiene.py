"""Branch-hygiene contracts (consolidation policy, 2026-05-20).

Three layers protect the dev-only workflow:

1. **Local pre-push hook** (UX layer, fast-fail) - refuses ``feature/*``
   and direct ``main`` pushes before the network round-trip.
2. **GitHub repository ruleset** - server-side authoritative gate
   (idempotent install via ``scripts/install-dev-branch-ruleset.py``),
   installs ``block-feature-branches`` + ``require-pr-to-main``.
3. **CI workflow** (``refuse-feature-branch.yml``) - after-the-fact
   safety net that fails the push if the ruleset is bypassed.

These tests cover layer 1 + the install script + the safety-net
workflow's structural shape.

Historical note: before 2026-05-20 the policy was the OPPOSITE
(dev was local-only, ``feature/*`` was the ship path). The
``feedback_one_dev_branch_per_repo`` memory + the user's directive
inverted that - dev is now the working branch, feature/* is refused.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
PRE_PUSH = REPO_ROOT / ".githooks" / "pre-push"
INSTALL_SCRIPT = REPO_ROOT / "scripts" / "install-dev-branch-ruleset.py"
REFUSE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "refuse-feature-branch.yml"


# ── Local pre-push hook fast-fail ─────────────────────────────────


@pytest.fixture
def isolated_hook_invocation(tmp_path):
    """Run the real pre-push hook against a throwaway git repo so its
    ``cd $(git rev-parse --show-toplevel)`` lands inside the tmp dir
    instead of this repo. We pre-empt the heavy ``ci_local.py`` exec at
    the bottom by injecting hook-stdin that triggers our fast-fail
    return BEFORE the script reaches the bottom.
    """
    repo = tmp_path / "fake-repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    hook_dst = repo / "pre-push"
    shutil.copy(PRE_PUSH, hook_dst)
    hook_dst.chmod(hook_dst.stat().st_mode | stat.S_IXUSR)
    return repo, hook_dst


def _run_hook(repo: Path, hook: Path, stdin: str, env_extra: dict | None = None):
    env = os.environ.copy()
    env.update(env_extra or {})
    return subprocess.run(
        [str(hook), "origin", "git@github.com:sddcinfo/meetingscribe-private.git"],
        cwd=str(repo),
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


def test_pre_push_refuses_feature_branch(isolated_hook_invocation):
    repo, hook = isolated_hook_invocation
    stdin = "refs/heads/feature/foo abcd1234 refs/heads/feature/foo 00000000\n"
    result = _run_hook(repo, hook, stdin)
    assert result.returncode == 1
    assert "refusing to push to refs/heads/feature/foo" in result.stderr
    # The hook should point the user to the new flow.
    assert "land it on dev" in result.stderr or "dev (the working branch" in result.stderr
    assert "gh pr create --base main --head dev" in result.stderr


def test_pre_push_refuses_feat_prefix(isolated_hook_invocation):
    repo, hook = isolated_hook_invocation
    stdin = "refs/heads/feat/bar abcd1234 refs/heads/feat/bar 00000000\n"
    result = _run_hook(repo, hook, stdin)
    assert result.returncode == 1
    assert "refusing to push to refs/heads/feat/bar" in result.stderr


def test_pre_push_refuses_direct_push_to_main(isolated_hook_invocation):
    repo, hook = isolated_hook_invocation
    stdin = "refs/heads/main abcd1234 refs/heads/main 00000000\n"
    result = _run_hook(repo, hook, stdin)
    assert result.returncode == 1
    assert "refusing direct push to refs/heads/main" in result.stderr
    assert "PR" in result.stderr  # documents the PR-required flow


def test_pre_push_allows_feature_with_override(isolated_hook_invocation):
    """SCRIBE_PUSH_FEATURE=1 should bypass the feature-branch block.
    The hook then falls through to ci_local.py which doesn't exist in
    the fake repo. We assert the failure isn't the feature-branch
    refusal."""
    repo, hook = isolated_hook_invocation
    stdin = "refs/heads/feature/foo abcd1234 refs/heads/feature/foo 00000000\n"
    result = _run_hook(repo, hook, stdin, env_extra={"SCRIBE_PUSH_FEATURE": "1"})
    assert "refusing to push to" not in result.stderr


def test_pre_push_allows_main_with_override(isolated_hook_invocation):
    """SCRIBE_PUSH_MAIN=1 bypass for maintainer hot-fix scenarios."""
    repo, hook = isolated_hook_invocation
    stdin = "refs/heads/main abcd1234 refs/heads/main 00000000\n"
    result = _run_hook(repo, hook, stdin, env_extra={"SCRIBE_PUSH_MAIN": "1"})
    assert "refusing direct push" not in result.stderr


def test_pre_push_allows_dev(isolated_hook_invocation):
    """``dev`` is the working branch - push must be allowed by the
    branch-policy block. The hook then falls through to ci_local.py
    which doesn't exist in the fake repo; we assert that failure ISN'T
    a branch refusal."""
    repo, hook = isolated_hook_invocation
    stdin = "refs/heads/dev abcd1234 refs/heads/dev 00000000\n"
    result = _run_hook(repo, hook, stdin)
    assert "refusing to push to" not in result.stderr
    assert "refusing direct push" not in result.stderr


# ── install-dev-branch-ruleset.py idempotency ─────────────────────


def _load_install_module():
    spec = __import__("importlib.util", fromlist=["spec_from_file_location"])
    module_spec = spec.spec_from_file_location("install_ruleset", INSTALL_SCRIPT)
    module = spec.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    return module


def test_install_script_creates_when_absent(monkeypatch):
    """First run: no rulesets exist → POST is invoked for each."""
    sys.path.insert(0, str(INSTALL_SCRIPT.parent))
    module = _load_install_module()

    calls = []

    def fake_run(cmd, *args, **kwargs):
        calls.append((cmd, kwargs.get("input")))
        if "GET" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout='{"id":42}', stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    rc = module.install("sddcinfo/meetingscribe-private")
    assert rc == 0
    # Expect: GET (legacy lookup) + GET (feature lookup) + POST (feature create)
    # + GET (main lookup) + POST (main create).
    methods = [c[0][3] for c in calls]
    assert methods.count("POST") == 2, f"expected 2 POSTs, got {methods}"
    posted_names = sorted(json.loads(c[1])["name"] for c in calls if c[0][3] == "POST")
    assert posted_names == ["block-feature-branches", "require-pr-to-main"]


def test_install_script_updates_when_present(monkeypatch):
    """Second run: ruleset already exists → PUT to its id."""
    module = _load_install_module()

    existing = json.dumps(
        [
            {"id": 99, "name": "block-feature-branches"},
            {"id": 88, "name": "require-pr-to-main"},
        ]
    )
    calls = []

    def fake_run(cmd, *args, **kwargs):
        calls.append(cmd)
        if "GET" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=existing, stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout='{"id":99}', stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    rc = module.install("sddcinfo/meetingscribe-private")
    assert rc == 0
    methods = [c[3] for c in calls]
    assert methods.count("PUT") == 2, f"expected 2 PUTs, got {methods}"
    # Each PUT path includes the right ruleset id.
    put_paths = [c[4] for c in calls if c[3] == "PUT"]
    assert any("rulesets/99" in p for p in put_paths)
    assert any("rulesets/88" in p for p in put_paths)


def test_install_script_deletes_legacy_block_dev_branch(monkeypatch):
    """If the pre-consolidation ``block-dev-branch`` ruleset is still
    on the remote, the installer deletes it so dev pushes aren't
    blocked anymore."""
    module = _load_install_module()

    existing = json.dumps([{"id": 7, "name": "block-dev-branch"}])
    calls = []

    def fake_run(cmd, *args, **kwargs):
        calls.append(cmd)
        if "GET" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout=existing, stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout='{"id":1}', stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    rc = module.install("sddcinfo/meetingscribe-private")
    assert rc == 0
    methods = [c[3] for c in calls]
    assert "DELETE" in methods, f"legacy ruleset was not deleted: {methods}"
    delete_paths = [c[4] for c in calls if c[3] == "DELETE"]
    assert any("rulesets/7" in p for p in delete_paths)


def test_install_script_check_mode_reports_missing(monkeypatch):
    module = _load_install_module()

    def fake_run(cmd, *args, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout="[]", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert module.check("sddcinfo/meetingscribe-private") == 1


def test_install_script_check_mode_reports_present(monkeypatch):
    module = _load_install_module()

    existing = json.dumps(
        [
            {"id": 7, "name": "block-feature-branches"},
            {"id": 8, "name": "require-pr-to-main"},
        ]
    )

    def fake_run(cmd, *args, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout=existing, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert module.check("sddcinfo/meetingscribe-private") == 0


# ── refuse-feature-branch workflow declarative shape ─────────────


def test_refuse_feature_branch_workflow_targets_feature_refs():
    raw = REFUSE_WORKFLOW.read_text()
    # PyYAML parses ``on:`` as the boolean True, so the parsed dict
    # has a True key, not "on". Either form should match.
    parsed = yaml.safe_load(raw)
    on_block = parsed.get("on") or parsed.get(True)
    branches = on_block["push"]["branches"]
    assert any("feature/" in b for b in branches)
    assert any("feat/" in b for b in branches)
    # The job must actually fail - assert the run step contains exit 1.
    job = next(iter(parsed["jobs"].values()))
    run_text = " ".join(step.get("run", "") for step in job["steps"])
    assert "exit 1" in run_text


# ── hooks wiring lives in the developer recovery path ─────────────
# bootstrap.sh is now a thin root-staging stub (it builds /opt + creates the
# operator and hands off to Python); the appliance's delladmin clones track
# public releases and never push, so they don't wire pre-push hooks. The
# developer-clone hooks contract is owned by repair_venv.py below.


def test_repair_venv_wires_hooks_path():
    """Recovery path also wires hooks (covers fresh-clone-only repair)."""
    text = (REPO_ROOT / "scripts" / "repair_venv.py").read_text()
    assert "_ensure_hooks_path" in text
    assert "core.hooksPath" in text
    assert ".githooks" in text
