"""Tests for scripts/eval/sweep_eval_out.py - Phase 0.7 of the JA↔EN
translation-quality plan. Privacy commitment from
docs/eval-privacy.md: external-judge artifacts get swept after 30
days. These tests pin the sweep semantics.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import time
from pathlib import Path

import pytest


@pytest.fixture(scope="module")
def sw():
    script = Path(__file__).resolve().parent.parent / "scripts" / "eval" / "sweep_eval_out.py"
    spec = importlib.util.spec_from_file_location("sweep_eval_out", script)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["sweep_eval_out"] = mod
    spec.loader.exec_module(mod)
    yield mod
    sys.modules.pop("sweep_eval_out", None)


def _seed(root: Path, meeting: str, tag: str, *, age_days: float) -> Path:
    d = root / meeting / tag
    d.mkdir(parents=True)
    (d / "summary.json").write_text("{}")
    stale = time.time() - age_days * 86400.0
    os.utime(d, (stale, stale))
    return d


def test_sweep_removes_only_old_tag_dirs(sw, tmp_path):
    root = tmp_path / "eval-out"
    old1 = _seed(root, "m1", "old1", age_days=40)
    old2 = _seed(root, "m1", "old2", age_days=35)
    fresh = _seed(root, "m1", "fresh", age_days=1)
    removed, pruned = sw.sweep_eval_out(root, max_age_days=30.0)
    assert set(removed) == {old1, old2}
    assert not old1.exists()
    assert not old2.exists()
    assert fresh.exists()
    # m1 still has fresh inside → not pruned.
    assert (root / "m1").exists()
    assert pruned == []


def test_sweep_prunes_empty_meeting_dirs(sw, tmp_path):
    root = tmp_path / "eval-out"
    _seed(root, "m-all-stale", "stale1", age_days=60)
    _seed(root, "m-all-stale", "stale2", age_days=60)
    removed, pruned = sw.sweep_eval_out(root, max_age_days=30.0)
    assert len(removed) == 2
    assert (root / "m-all-stale") in pruned
    assert not (root / "m-all-stale").exists()


def test_sweep_dry_run_touches_nothing(sw, tmp_path):
    root = tmp_path / "eval-out"
    stale = _seed(root, "m", "stale", age_days=60)
    removed, pruned = sw.sweep_eval_out(root, max_age_days=30.0, dry_run=True)
    assert removed == [stale]
    assert stale.exists()  # not actually removed
    assert pruned == [root / "m"]
    assert (root / "m").exists()  # not actually pruned either


def test_sweep_handles_missing_root_gracefully(sw, tmp_path):
    """An absent eval-out/ is fine - fresh dev installs hit this
    case on the first CI lane invocation."""
    removed, pruned = sw.sweep_eval_out(tmp_path / "nonexistent", max_age_days=30.0)
    assert removed == []
    assert pruned == []


def test_sweep_keeps_fresh_dirs_when_one_meeting_has_mixed_ages(sw, tmp_path):
    root = tmp_path / "eval-out"
    keep = _seed(root, "m-mixed", "keep", age_days=10)
    purge = _seed(root, "m-mixed", "purge", age_days=60)
    removed, pruned = sw.sweep_eval_out(root, max_age_days=30.0)
    assert removed == [purge]
    assert keep.exists()
    assert (root / "m-mixed").exists()
    assert pruned == []
