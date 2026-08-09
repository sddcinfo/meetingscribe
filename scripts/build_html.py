#!/usr/bin/env python3
"""Assemble static/dist/index.html from ordered fragments under static/index/.

index.html is too large to keep as a single file under the house line ceiling,
so it is authored as fragments ``static/index/NN-*.html`` (concatenated in
filename order) and built into ``static/dist/index.html``, which the page cache
serves. The built file lives under ``dist/`` (a generated artifact) and is
committed so a fresh checkout and CI need no build step to serve the page.

  * ``--mode build`` -- write ``static/dist/index.html`` = concat(fragments).
  * ``--mode check`` -- assert the committed built file matches concat(fragments),
    ignoring the ``/css/dist/...?v=`` cache-bust hash. ``build_css.py`` owns that
    hash and rewrites it in the built file *after* this step, so the freshness
    check masks it to avoid fighting build_css. Run build_html BEFORE build_css.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
FRAG_DIR = REPO_ROOT / "static" / "index"
OUT = REPO_ROOT / "static" / "dist" / "index.html"

# Strip the build_css-managed cache-bust stamp on dist CSS links so the
# freshness check compares structure, not the hash build_css owns.
_CACHEBUST_RE = re.compile(r"(css/dist/[^\"'?]+)\?v=[0-9a-fA-F]+")


def _fragments() -> list[Path]:
    return sorted(FRAG_DIR.glob("*.html"))


def _assemble() -> str:
    return "".join(f.read_text(encoding="utf-8") for f in _fragments())


def _mask(text: str) -> str:
    return _CACHEBUST_RE.sub(r"\1", text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["build", "check"], default="build")
    args = parser.parse_args(argv)

    frags = _fragments()
    if not frags:
        print(f"build_html.py: no fragments under {FRAG_DIR}", file=sys.stderr)
        return 1
    assembled = _assemble()

    if args.mode == "build":
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text(assembled, encoding="utf-8")
        print(
            f"build_html.py --mode build: wrote {OUT.relative_to(REPO_ROOT)} from {len(frags)} fragment(s)"
        )
        return 0

    # check
    if not OUT.exists():
        print(f"build_html.py --mode check: missing {OUT.relative_to(REPO_ROOT)}", file=sys.stderr)
        return 1
    if _mask(OUT.read_text(encoding="utf-8")) != _mask(assembled):
        print(
            "build_html.py --mode check: static/dist/index.html is stale vs static/index/*.html\n"
            "  run: python3 scripts/build_html.py --mode build",
            file=sys.stderr,
        )
        return 1
    print(f"build_html.py --mode check: index.html fresh ({len(frags)} fragment(s))")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
