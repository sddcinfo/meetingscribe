#!/usr/bin/env python3
"""Canonical pytest ``-m`` expression for the unit suite.

Single source of truth used by BOTH ``scripts/run_coverage_gate.py``
and ``scripts/ci_local.py``. Every pytest invocation that filters the
unit slice (i.e. excludes integration / browser / hardware / etc.
markers) builds its expression here - never inline, never repeated.

Why this lives in ``scripts/`` and not under ``src/meeting_scribe/``:
the two consumer scripts are invoked directly as ``python3
scripts/foo.py``. They never ``import meeting_scribe`` from their own
top level (the package is editable-installed and only available to
subprocesses they spawn). Python prepends the directory of the
launched script to ``sys.path[0]``, so ``scripts/`` is on path when
they run - sibling-script imports "just work" with no shim. Moving
this helper under ``src/meeting_scribe/`` would force every standalone
consumer to add a ``PYTHONPATH=src`` bootstrap before its own first
import line.

Two surfaces:

1. **In-process sibling import** (the scripts themselves)::

       from _test_markers import unit_test_marker_expr

2. **Shell-level expression emission** (operators + audit snippets).
   Run this file as a CLI so shell snippets work from the repo root
   without ``PYTHONPATH=scripts`` or ``sys.path`` shims::

       .venv/bin/python scripts/_test_markers.py --parallel
       .venv/bin/python scripts/_test_markers.py --serial
"""

from __future__ import annotations

import argparse
import sys

# Base exclusion set - every marker that excludes a test from the
# unit slice (integration tests need a server, browser tests need
# chromium, GB10 / qemu / real_gb10 are hardware-bound, manual is
# human-only). Mirrors the markers declared in
# ``pyproject.toml`` ``[tool.pytest.ini_options].markers``.
_BASE = (
    "not integration and not browser and not gb10 and not real_gb10 "
    "and not qemu_kvm and not qemu_tcg and not demo_smoke and not manual "
    "and not bootstrap_smoke"
)


def unit_test_marker_expr(*, serial_only: bool = False) -> str:
    """Build the canonical pytest ``-m`` expression for the unit suite.

    ``serial_only=False`` (default): the parallel-safe slice - every
    unit test EXCEPT those tagged ``@pytest.mark.serial``. This is
    what an ``xdist -n auto`` invocation would run.

    ``serial_only=True``: the complementary slice - only the
    ``@pytest.mark.serial``-tagged tests. Run on a single worker. The
    union of the two slices equals the legacy single-pass selection.

    Callers MUST pair this with ``-o addopts=""`` on the pytest argv
    so the ``pyproject.toml`` ``addopts = -m '…'`` default doesn't
    layer another ``-m`` filter on top - which would intersect with
    this one and silently select the wrong test set.
    """
    return f"{'serial' if serial_only else 'not serial'} and {_BASE}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument(
        "--parallel",
        action="store_true",
        help="Emit the marker expression for parallel-safe tests.",
    )
    group.add_argument(
        "--serial",
        action="store_true",
        help="Emit the marker expression for serial-only tests.",
    )
    args = parser.parse_args()
    print(unit_test_marker_expr(serial_only=args.serial))
    return 0


if __name__ == "__main__":
    sys.exit(main())
