#!/usr/bin/env python3
"""Guard: meeting-tree paths must go through the privacy-aware resolver.

Privacy Mode (ephemeral meetings) only holds if EVERY meeting-tree path is
resolved through ``runtime/ephemeral.py:meeting_root`` so it can be
redirected to a wiped scratch tree. Constructing ``…_meetings_dir / <id>``
directly anywhere else silently bypasses the redirect and leaks
meeting-derived data to the durable tree even with Privacy Mode on.

This trips iff any module under ``src/meeting_scribe/`` (other than the
resolver itself) joins an instance ``_meetings_dir`` attribute with ``/``.
Read-side CLIs use a local ``meetings_dir`` config var (no underscore) and
are intentionally not matched - they only ever read the durable tree.

Stdlib-only; mirrors the other ``scripts/check_*.py`` validators.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "meeting_scribe"
ALLOWED = {SRC / "runtime" / "ephemeral.py"}

# Matches ``self._meetings_dir /``, ``storage._meetings_dir /`` etc. - an
# instance ``_meetings_dir`` attribute used in a path join.
PATTERN = re.compile(r"_meetings_dir\s*/")


def main() -> int:
    violations: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        if path in ALLOWED:
            continue
        for lineno, line in enumerate(path.read_text().splitlines(), start=1):
            if PATTERN.search(line):
                rel = path.relative_to(ROOT)
                violations.append(f"{rel}:{lineno}: {line.strip()}")

    if violations:
        print("check_ephemeral_resolver: meeting-tree path bypasses the resolver.")
        print("Use runtime.ephemeral.meeting_root(meeting_id, <durable_root>) instead")
        print("so Privacy Mode can redirect the path to scratch. Offenders:")
        for v in violations:
            print(f"  {v}")
        return 1
    print("check_ephemeral_resolver: OK - all meeting-tree paths go through the resolver.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
