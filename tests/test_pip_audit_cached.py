"""``scripts/pip_audit_cached.py`` - env-fingerprint cache contract.

The wrapper exists because every real ``pip-audit --strict --service
osv`` invocation hits the OSV.dev API (30-50 s). Most pre-push runs
don't change the installed env, so the result is stable. These tests
pin the architectural contracts:

  1. Cache key includes the env fingerprint (``pip freeze`` output),
     pip-audit version, ignores list, and interpreter - not just
     ``requirements.lock`` (the venv also includes ``[dev]`` extras
     that aren't in the lock).
  2. A green token under TTL → wrapper exits 0 without invoking
     the real pip-audit.
  3. Any env drift (pip freeze output changes) invalidates.
  4. ``PIP_AUDIT_CACHE_BUST=1`` forces re-run.
  5. Stale (> TTL) green tokens are re-tested.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "pip_audit_cached.py"


def _import_wrapper():
    """Side-load the script as a module so we can unit-test internals."""
    scripts_dir = str(REPO_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import pip_audit_cached

    return pip_audit_cached


@pytest.fixture
def isolated_cache(tmp_path, monkeypatch):
    """Per-test cache dir + TTL so tests don't share state."""
    monkeypatch.setenv("PIP_AUDIT_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.delenv("PIP_AUDIT_CACHE_BUST", raising=False)
    monkeypatch.delenv("PIP_AUDIT_CACHE_TTL_HOURS", raising=False)
    return tmp_path / "cache"


# ─── Cache key contract ────────────────────────────────────────


def test_cache_key_changes_with_pip_freeze(isolated_cache, monkeypatch) -> None:
    """Env fingerprint, not just requirements.lock.

    If ``pip freeze`` output changes (a dev-extra got bumped, a
    transitive dep moved), the key MUST change so the next run
    re-audits.
    """
    m = _import_wrapper()

    with patch.object(m, "_pip_freeze", return_value=b"freeze-output-A\n"):
        key_a = m._compute_cache_key(py=sys.executable, ignores=[])
    with patch.object(m, "_pip_freeze", return_value=b"freeze-output-B\n"):
        key_b = m._compute_cache_key(py=sys.executable, ignores=[])
    assert key_a != key_b, "env drift must invalidate the cache"


def test_cache_key_changes_with_pip_audit_version(isolated_cache) -> None:
    """A pip-audit version bump (new vuln classes, OSV mapping change)
    invalidates even when env is identical."""
    m = _import_wrapper()

    with (
        patch.object(m, "_pip_freeze", return_value=b"identical-freeze\n"),
        patch.object(m, "_pip_audit_version", return_value=b"pip-audit 2.7.0\n"),
    ):
        key_old = m._compute_cache_key(py=sys.executable, ignores=[])
    with (
        patch.object(m, "_pip_freeze", return_value=b"identical-freeze\n"),
        patch.object(m, "_pip_audit_version", return_value=b"pip-audit 2.8.0\n"),
    ):
        key_new = m._compute_cache_key(py=sys.executable, ignores=[])
    assert key_old != key_new


def test_cache_key_changes_with_ignores(isolated_cache) -> None:
    """Adding/removing a CVE ignore changes the audit result, must
    invalidate."""
    m = _import_wrapper()

    with (
        patch.object(m, "_pip_freeze", return_value=b"f\n"),
        patch.object(m, "_pip_audit_version", return_value=b"v\n"),
    ):
        key_a = m._compute_cache_key(py=sys.executable, ignores=["CVE-1"])
        key_b = m._compute_cache_key(py=sys.executable, ignores=["CVE-1", "CVE-2"])
    assert key_a != key_b


def test_cache_key_is_stable_for_unordered_ignores(isolated_cache) -> None:
    """Re-ordering --ignore-vuln args MUST NOT bust the cache (the
    audit result is identical)."""
    m = _import_wrapper()

    with (
        patch.object(m, "_pip_freeze", return_value=b"f\n"),
        patch.object(m, "_pip_audit_version", return_value=b"v\n"),
    ):
        key_a = m._compute_cache_key(py=sys.executable, ignores=["CVE-A", "CVE-B"])
        key_b = m._compute_cache_key(py=sys.executable, ignores=["CVE-B", "CVE-A"])
    assert key_a == key_b, "ignores are canonicalised (sorted) before hashing"


# ─── Cache hit / miss behaviour ────────────────────────────────


def test_first_call_runs_real_audit_and_writes_token(isolated_cache) -> None:
    """No token exists → wrapper invokes the real audit. On rc=0 the
    green token is created so the next call short-circuits."""
    m = _import_wrapper()

    ran = {"count": 0}

    def _fake_real_audit(py, forwarded):
        ran["count"] += 1
        return 0

    with (
        patch.object(m, "_pip_freeze", return_value=b"f\n"),
        patch.object(m, "_pip_audit_version", return_value=b"v\n"),
        patch.object(m, "_run_real_audit", side_effect=_fake_real_audit),
    ):
        rc = m.main(["--ignore-vuln=CVE-FOO"])
    assert rc == 0
    assert ran["count"] == 1
    # Token written.
    tokens = list(isolated_cache.glob("*.green"))
    assert len(tokens) == 1


def test_second_call_with_same_env_is_cache_hit(isolated_cache) -> None:
    """Pre-existing green token under TTL → real audit NOT invoked."""
    m = _import_wrapper()
    ran = {"count": 0}

    def _fake_real_audit(py, forwarded):
        ran["count"] += 1
        return 0

    with (
        patch.object(m, "_pip_freeze", return_value=b"f\n"),
        patch.object(m, "_pip_audit_version", return_value=b"v\n"),
        patch.object(m, "_run_real_audit", side_effect=_fake_real_audit),
    ):
        # First call → real audit + writes token.
        m.main(["--ignore-vuln=CVE-FOO"])
        assert ran["count"] == 1
        # Second call with identical env → cache hit.
        rc = m.main(["--ignore-vuln=CVE-FOO"])
        assert rc == 0
        assert ran["count"] == 1, "real audit must NOT be invoked on cache hit"


def test_env_drift_invalidates_cache(isolated_cache) -> None:
    """Mutate ``pip freeze`` output (simulates a dev-extra version
    bump) → next call re-runs the real audit, even though the
    lockfile is unchanged."""
    m = _import_wrapper()
    ran = {"count": 0}

    def _fake_real_audit(py, forwarded):
        ran["count"] += 1
        return 0

    with (
        patch.object(m, "_pip_audit_version", return_value=b"v\n"),
        patch.object(m, "_run_real_audit", side_effect=_fake_real_audit),
    ):
        with patch.object(m, "_pip_freeze", return_value=b"freeze-v1\n"):
            m.main([])  # primes cache for v1
        assert ran["count"] == 1
        with patch.object(m, "_pip_freeze", return_value=b"freeze-v2\n"):
            m.main([])  # env drifted → re-runs
        assert ran["count"] == 2


def test_cache_bust_env_forces_real_audit(isolated_cache, monkeypatch) -> None:
    """``PIP_AUDIT_CACHE_BUST=1`` ignores any cache token."""
    m = _import_wrapper()
    ran = {"count": 0}

    def _fake_real_audit(py, forwarded):
        ran["count"] += 1
        return 0

    with (
        patch.object(m, "_pip_freeze", return_value=b"f\n"),
        patch.object(m, "_pip_audit_version", return_value=b"v\n"),
        patch.object(m, "_run_real_audit", side_effect=_fake_real_audit),
    ):
        m.main([])  # primes cache
        assert ran["count"] == 1
        monkeypatch.setenv("PIP_AUDIT_CACHE_BUST", "1")
        m.main([])  # bust → re-runs
        assert ran["count"] == 2


def test_stale_cache_is_re_tested(isolated_cache, monkeypatch) -> None:
    """A green token older than the TTL is treated as a cache miss.

    Catches the case where a new OSV CVE was published against a dep
    that hasn't been bumped - the TTL ensures we re-test every 48 h
    even if the venv is frozen.
    """
    m = _import_wrapper()
    ran = {"count": 0}

    def _fake_real_audit(py, forwarded):
        ran["count"] += 1
        return 0

    # Set a tiny TTL so we can rewind mtime past it.
    monkeypatch.setenv("PIP_AUDIT_CACHE_TTL_HOURS", "0.01")  # 36 s

    with (
        patch.object(m, "_pip_freeze", return_value=b"f\n"),
        patch.object(m, "_pip_audit_version", return_value=b"v\n"),
        patch.object(m, "_run_real_audit", side_effect=_fake_real_audit),
    ):
        m.main([])  # primes cache
        assert ran["count"] == 1
        # Rewind the token's mtime by 1 hour - well past the 36s TTL.
        token = next(isolated_cache.glob("*.green"))
        old = os.path.getmtime(token)
        os.utime(token, (old - 3600, old - 3600))
        m.main([])  # stale → re-runs
        assert ran["count"] == 2


def test_failing_audit_does_not_write_token(isolated_cache) -> None:
    """If pip-audit exits non-zero, no green token gets written - the
    next call MUST re-test (don't paper over a real CVE finding)."""
    m = _import_wrapper()
    ran = {"count": 0}

    def _failing_audit(py, forwarded):
        ran["count"] += 1
        return 1  # pip-audit found a vuln

    with (
        patch.object(m, "_pip_freeze", return_value=b"f\n"),
        patch.object(m, "_pip_audit_version", return_value=b"v\n"),
        patch.object(m, "_run_real_audit", side_effect=_failing_audit),
    ):
        rc = m.main([])
        assert rc == 1
        # No token written.
        assert list(isolated_cache.glob("*.green")) == []
        # Second call also runs the real audit.
        m.main([])
        assert ran["count"] == 2


# ─── CLI smoke ────────────────────────────────────────────────


def test_print_key_subcommand_is_pure(isolated_cache) -> None:
    """``--print-key`` reports the cache state without running pip-audit
    OR writing a token. Useful for debugging."""
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--print-key"],
        cwd=REPO_ROOT,
        env={**os.environ, "PIP_AUDIT_CACHE_DIR": str(isolated_cache)},
        capture_output=True,
        text=True,
        check=True,
    )
    assert "env-hash:" in proc.stdout
    assert "token:" in proc.stdout
    assert "exists:" in proc.stdout
    # --print-key must NOT create the cache dir or write a token.
    assert not any(isolated_cache.glob("*.green"))
