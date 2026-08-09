"""Cross-process lost-update guard for ``_save_settings_override``.

Without the ``fcntl.flock`` wrapper added 2026-05-28, two processes
each racing through read-modify-rename would each overwrite the other's
unrelated keys (each merges into a stale snapshot then renames the full
file). The corruption was invisible - JSON stayed valid - but updates
silently vanished.

This test is the regression gate. Two worker processes each increment
their OWN counter key (``proc_a`` and ``proc_b``) ``ITERATIONS`` times.
After both finish, the merged file MUST contain both counters at the
expected value. Any lost-update would manifest as a counter below the
iteration count.
"""

from __future__ import annotations

import json
import multiprocessing as _mp
from pathlib import Path

import pytest

import meeting_scribe.server_support.settings_store as store

# Module-level: every test here forks sibling processes that race on
# the SAME settings.json. Running them under pytest-xdist's worker pool
# means multiple unrelated test invocations would contend on the same
# tmp_path. Tag the whole module ``serial`` so the parallel-safe pass
# excludes it and the serial-only pass runs it on a single worker.
pytestmark = pytest.mark.serial

# A fork CONTEXT - NOT a global ``set_start_method("fork", force=True)``.
# The earlier global mutation leaked the fork start-method to every
# other test in the same pytest process; tests like
# ``test_audio_writer_process.py::test_double_start`` (which spawn an
# AudioWriterProcess) hung under it (observed under coverage
# 2026-05-28). A context gives these tests fork semantics locally
# without touching the process-global default. Fork is required here
# because the workers inherit the monkeypatched ``store`` module state
# (SETTINGS_OVERRIDE_FILE etc.) from the parent - spawn would re-import
# a clean module and lose the per-test override.
_FORK_CTX = _mp.get_context("fork")


ITERATIONS = 200


def _worker(target_path: Path, counter_key: str, iterations: int) -> None:
    """Run inside each subprocess. Increments ``counter_key`` ``iterations`` times."""
    # Both processes share the same SETTINGS_OVERRIDE_FILE override.
    store.SETTINGS_OVERRIDE_FILE = target_path
    store._settings_cache = None  # the child inherited a possibly-stale cache
    store._settings_cache_mtime = 0.0
    store._legacy_migration_attempted = True  # skip migration noise
    for i in range(iterations):
        # Read-merge-rename. The flock guarantees the read inside save
        # is post-image of any prior writer, so increments don't get lost.
        current = store._load_settings_override()
        existing = current.get(counter_key, 0)
        store._save_settings_override({counter_key: existing + 1})


def test_concurrent_writers_lose_no_updates(tmp_path: Path, monkeypatch) -> None:
    """Two processes incrementing disjoint counters must both reach ITERATIONS.

    Pre-flock this test fails - typical observation was one counter at
    ITERATIONS and the other anywhere from ~5 to ITERATIONS-10 depending
    on luck. With the flock, both deterministically reach ITERATIONS.
    """
    settings_path = tmp_path / "settings.json"
    monkeypatch.setattr(store, "SETTINGS_OVERRIDE_FILE", settings_path)
    monkeypatch.setattr(store, "_settings_cache", None)
    monkeypatch.setattr(store, "_settings_cache_mtime", 0.0)
    monkeypatch.setattr(store, "_legacy_migration_attempted", True)

    # Pre-create the file so both children see a stable starting state.
    settings_path.write_text("{}\n")

    p_a = _FORK_CTX.Process(target=_worker, args=(settings_path, "proc_a", ITERATIONS))
    p_b = _FORK_CTX.Process(target=_worker, args=(settings_path, "proc_b", ITERATIONS))
    p_a.start()
    p_b.start()
    p_a.join(timeout=120)
    p_b.join(timeout=120)
    assert p_a.exitcode == 0, f"worker A failed: exitcode={p_a.exitcode}"
    assert p_b.exitcode == 0, f"worker B failed: exitcode={p_b.exitcode}"

    final = json.loads(settings_path.read_text())
    # Both keys present, both at exactly ITERATIONS - no lost updates.
    assert final.get("proc_a") == ITERATIONS, (
        f"proc_a lost updates: got {final.get('proc_a')}, expected {ITERATIONS}"
    )
    assert final.get("proc_b") == ITERATIONS, (
        f"proc_b lost updates: got {final.get('proc_b')}, expected {ITERATIONS}"
    )


def test_concurrent_writers_produce_valid_json(tmp_path: Path, monkeypatch) -> None:
    """Weaker but complementary: even under contention the file always
    parses. Catches any future regression that breaks the atomic-rename
    invariant (e.g. someone replacing ``tmp.replace(target)`` with a
    direct ``target.write_text``)."""
    settings_path = tmp_path / "settings.json"
    monkeypatch.setattr(store, "SETTINGS_OVERRIDE_FILE", settings_path)
    monkeypatch.setattr(store, "_settings_cache", None)
    monkeypatch.setattr(store, "_settings_cache_mtime", 0.0)
    monkeypatch.setattr(store, "_legacy_migration_attempted", True)
    settings_path.write_text("{}\n")

    p_a = _FORK_CTX.Process(target=_worker, args=(settings_path, "x", 100))
    p_b = _FORK_CTX.Process(target=_worker, args=(settings_path, "y", 100))
    p_a.start()
    p_b.start()
    p_a.join(timeout=60)
    p_b.join(timeout=60)
    assert p_a.exitcode == 0
    assert p_b.exitcode == 0

    # Must parse as JSON - flock + atomic rename guarantees this.
    data = json.loads(settings_path.read_text())
    assert isinstance(data, dict)


def test_save_override_with_no_concurrent_writers_works(tmp_path: Path, monkeypatch) -> None:
    """Smoke: the flock path doesn't break the single-writer case."""
    settings_path = tmp_path / "settings.json"
    monkeypatch.setattr(store, "SETTINGS_OVERRIDE_FILE", settings_path)
    monkeypatch.setattr(store, "_settings_cache", None)
    monkeypatch.setattr(store, "_settings_cache_mtime", 0.0)
    monkeypatch.setattr(store, "_legacy_migration_attempted", True)

    store._save_settings_override({"k1": "v1"})
    store._save_settings_override({"k2": "v2"})
    final = json.loads(settings_path.read_text())
    assert final == {"k1": "v1", "k2": "v2"}


@pytest.mark.parametrize("iterations", [10, 50])
def test_flock_under_partial_contention(tmp_path: Path, monkeypatch, iterations: int) -> None:
    """Quick variants to catch flock backoff bugs at different scales."""
    settings_path = tmp_path / "settings.json"
    monkeypatch.setattr(store, "SETTINGS_OVERRIDE_FILE", settings_path)
    monkeypatch.setattr(store, "_settings_cache", None)
    monkeypatch.setattr(store, "_settings_cache_mtime", 0.0)
    monkeypatch.setattr(store, "_legacy_migration_attempted", True)
    settings_path.write_text("{}\n")

    p_a = _FORK_CTX.Process(target=_worker, args=(settings_path, "a", iterations))
    p_b = _FORK_CTX.Process(target=_worker, args=(settings_path, "b", iterations))
    p_a.start()
    p_b.start()
    p_a.join(timeout=60)
    p_b.join(timeout=60)
    final = json.loads(settings_path.read_text())
    assert final["a"] == iterations
    assert final["b"] == iterations
