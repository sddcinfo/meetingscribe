#!/usr/bin/env python3
"""30-day retention sweep for eval-out/ - Phase 0.7 of the JA↔EN
translation-quality plan.

The harness at scripts/eval/judge_translation.py writes per-judge
JSONLs + summary.json under eval-out/<meeting>/<tag>/. With external
judges enabled, those JSONLs can carry redacted-but-still-meeting-
adjacent text. The privacy posture (docs/eval-privacy.md) commits us
to a 30-day local-retention sweep.

Invocation::

    python scripts/eval/sweep_eval_out.py
    python scripts/eval/sweep_eval_out.py --max-age-days 30 --dry-run
    python scripts/eval/sweep_eval_out.py --root /custom/eval-out

The sweep is conservative: it only removes ``<tag>`` dirs whose mtime
is older than the cutoff. Per-meeting parent dirs are pruned only
when fully empty.
"""

from __future__ import annotations

import argparse
import shutil
import sys
import time
from pathlib import Path


def sweep_eval_out(
    root: Path, *, max_age_days: float = 30.0, dry_run: bool = False
) -> tuple[list[Path], list[Path]]:
    """Walk root and remove ``<meeting>/<tag>/`` directories whose
    mtime is older than max_age_days.

    Returns (removed_tags, pruned_meetings). When dry_run, returns
    what would-be-removed without touching the disk.
    """
    removed: list[Path] = []
    pruned: list[Path] = []
    if not root.is_dir():
        return removed, pruned

    cutoff = time.time() - max_age_days * 86400.0
    for meeting_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        tag_dirs = sorted(p for p in meeting_dir.iterdir() if p.is_dir())
        removed_here: list[Path] = []
        kept_here: list[Path] = []
        for tag_dir in tag_dirs:
            try:
                mtime = tag_dir.stat().st_mtime
            except OSError:
                kept_here.append(tag_dir)
                continue
            if mtime < cutoff:
                if not dry_run:
                    shutil.rmtree(tag_dir, ignore_errors=True)
                removed_here.append(tag_dir)
            else:
                kept_here.append(tag_dir)
        removed.extend(removed_here)
        # Prune the per-meeting parent if it would end up empty after
        # the (real or simulated) removals. Without the kept_here check
        # dry-run would never report a prune.
        if removed_here and not kept_here:
            if not dry_run:
                try:
                    meeting_dir.rmdir()
                except OSError:
                    continue
            pruned.append(meeting_dir)
    return removed, pruned


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        default=str(Path(__file__).resolve().parent.parent.parent / "eval-out"),
        help="eval-out/ root (default: repo's eval-out/)",
    )
    parser.add_argument(
        "--max-age-days",
        type=float,
        default=30.0,
        help="Remove tag dirs older than this many days (default 30).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would be removed without touching disk.",
    )
    args = parser.parse_args()

    root = Path(args.root)
    removed, pruned = sweep_eval_out(root, max_age_days=args.max_age_days, dry_run=args.dry_run)
    prefix = "(dry-run) " if args.dry_run else ""
    print(f"{prefix}sweep eval-out at {root}: cutoff={args.max_age_days}d")
    print(f"  removed {len(removed)} tag dir(s)")
    for p in removed:
        print(f"    - {p.relative_to(root) if p.is_relative_to(root) else p}")
    print(f"  pruned {len(pruned)} empty meeting dir(s)")
    for p in pruned:
        print(f"    - {p.relative_to(root) if p.is_relative_to(root) else p}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
