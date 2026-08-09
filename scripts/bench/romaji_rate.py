#!/usr/bin/env python3
"""Count romaji-Japanese-mistagged-as-English segments in a meeting journal.

Walks a ``journal.jsonl`` and reports how many segments were tagged
``language=="en"`` BUT whose text looks like latin-script romaji
Japanese (per the heuristic in
``src/meeting_scribe/language_correction.py:_detect_romaji_japanese``).

Reusable across upgrade phases - Phase 0 captures a baseline rate,
Phase 1 (romaji-detector) re-runs against the same journal to confirm
the rate dropped, Phase 2 (transcriptions-endpoint) re-runs once more.

Output: JSON to stdout (or ``--out`` outside the repo per
``benchmarks/_bench_paths.py``).

Usage:
    python3 scripts/bench/romaji_rate.py meetings/<id>/journal.jsonl
    python3 scripts/bench/romaji_rate.py meetings/<id>/versions/<ts>__pre-reprocess/journal.jsonl
    python3 scripts/bench/romaji_rate.py PATH --out /data/.../romaji_rate.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from meeting_scribe.language_correction import _detect_romaji_japanese


def analyze(journal_path: Path) -> dict[str, object]:
    """Return romaji-rate metrics for one journal."""
    total = 0
    total_en = 0
    total_romaji_suspect = 0
    suspects: list[dict[str, object]] = []

    with journal_path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            text = str(event.get("text") or "").strip()
            if not text:
                continue
            total += 1
            lang = str(event.get("language") or "").lower()
            if lang != "en":
                continue
            total_en += 1
            if _detect_romaji_japanese(text):
                total_romaji_suspect += 1
                suspects.append(
                    {
                        "segment_id": event.get("segment_id"),
                        "start_ms": event.get("start_ms"),
                        "text": text,
                    }
                )

    rate = (total_romaji_suspect / total_en) if total_en else 0.0
    return {
        "journal_path": str(journal_path),
        "total_segments": total,
        "total_en_segments": total_en,
        "total_romaji_suspect": total_romaji_suspect,
        "romaji_rate": round(rate, 4),
        "suspects": suspects,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("journal", type=Path, help="Path to journal.jsonl")
    p.add_argument(
        "--out",
        type=Path,
        default=None,
        help=(
            "Optional output path for the JSON result. Must live outside "
            "the repo per benchmarks/_bench_paths.py - typically under "
            "/data/meeting-scribe-fixtures/bench-runs/<track>/."
        ),
    )
    p.add_argument(
        "--no-suspects",
        action="store_true",
        help="Omit the suspects array from the output (just totals + rate)",
    )
    args = p.parse_args(argv)

    if not args.journal.exists():
        print(f"error: journal not found: {args.journal}", file=sys.stderr)
        return 1

    result = analyze(args.journal)
    if args.no_suspects:
        result.pop("suspects", None)

    payload = json.dumps(result, indent=2, ensure_ascii=False)

    if args.out:
        # romaji_rate outputs are tiny (one JSON per meeting, <2KB),
        # not heavy bench data - so we don't enforce the offline-path
        # rule. They live under benchmarks/results/ alongside the
        # other Phase-0 baseline artifacts.
        out_path = Path(args.out).expanduser().resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(payload)
        print(f"wrote {out_path}", file=sys.stderr)
    print(payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
