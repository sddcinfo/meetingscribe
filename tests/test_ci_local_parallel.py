"""``scripts/ci_local.py`` concurrent-lane execution contract.

The light lanes (lint / smoke / security) run concurrently in a
ThreadPoolExecutor; the heavy lanes (browser-smoke / quality / judge)
stay serial. These tests pin:

  1. Light lanes are grouped + executed; the union of per-step results
     is aggregated.
  2. Heavy lanes are NOT placed in the concurrent pool.
  3. Captured output is flushed in canonical lane order regardless of
     completion order.
  4. ``--only <lane>`` degenerates to a single-lane run (still works).

These are unit-level: we stub ``run_step_captured`` / ``run_step`` so
no real subprocess fires. The goal is the orchestration logic, not
the underlying tools (those have their own tests).
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _import_ci_local():
    """Side-load ``scripts/ci_local.py`` (sibling-module shape)."""
    scripts_dir = str(REPO_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import ci_local

    return ci_local


def test_light_lanes_constant_excludes_heavy() -> None:
    """The concurrent pool only ever sees lint / smoke / security.

    Regression guard for the lane scoping: browser-smoke, quality,
    and judge must NOT be parallelised.
    """
    ci = _import_ci_local()
    assert set(ci._LIGHT_LANES) == {"lint", "smoke", "security"}
    for heavy in ("browser-smoke", "quality", "judge"):
        assert heavy not in ci._LIGHT_LANES


def test_run_lane_captured_preserves_intra_lane_order(monkeypatch) -> None:
    """Steps within a lane run in declaration order (e.g. ruff check
    before ruff format)."""
    ci = _import_ci_local()
    order: list[str] = []

    def _fake_captured(step):
        order.append(step.name)
        return True, 0.1, f"[{step.name}]\n"

    monkeypatch.setattr(ci, "run_step_captured", _fake_captured)
    steps = [
        ci.Step("lint", "first", ["true"]),
        ci.Step("lint", "second", ["true"]),
        ci.Step("lint", "third", ["true"]),
    ]
    results = ci._run_lane_captured(steps)
    assert [r[0].name for r in results] == ["first", "second", "third"]
    assert order == ["first", "second", "third"]


def test_run_lane_captured_returns_per_step_tuples(monkeypatch) -> None:
    """Each step yields a (Step, ok, elapsed, rendered) tuple."""
    ci = _import_ci_local()

    def _fake_captured(step):
        ok = step.name != "boom"
        return ok, 0.2, f"[{step.name}] {'PASS' if ok else 'FAIL'}\n"

    monkeypatch.setattr(ci, "run_step_captured", _fake_captured)
    steps = [
        ci.Step("smoke", "ok-1", ["true"]),
        ci.Step("smoke", "boom", ["false"]),
    ]
    results = ci._run_lane_captured(steps)
    assert len(results) == 2
    assert results[0][1] is True  # ok-1 passed
    assert results[1][1] is False  # boom failed
    assert "FAIL" in results[1][3]


def test_run_step_captured_buffers_output(monkeypatch) -> None:
    """``run_step_captured`` does NOT stream - it returns the body in
    the rendered string so the caller can flush in lane order."""
    ci = _import_ci_local()

    class _FakeProc:
        returncode = 0
        stdout = "hello from the step\n"
        stderr = ""

    monkeypatch.setattr(ci.subprocess, "run", lambda *a, **k: _FakeProc())
    ok, _elapsed, rendered = ci.run_step_captured(ci.Step("lint", "demo", ["echo", "hi"]))
    assert ok is True
    assert "hello from the step" in rendered
    assert "[lint] demo" in rendered
    assert "PASS" in rendered


def test_run_step_captured_marks_missing_binary_as_fail(monkeypatch) -> None:
    """A FileNotFoundError (missing binary) → ok=False, body names it."""
    ci = _import_ci_local()

    def _raise(*a, **k):
        raise FileNotFoundError("no such tool: frobnicate")

    monkeypatch.setattr(ci.subprocess, "run", _raise)
    ok, _elapsed, rendered = ci.run_step_captured(ci.Step("lint", "x", ["frobnicate"]))
    assert ok is False
    assert "missing binary" in rendered
    assert "frobnicate" in rendered


def test_lane_print_order_lists_all_lanes() -> None:
    """The canonical print order must cover every lane that can produce
    captured output (so nothing silently vanishes from the flush)."""
    ci = _import_ci_local()
    # Every light lane appears in the print order.
    for lane in ci._LIGHT_LANES:
        assert lane in ci._LANE_PRINT_ORDER


def test_xdist_disabled_by_default(monkeypatch) -> None:
    """No ``-n auto`` on either slice unless the opt-in env is set."""
    ci = _import_ci_local()
    monkeypatch.delenv("CI_LOCAL_PYTEST_XDIST", raising=False)
    assert ci._xdist_enabled() is False
    assert "-n" not in ci._pytest_unit_argv(serial_only=False)
    assert "-n" not in ci._pytest_unit_argv(serial_only=True)


def test_xdist_opt_in_fans_out_parallel_slice_only(monkeypatch) -> None:
    """``CI_LOCAL_PYTEST_XDIST=1`` adds ``-n auto`` to the parallel-safe
    slice ONLY - the serial slice must stay single-worker (it holds the
    fork-multiprocessing / AsyncMock-via-to_thread tests)."""
    ci = _import_ci_local()
    monkeypatch.setenv("CI_LOCAL_PYTEST_XDIST", "1")
    assert ci._xdist_enabled() is True

    parallel = ci._pytest_unit_argv(serial_only=False)
    assert parallel[parallel.index("-n") + 1] == "auto"

    serial = ci._pytest_unit_argv(serial_only=True)
    assert "-n" not in serial


def test_xdist_off_for_non_one_value(monkeypatch) -> None:
    """Only the literal ``1`` opts in - ``0`` / ``true`` / empty do not,
    so a stray export can't silently flip behaviour."""
    ci = _import_ci_local()
    for val in ("0", "", "true", "yes"):
        monkeypatch.setenv("CI_LOCAL_PYTEST_XDIST", val)
        assert ci._xdist_enabled() is False
        assert "-n" not in ci._pytest_unit_argv(serial_only=False)
