#!/usr/bin/env python3
"""Install GitHub repository rulesets that enforce the dev-only workflow.

The local pre-push hook (``.githooks/pre-push``) is UX-only - anyone
who passes ``--no-verify`` gets through. The authoritative gate must
live on the GitHub side so even a privileged operator with a hot
keyboard can't accidentally:

* push a ``feature/*`` / ``feat/*`` branch to origin, or
* push directly to ``main`` (PR-from-dev only).

Two rulesets are installed:

1. ``block-feature-branches`` - blocks creation/update/deletion of any
   ``refs/heads/feature/*`` or ``refs/heads/feat/*`` ref. ``bypass_actors``
   is empty by design - no human override.

2. ``require-pr-to-main`` - blocks direct push to ``refs/heads/main``
   (``non_fast_forward`` + ``deletion``); PR merges from ``dev`` are
   the only path. Force-pushing main is independently blocked.

The third ruleset historically installed by this script,
``block-dev-branch``, is REMOVED if present - the consolidation flow
treats ``dev`` as the pushable working branch.

Idempotent: looks up each ruleset by name first; updates via PUT if
found, creates via POST if not. Safe to re-run from a fresh-cloned
admin checkout.

Usage::

    python scripts/install-dev-branch-ruleset.py
    python scripts/install-dev-branch-ruleset.py --repo sddcinfo/meetingscribe-private
    python scripts/install-dev-branch-ruleset.py --check  # exit 1 if missing
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from typing import Any

# Default repository the dev-workflow rulesets are installed onto.
# Override with ``--repo`` for a different target.
DEFAULT_REPO = "sddcinfo/meetingscribe-private"

# Rulesets we manage. Each entry is (name, payload-builder).
FEATURE_BRANCH_RULESET = "block-feature-branches"
MAIN_PR_ONLY_RULESET = "require-pr-to-main"

# Legacy ruleset to clean up - the consolidation pivoted from
# "dev is local-only" to "dev is the pushable working branch", so the
# old block-dev-branch ruleset is now stale and gets deleted.
LEGACY_BLOCK_DEV = "block-dev-branch"


def _feature_branch_payload() -> dict[str, Any]:
    return {
        "name": FEATURE_BRANCH_RULESET,
        "target": "branch",
        "enforcement": "active",
        "bypass_actors": [],
        "conditions": {
            "ref_name": {
                "include": [
                    "refs/heads/feature/*",
                    "refs/heads/feat/*",
                ],
                "exclude": [],
            },
        },
        "rules": [
            {"type": "creation"},
            {"type": "update"},
            {"type": "deletion"},
        ],
    }


def _main_pr_only_payload() -> dict[str, Any]:
    return {
        "name": MAIN_PR_ONLY_RULESET,
        "target": "branch",
        "enforcement": "active",
        "bypass_actors": [],
        "conditions": {
            "ref_name": {
                "include": ["refs/heads/main"],
                "exclude": [],
            },
        },
        "rules": [
            # Direct push is blocked; the only way to update main is to
            # merge a PR via the GitHub merge button (which uses the
            # GitHub-internal API path, not refs/heads/main directly).
            {"type": "non_fast_forward"},
            {"type": "deletion"},
            {
                "type": "pull_request",
                "parameters": {
                    "required_approving_review_count": 0,
                    "dismiss_stale_reviews_on_push": False,
                    "require_code_owner_review": False,
                    "require_last_push_approval": False,
                    "required_review_thread_resolution": False,
                },
            },
        ],
    }


def _gh_api(
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
) -> tuple[int, str]:
    cmd = ["gh", "api", "--method", method, path]
    if body is not None:
        cmd += ["--input", "-"]
    completed = subprocess.run(
        cmd,
        input=json.dumps(body) if body is not None else None,
        capture_output=True,
        text=True,
        check=False,
    )
    return completed.returncode, completed.stdout if completed.returncode == 0 else completed.stderr


class RulesetsUnavailable(Exception):
    """Raised when the repo's plan doesn't support the rulesets API
    (free private plan returns 403 with an upgrade hint).
    """


def _list_rulesets(repo: str) -> list[dict[str, Any]]:
    rc, output = _gh_api("GET", f"repos/{repo}/rulesets")
    if rc != 0:
        if "Upgrade to GitHub Pro" in output:
            raise RulesetsUnavailable(output)
        raise SystemExit(f"gh api list rulesets failed: {output}")
    try:
        return json.loads(output) if output.strip() else []
    except json.JSONDecodeError as exc:
        raise SystemExit(f"gh api returned non-JSON: {exc}\n{output}") from exc


def _find_ruleset_id(repo: str, name: str) -> int | None:
    for entry in _list_rulesets(repo):
        if entry.get("name") == name:
            return int(entry["id"])
    return None


def _install_one(repo: str, name: str, payload: dict[str, Any]) -> int:
    existing_id = _find_ruleset_id(repo, name)
    if existing_id is None:
        rc, output = _gh_api("POST", f"repos/{repo}/rulesets", body=payload)
        action = "created"
    else:
        rc, output = _gh_api("PUT", f"repos/{repo}/rulesets/{existing_id}", body=payload)
        action = "updated"
    if rc != 0:
        print(f"gh api {action} ruleset '{name}' failed: {output}", file=sys.stderr)
        return 1
    print(f"ruleset '{name}' {action} on {repo}")
    return 0


def _delete_legacy(repo: str) -> None:
    legacy_id = _find_ruleset_id(repo, LEGACY_BLOCK_DEV)
    if legacy_id is None:
        return
    rc, output = _gh_api("DELETE", f"repos/{repo}/rulesets/{legacy_id}")
    if rc != 0:
        print(
            f"warning: failed to delete legacy ruleset '{LEGACY_BLOCK_DEV}': {output}",
            file=sys.stderr,
        )
        return
    print(f"legacy ruleset '{LEGACY_BLOCK_DEV}' deleted from {repo}")


def _classic_branch_protection_payload() -> dict[str, Any]:
    """Classic branch-protection payload for ``main`` - used when the
    repo plan can't install rulesets (free private = 403).

    Requires PRs (zero approvers; the gate is the *PR*, not approval
    count) and blocks force-push + deletion. Does NOT restrict who can
    open a PR; that's intentional - every push goes through dev.
    """
    return {
        "required_status_checks": None,
        "enforce_admins": False,
        "required_pull_request_reviews": {
            "required_approving_review_count": 0,
            "dismiss_stale_reviews": False,
            "require_code_owner_reviews": False,
        },
        "restrictions": None,
        "allow_force_pushes": False,
        "allow_deletions": False,
        "required_conversation_resolution": False,
    }


def _install_classic_main_protection(repo: str) -> int:
    """Free-private-repo fallback when the ruleset API is 403.

    Classic branch protection is available on every repo plan. The
    one limitation versus the ruleset: classic protection only
    protects a NAMED branch, not a glob pattern, so the
    ``feature/*`` block isn't enforced server-side under this path -
    that's left to the local pre-push hook + the CI safety-net
    workflow.
    """
    rc, output = _gh_api(
        "PUT",
        f"repos/{repo}/branches/main/protection",
        body=_classic_branch_protection_payload(),
    )
    if rc != 0:
        print(f"classic branch-protection on {repo}/main FAILED: {output}", file=sys.stderr)
        return 1
    print(f"classic branch protection enabled on {repo}/main (PR-only, no force-push)")
    return 0


def install(repo: str) -> int:
    try:
        _delete_legacy(repo)
        rc = _install_one(repo, FEATURE_BRANCH_RULESET, _feature_branch_payload())
        if rc != 0:
            return rc
        return _install_one(repo, MAIN_PR_ONLY_RULESET, _main_pr_only_payload())
    except RulesetsUnavailable:
        pass
    # Free-private fallback. Classic branch protection works on every
    # plan EXCEPT free private repos (where even the classic API
    # returns 403 with the same upgrade hint). Try it; if it also
    # fails, document that the local hook + CI workflow are the only
    # enforcement and exit OK so callers can chain.
    print(
        f"info: rulesets unavailable on {repo} (free private plan); "
        "trying classic branch protection on main as a fallback.",
        file=sys.stderr,
    )
    rc, output = _gh_api(
        "PUT",
        f"repos/{repo}/branches/main/protection",
        body=_classic_branch_protection_payload(),
    )
    if rc == 0:
        print(f"classic branch protection enabled on {repo}/main (PR-only, no force-push)")
        return 0
    if "Upgrade to GitHub Pro" in output:
        print(
            f"info: classic branch protection also unavailable on {repo} "
            "(free private plan blocks it too). Server-side enforcement is OFF; "
            "the local pre-push hook (.githooks/pre-push) + the CI workflow "
            "(.github/workflows/refuse-feature-branch.yml) are the only gates.",
            file=sys.stderr,
        )
        return 0
    print(f"classic branch-protection on {repo}/main FAILED: {output}", file=sys.stderr)
    return 1


def check(repo: str) -> int:
    try:
        missing: list[str] = []
        for name in (FEATURE_BRANCH_RULESET, MAIN_PR_ONLY_RULESET):
            if _find_ruleset_id(repo, name) is None:
                missing.append(name)
    except RulesetsUnavailable:
        # Free-private repo: rulesets unavailable; check classic
        # branch protection instead.
        rc, output = _gh_api("GET", f"repos/{repo}/branches/main/protection")
        if rc == 0:
            print(f"classic branch protection present on {repo}/main")
            return 0
        if "Upgrade to GitHub Pro" in output or "Branch not protected" in output:
            print(
                f"server-side enforcement unavailable on {repo} (free private plan); "
                "the local pre-push hook + CI workflow are the only gates.",
                file=sys.stderr,
            )
            # NOT a check failure - this is the documented limit of the plan.
            return 0
        print(f"unexpected gh api error on {repo}: {output}", file=sys.stderr)
        return 1
    if missing:
        joined = ", ".join(missing)
        print(
            f"missing rulesets on {repo}: {joined} - run without --check to install",
            file=sys.stderr,
        )
        return 1
    print(f"both rulesets present on {repo} (feature-block + main-pr-only)")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo",
        default=DEFAULT_REPO,
        help=f"<owner>/<repo> (default: {DEFAULT_REPO})",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit 1 if any required ruleset is missing; do not install",
    )
    args = parser.parse_args()
    return check(args.repo) if args.check else install(args.repo)


if __name__ == "__main__":
    sys.exit(main())
