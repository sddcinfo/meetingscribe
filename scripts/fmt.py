#!/usr/bin/env python
"""Apply ``ruff format`` to ``src/`` and ``tests/`` with the repo's pinned ruff.

The pre-push lint lane runs ``ruff format --check src/ tests/``
(``scripts/ci_local.py``); this is its fix counterpart. It resolves the same
venv-pinned ruff so a format pass here produces exactly what the gate expects,
rather than whatever ``ruff`` happens to be on PATH.

    python3 scripts/fmt.py            # format src/ + tests/
    python3 scripts/fmt.py --check    # check only (mirrors the gate)
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _ruff() -> str:
    candidate = ROOT / ".venv" / "bin" / "ruff"
    return str(candidate) if candidate.exists() else "ruff"


def main() -> int:
    argv = [_ruff(), "format", "src/", "tests/"]
    if "--check" in sys.argv[1:]:
        argv.append("--check")
    return subprocess.call(argv, cwd=ROOT)


if __name__ == "__main__":
    raise SystemExit(main())
