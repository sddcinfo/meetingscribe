#!/usr/bin/env python3
"""Guard: no broad file-level bandit-`S` suppression on SHIPPED code.

The security audit (`sddc repo audit security`) runs `ruff --select S` and reads
this repo's pyproject, so a per-file-ignore entry that ignores an `S` rule for a
`src/` or `containers/` glob would silently suppress every future subprocess /
TLS / bind finding in that file, not just today's validated-by-design ones. A
line-level suppression on the specific reviewed line is the required form for
shipped code (a new call still gets flagged); file-level `S` ignores are allowed
only for non-shipping code (tests, one-off scripts, benchmarks, dev tools).

This gate fails if any per-file-ignore pattern that can match a shipped path
carries an `S`-family code.
"""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path

# Directory prefixes whose contents never ship in the appliance / pod images.
# A file-level S ignore is allowed ONLY when its glob is confined to one of
# these; everything else (src/, containers/, an exact shipped path, or a
# repo-wide glob like ** / *.py) is treated as shipped and must use a line-level
# suppression.
_NON_SHIPPING_PREFIXES = ("tests/", "scripts/", "benchmarks/", "tools/")


def _is_shipped_pattern(pattern: str) -> bool:
    """True unless the glob is confined to a known non-shipping directory.

    Conservative by design: an unrecognized pattern is treated as shipped, so a
    new production glob with an S ignore fails the gate rather than slipping
    through.
    """
    return not pattern.startswith(_NON_SHIPPING_PREFIXES)


def _collect_per_file_ignores(data: dict) -> dict[str, list]:
    """Every per-file-ignore table ruff honors in pyproject, merged.

    ruff reads `[tool.ruff.lint.per-file-ignores]`,
    `[tool.ruff.lint.extend-per-file-ignores]`, and the legacy
    `[tool.ruff.per-file-ignores]`. A shipped-code S ignore in ANY of them would
    reach the audit lane, so the guard checks all three (a nested ruff.toml /
    .ruff.toml is out of scope: this repo configures ruff only in pyproject).
    """
    ruff = data.get("tool", {}).get("ruff", {})
    lint = ruff.get("lint", {})
    merged: dict[str, list] = {}
    for table in (
        lint.get("per-file-ignores", {}),
        lint.get("extend-per-file-ignores", {}),
        ruff.get("per-file-ignores", {}),
    ):
        for pattern, codes in table.items():
            merged.setdefault(pattern, []).extend(codes)
    return merged


def main() -> int:
    pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    pfi = _collect_per_file_ignores(data)

    violations: list[str] = []
    for pattern, codes in pfi.items():
        s_codes = [c for c in codes if c == "S" or (c.startswith("S") and c[1:2].isdigit())]
        if not s_codes:
            continue
        if _is_shipped_pattern(pattern):
            violations.append(f"  {pattern!r} ignores {s_codes} on shipped code")

    if violations:
        print("check_security_ignores: broad S-suppression on shipped code:")
        print("\n".join(violations))
        print(
            "\nUse a line-level suppression (noqa S###) on the reviewed line "
            "instead, so a future finding in the same file is still flagged. "
            "File-level S ignores are allowed only for tests/scripts/benchmarks/tools."
        )
        return 1
    print("check_security_ignores: no broad S-suppression on shipped code")
    return 0


if __name__ == "__main__":
    sys.exit(main())
