"""Bucket ASR error rates by utterance duration.

Joins one or more asr_accuracy_latency result JSONs (per_sample ids) with the
fixture manifest's duration_seconds and prints mean/median error per duration
bucket. Informational input to the ASR buffer-shrink decision: if error rises
sharply on short utterances, a smaller streaming buffer costs accuracy.

Usage:
    python scripts/asr_duration_buckets.py RESULT_JSON [RESULT_JSON ...]
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
MANIFEST = REPO_ROOT / "benchmarks" / "fixtures" / "meeting_consolidation" / "MANIFEST.yaml"

BUCKETS = [(0.0, 5.0), (5.0, 8.0), (8.0, 12.0), (12.0, 30.0)]


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("results", nargs="+", type=Path)
    args = p.parse_args()

    durations = {
        e["id"]: e.get("duration_seconds") for e in yaml.safe_load(MANIFEST.read_text())["samples"]
    }

    rows: list[tuple[str, float, float, float]] = []  # lang, duration, error, latency
    for path in args.results:
        data = json.loads(path.read_text())
        for s in data["per_sample"]:
            dur = durations.get(s["id"])
            if dur is None:
                continue
            rows.append((s["language"], dur, s["error_rate"], s["total_ms"]))

    for lang in sorted({r[0] for r in rows}):
        print(f"\n{lang}  (metric: {'cer' if lang == 'ja' else 'wer'})")
        print(f"  {'bucket':>10} | {'n':>4} | {'mean err':>8} | {'median err':>10} | {'p50 ms':>7}")
        for lo, hi in BUCKETS:
            sel = [r for r in rows if r[0] == lang and lo <= r[1] < hi]
            if not sel:
                continue
            errs = [r[2] for r in sel]
            lats = [r[3] for r in sel]
            print(
                f"  {f'{lo:.0f}-{hi:.0f}s':>10} | {len(sel):>4} | "
                f"{statistics.mean(errs):>8.4f} | {statistics.median(errs):>10.4f} | "
                f"{statistics.median(lats):>7.0f}"
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
