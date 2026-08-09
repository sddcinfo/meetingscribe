#!/usr/bin/env python3
"""Cached wrapper around ``pip-audit --strict --vulnerability-service osv``.

The vanilla call hits the OSV.dev API every invocation (~30-50 s).
Most pre-push runs don't change the installed environment, so the
answer is identical to the previous run. Cache by env-fingerprint to
skip the real call on a hit.

Cache key - keyed on the ACTUAL audited environment, NOT just
``requirements.lock``: the venv also includes ``[dev]`` extras that
aren't in the lockfile::

    sha256(
        pip_freeze_output                # subprocess.run([py, "-m", "pip", "freeze"])
        + b"\\x00" + pip_audit_version   # pip-audit --version
        + b"\\x00" + sorted(ignores)     # canonicalised --ignore-vuln list
        + b"\\x00" + sys.executable      # interpreter path
    )

Cache path: ``.build-cache/pip-audit/<sha>.green`` (gitignored). On
a hit younger than the TTL the wrapper exits 0 immediately, printing
``[cached] pip-audit (env-hash=<sha8>…)``. On miss or stale, it runs
the real ``pip-audit`` and on a clean exit writes the green token.

Knobs:

  - ``PIP_AUDIT_CACHE_BUST=1`` - ignore any cache, run real audit.
  - ``PIP_AUDIT_CACHE_TTL_HOURS=<n>`` - override the 48 h ceiling.
  - ``PIP_AUDIT_CACHE_DIR=<path>`` - override cache dir (test seam).

Usage from ``ci_local.py``::

    [sys.executable, "scripts/pip_audit_cached.py",
     "--ignore-vuln=CVE-…", "--ignore-vuln=CVE-…", ...]

Every ``--ignore-vuln=<id>`` flag is forwarded verbatim to the real
``pip-audit``. Other args follow the same forwarding rule.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CACHE_DIR = REPO_ROOT / ".build-cache" / "pip-audit"
DEFAULT_TTL_HOURS = 48
DEFAULT_TTL_SECONDS = DEFAULT_TTL_HOURS * 3600


def _cache_dir() -> Path:
    override = os.environ.get("PIP_AUDIT_CACHE_DIR")
    return Path(override) if override else DEFAULT_CACHE_DIR


def _ttl_seconds() -> int:
    override = os.environ.get("PIP_AUDIT_CACHE_TTL_HOURS")
    if not override:
        return DEFAULT_TTL_SECONDS
    try:
        return int(float(override) * 3600)
    except ValueError:
        return DEFAULT_TTL_SECONDS


def _pip_freeze(py: str) -> bytes:
    """Snapshot the installed dist set.

    Mirrors what ``pip-audit --strict`` will inspect - any drift
    invalidates the cache. ``--all`` includes editable installs and
    direct-URL projects (the editable ``meeting-scribe`` itself, plus
    any locally-installed dev tooling).
    """
    proc = subprocess.run(
        [py, "-m", "pip", "freeze", "--all"],
        capture_output=True,
        text=False,
        check=False,
    )
    if proc.returncode != 0:
        # Couldn't snapshot - fall back to a sentinel that always
        # cache-misses so we run the real audit instead of silently
        # caching a bogus result.
        return b"<pip-freeze-failed>\n" + proc.stderr
    return proc.stdout


def _pip_audit_version(py: str) -> bytes:
    """``pip-audit --version`` output as a byte string.

    Any version bump (which may add new vulnerability classes,
    re-classify findings, or change the OSV catalog mapping) is a
    reason to re-test even when the env is otherwise identical.
    """
    proc = subprocess.run(
        [py, "-m", "pip_audit", "--version"],
        capture_output=True,
        text=False,
        check=False,
    )
    return proc.stdout + proc.stderr


def _compute_cache_key(*, py: str, ignores: list[str]) -> str:
    h = hashlib.sha256()
    h.update(_pip_freeze(py))
    h.update(b"\x00")
    h.update(_pip_audit_version(py))
    h.update(b"\x00")
    # Sort+join for canonical form so re-ordering CLI args doesn't
    # invalidate the cache.
    h.update(b"\n".join(s.encode() for s in sorted(ignores)))
    h.update(b"\x00")
    h.update(py.encode())
    return h.hexdigest()


def _cache_hit(key: str) -> bool:
    token = _cache_dir() / f"{key}.green"
    if not token.exists():
        return False
    if os.environ.get("PIP_AUDIT_CACHE_BUST") == "1":
        return False
    # Stale (>TTL) → cache miss so the real audit re-tests against any
    # new OSV entries published since the last green.
    age = time.time() - token.stat().st_mtime
    return age <= _ttl_seconds()


def _write_green_token(key: str) -> None:
    cache_dir = _cache_dir()
    cache_dir.mkdir(parents=True, exist_ok=True)
    token = cache_dir / f"{key}.green"
    token.write_text(f"ok\n{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n")


def _run_real_audit(py: str, forwarded_args: list[str]) -> int:
    """Invoke the actual pip-audit. Forward stdout/stderr so any
    finding is visible to the operator the same way the unwrapped
    call would show it."""
    cmd = [
        py,
        "-m",
        "pip_audit",
        "--strict",
        "--vulnerability-service",
        "osv",
        *forwarded_args,
    ]
    print(f"  running: {' '.join(cmd)}", flush=True)
    proc = subprocess.run(cmd, check=False)
    return proc.returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--ignore-vuln",
        action="append",
        default=[],
        help="CVE id to ignore. Repeat. Forwarded to pip-audit verbatim.",
    )
    parser.add_argument(
        "--python",
        default=sys.executable,
        help="Python interpreter whose venv to audit (default: this one).",
    )
    parser.add_argument(
        "--print-key",
        action="store_true",
        help="Print the cache key + cache-file path and exit. For debugging.",
    )
    ns = parser.parse_args(argv)

    py = ns.python
    ignores = list(ns.ignore_vuln)
    key = _compute_cache_key(py=py, ignores=ignores)
    token = _cache_dir() / f"{key}.green"

    if ns.print_key:
        print(f"env-hash: {key}")
        print(f"token:    {token}")
        print(f"exists:   {token.exists()}")
        return 0

    if _cache_hit(key):
        # Short-form sha for the log; full hex stays in the filename.
        # Try repo-relative path for compact display; fall back to
        # absolute when the cache dir was overridden out-of-repo
        # (e.g. tests with PIP_AUDIT_CACHE_DIR set to a tmp dir).
        try:
            shown = str(token.relative_to(REPO_ROOT))
        except ValueError:
            shown = str(token)
        print(
            f"[cached] pip-audit (env-hash={key[:8]}…) - "
            f"{shown} younger than "
            f"{_ttl_seconds() // 3600}h. Set PIP_AUDIT_CACHE_BUST=1 to force.",
            flush=True,
        )
        return 0

    # Forward both --ignore-vuln flags AND any other pip-audit-shape
    # args the caller passed. The cache key is fingerprint-of-env, not
    # fingerprint-of-CLI, so adding/removing an unrelated pip-audit
    # arg between runs does not invalidate the cache (good - keeps
    # cache stable). But the actual call DOES use whatever was passed.
    forwarded = [f"--ignore-vuln={cve}" for cve in ignores]
    rc = _run_real_audit(py, forwarded)
    if rc == 0:
        _write_green_token(key)
    return rc


if __name__ == "__main__":
    sys.exit(main())
