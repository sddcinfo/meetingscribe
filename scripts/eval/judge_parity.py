"""Parity-gate math for ``judge_translation.py compare --parity``.

Extracted to a sibling module for the same reason ``judge_segments.py``
was: keeping ``judge_translation.py`` under the 1000-line ceiling. Pure
functions only - no CLI, no argparse - so both the script and tests can
drive it directly.

Gate-T (``judge_translation.py``'s stock ``compare``) is a strict
*improvement* gate: the candidate must beat baseline by a fixed margin
with zero per-segment regressions. Parity answers a different question -
"is this candidate close enough to ship as a lateral move" (a cheaper
model, a different endpoint, a quantization change) - so it allows a
small, bounded regression RATE instead of zero tolerance, and requires a
minimum fraction of segments to be scoreable on both sides before
trusting the verdict at all.
"""

from __future__ import annotations

import hashlib
import json
import statistics
from pathlib import Path
from typing import Any

DEFAULT_PARITY_THRESHOLDS: dict[str, float] = {
    "comet_kiwi_mean_delta_floor": -0.03,
    "rubric_mean_delta_floor": -0.5,
    "comet_kiwi_per_segment_regression_floor": -0.10,
    "rubric_per_segment_regression_floor": -1.5,
    "max_regression_rate": 0.05,
    "min_judge_coverage": 0.90,
}


def _mean(xs: list[float]) -> float:
    return statistics.fmean(xs) if xs else 0.0


def load_parity_thresholds(path: Path) -> dict[str, float]:
    """Read the parity threshold config at ``path``, writing the
    defaults there first if it doesn't exist yet - so a first run is
    self-documenting and later runs can hand-tune the file in place."""
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(DEFAULT_PARITY_THRESHOLDS, indent=2) + "\n")
    return json.loads(path.read_text())


def _load_jsonl_by_segment(path: Path) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if not path.exists():
        return out
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        sid = obj.get("segment_id")
        if sid:
            out[sid] = obj
    return out


def _comet_segment_scores(path: Path) -> dict[str, float]:
    out: dict[str, float] = {}
    for sid, obj in _load_jsonl_by_segment(path).items():
        v = (obj or {}).get("score")
        if isinstance(v, (int, float)):
            out[sid] = float(v)
    return out


def _rubric_segment_means(path: Path) -> dict[str, float]:
    axes = ("faithfulness", "fluency", "terminology", "usability")
    out: dict[str, float] = {}
    for sid, obj in _load_jsonl_by_segment(path).items():
        s = (obj or {}).get("scores") or {}
        vals = [v for v in (s.get(a) for a in axes) if isinstance(v, (int, float))]
        if vals:
            out[sid] = _mean(vals)
    return out


def _matched_deltas(
    baseline: dict[str, float], candidate: dict[str, float]
) -> tuple[list[tuple[str, float, float]], int]:
    """(segment_id, baseline_value, candidate_value) for every segment
    scored on both sides, plus the union size - the coverage
    denominator, since a segment scored on only one side counts against
    coverage rather than being silently dropped."""
    matched = [
        (sid, baseline[sid], candidate[sid]) for sid in sorted(set(baseline) & set(candidate))
    ]
    return matched, len(set(baseline) | set(candidate))


def _hash_scorecard(dirpath: Path) -> str:
    """Deterministic sha256 over the files that feed the parity math, so
    a verdict JSON is traceable to the exact scored inputs it came from."""
    h = hashlib.sha256()
    for name in ("summary.json", "cometkiwi.jsonl", "qwen-local.jsonl"):
        p = dirpath / name
        if p.exists():
            h.update(name.encode())
            h.update(p.read_bytes())
    return h.hexdigest()


def _regression_rate_criterion(
    matched: list[tuple[str, float, float]],
    regression_floor: float,
    max_rate: float,
) -> dict[str, Any]:
    regressed = [sid for sid, bv, cv in matched if (cv - bv) < regression_floor]
    rate = len(regressed) / len(matched) if matched else 0.0
    return {
        "pass": rate <= max_rate,
        "rate": rate,
        "max_regression_rate": max_rate,
        "regressed": len(regressed),
        "matched": len(matched),
    }


def _coverage_criterion(matched_count: int, total: int, min_coverage: float) -> dict[str, Any]:
    coverage = matched_count / total if total else 0.0
    return {
        "pass": coverage >= min_coverage,
        "coverage": coverage,
        "min_judge_coverage": min_coverage,
        "matched": matched_count,
        "total": total,
    }


def parity_verdict(baseline_dir: Path, candidate_dir: Path, thresholds: dict[str, float]) -> dict[str, Any]:
    """Compute the parity verdict: pass/fail per criterion, means,
    deltas, regression rates, the threshold config used, and a sha256 of
    both input scorecard sets for traceability."""
    b_summary = json.loads((baseline_dir / "summary.json").read_text())
    c_summary = json.loads((candidate_dir / "summary.json").read_text())

    comet_mean_b = b_summary["cometkiwi"]["mean"]
    comet_mean_c = c_summary["cometkiwi"]["mean"]
    rubric_mean_b = b_summary["qwen_local"]["overall_mean"]
    rubric_mean_c = c_summary["qwen_local"]["overall_mean"]
    comet_delta = comet_mean_c - comet_mean_b
    rubric_delta = rubric_mean_c - rubric_mean_b

    comet_matched, comet_total = _matched_deltas(
        _comet_segment_scores(baseline_dir / "cometkiwi.jsonl"),
        _comet_segment_scores(candidate_dir / "cometkiwi.jsonl"),
    )
    rubric_matched, rubric_total = _matched_deltas(
        _rubric_segment_means(baseline_dir / "qwen-local.jsonl"),
        _rubric_segment_means(candidate_dir / "qwen-local.jsonl"),
    )

    criteria = {
        "comet_kiwi_mean_delta_floor": {
            "pass": comet_delta >= thresholds["comet_kiwi_mean_delta_floor"],
            "delta": comet_delta,
            "floor": thresholds["comet_kiwi_mean_delta_floor"],
        },
        "rubric_mean_delta_floor": {
            "pass": rubric_delta >= thresholds["rubric_mean_delta_floor"],
            "delta": rubric_delta,
            "floor": thresholds["rubric_mean_delta_floor"],
        },
        "comet_kiwi_regression_rate": _regression_rate_criterion(
            comet_matched,
            thresholds["comet_kiwi_per_segment_regression_floor"],
            thresholds["max_regression_rate"],
        ),
        "rubric_regression_rate": _regression_rate_criterion(
            rubric_matched,
            thresholds["rubric_per_segment_regression_floor"],
            thresholds["max_regression_rate"],
        ),
        "comet_kiwi_judge_coverage": _coverage_criterion(
            len(comet_matched), comet_total, thresholds["min_judge_coverage"]
        ),
        "rubric_judge_coverage": _coverage_criterion(
            len(rubric_matched), rubric_total, thresholds["min_judge_coverage"]
        ),
    }

    return {
        "mode": "parity",
        "verdict": "PASS" if all(c["pass"] for c in criteria.values()) else "FAIL",
        "criteria": criteria,
        "comet_kiwi_mean_baseline": comet_mean_b,
        "comet_kiwi_mean_candidate": comet_mean_c,
        "comet_kiwi_mean_delta": comet_delta,
        "rubric_mean_baseline": rubric_mean_b,
        "rubric_mean_candidate": rubric_mean_c,
        "rubric_mean_delta": rubric_delta,
        "thresholds": thresholds,
        "baseline_scorecard_sha256": _hash_scorecard(baseline_dir),
        "candidate_scorecard_sha256": _hash_scorecard(candidate_dir),
    }
