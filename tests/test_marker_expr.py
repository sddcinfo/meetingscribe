"""``scripts/_test_markers.unit_test_marker_expr`` contract tests.

The helper is the SINGLE source of truth for the pytest ``-m``
expression used by the pre-push smoke lane (``ci_local.py``) AND the
CI coverage gate (``run_coverage_gate.py``). Two architectural
invariants this file pins:

  1. **Collection equivalence** - the union of the two passes
     (``serial_only=False`` and ``serial_only=True``) selects exactly
     the same node-ids that the legacy single-pass marker string
     selected. No test that used to be in the gate falls out.

  2. **Mutual exclusion** - no node-id is collected by BOTH passes.
     The two slices are complementary; a test under ``--cov-append``
     would otherwise contribute coverage to the union twice (still
     correct, but signals a marker bug worth catching).

Also smoke-tests the CLI shape so ``scripts/_test_markers.py
--parallel|--serial`` keeps emitting an expression the shell snippets
in the plan file can interpolate.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
HELPER_PATH = REPO_ROOT / "scripts" / "_test_markers.py"

# Legacy single-pass expression - what ``run_coverage_gate.py`` used
# before the split. Hard-coded here on purpose: this test is the
# regression gate that proves the new union equals the old single
# pass. If the legacy expression ever changes, this test should fail
# until both the helper AND this constant are updated in lock-step.
_LEGACY_SINGLE_PASS_EXPR = (
    "not integration and not browser and not gb10 and not real_gb10 "
    "and not qemu_kvm and not qemu_tcg and not demo_smoke and not manual "
    "and not bootstrap_smoke"
)


def _import_helper():
    """Side-load ``scripts/_test_markers.py`` for direct function call.

    Adds ``scripts/`` to ``sys.path`` then imports - same shape the
    consumer scripts (``ci_local.py``, ``run_coverage_gate.py``) use
    when they run as ``python3 scripts/foo.py``.
    """
    scripts_dir = str(REPO_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import _test_markers

    return _test_markers


def _collect_nodeids(expr: str) -> set[str]:
    """Run ``pytest --collect-only -q`` with the given ``-m`` expression
    and return the set of selected node-ids.

    Uses ``-o addopts=""`` (mandatory per the helper's docstring) so
    the ``pyproject.toml`` default ``addopts`` doesn't layer another
    ``-m`` filter on top.
    """
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "tests/",
            "-o",
            "addopts=",
            "-m",
            expr,
            "--collect-only",
            "-q",
            "--no-header",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    # ``--collect-only -q`` prints one node-id per line; trailing
    # summary lines start with whitespace or are blank.
    nodeids: set[str] = set()
    for line in proc.stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        # Summary rows: "N tests collected", "no tests ran in 0.12s",
        # warnings blocks. Node-ids always contain "::" or end with .py.
        if "::" in stripped or stripped.endswith(".py"):
            nodeids.add(stripped)
    return nodeids


def test_helper_emits_expected_expressions() -> None:
    """Function-level shape: each branch wraps the base expression
    with the right serial gate."""
    m = _import_helper()
    para = m.unit_test_marker_expr(serial_only=False)
    ser = m.unit_test_marker_expr(serial_only=True)
    assert para.startswith("not serial and ")
    assert ser.startswith("serial and ")
    # Base set is identical in both - only the serial gate differs.
    assert para.removeprefix("not serial and ").strip() == _LEGACY_SINGLE_PASS_EXPR
    assert ser.removeprefix("serial and ").strip() == _LEGACY_SINGLE_PASS_EXPR


def test_cli_parallel_flag_emits_expression() -> None:
    """``scripts/_test_markers.py --parallel`` prints the expression
    on stdout. Used by every shell snippet in the plan file."""
    proc = subprocess.run(
        [sys.executable, str(HELPER_PATH), "--parallel"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip().startswith("not serial and ")


def test_cli_serial_flag_emits_expression() -> None:
    """``scripts/_test_markers.py --serial`` same idea, complementary slice."""
    proc = subprocess.run(
        [sys.executable, str(HELPER_PATH), "--serial"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip().startswith("serial and ")


def test_cli_requires_a_flag() -> None:
    """Neither ``--parallel`` nor ``--serial`` → argparse rejects."""
    proc = subprocess.run(
        [sys.executable, str(HELPER_PATH)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0


@pytest.mark.slow
def test_collection_union_equals_legacy_single_pass() -> None:
    """Pass-1 ∪ Pass-2 = legacy single-pass selection.

    This is the load-bearing regression gate for the two-pass
    refactor: every test that USED to run under the single legacy
    invocation must still run across the union of the two new passes.

    Slow-marked because each pytest --collect-only call walks the
    entire tests/ tree. Three calls total is still ~3-5 s on this
    repo, but it earns the marker so the inner-loop ``ci_local.py``
    smoke step doesn't pay it on every push.
    """
    m = _import_helper()
    parallel = _collect_nodeids(m.unit_test_marker_expr(serial_only=False))
    serial = _collect_nodeids(m.unit_test_marker_expr(serial_only=True))
    legacy = _collect_nodeids(_LEGACY_SINGLE_PASS_EXPR)

    union = parallel | serial
    missing = legacy - union
    extra = union - legacy
    assert not missing, (
        f"new two-pass shape DROPS {len(missing)} tests the legacy "
        f"single-pass would have run: {sorted(missing)[:5]}…"
    )
    assert not extra, (
        f"new two-pass shape ADDS {len(extra)} tests the legacy "
        f"single-pass would not have run: {sorted(extra)[:5]}…"
    )


@pytest.mark.slow
def test_passes_are_mutually_exclusive() -> None:
    """No node-id appears in both the parallel-safe and serial-only
    collections. (If it did, coverage --cov-append would still produce
    a correct union, but the duplicate execution wastes wall time and
    signals a stray ``@pytest.mark.serial`` on a test that doesn't
    actually need it.)"""
    m = _import_helper()
    parallel = _collect_nodeids(m.unit_test_marker_expr(serial_only=False))
    serial = _collect_nodeids(m.unit_test_marker_expr(serial_only=True))
    overlap = parallel & serial
    assert not overlap, (
        f"{len(overlap)} test(s) match BOTH 'not serial' and 'serial' "
        f"slices - impossible by construction, marker bug somewhere: "
        f"{sorted(overlap)[:5]}…"
    )
