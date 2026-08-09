"""Tests for scripts/eval/judge_parity.py and judge_translation.py's
`compare --parity` CLI wiring.

Parity is a bounded-regression-rate gate (as opposed to Gate-T's strict
zero-regression improvement gate), so the interesting edge cases are all
in the regression-rate and coverage math: exactly-at-threshold behavior,
empty-match handling, and threshold-file round-tripping.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

import pytest

EVAL_DIR = Path(__file__).resolve().parents[1] / "scripts" / "eval"
sys.path.insert(0, str(EVAL_DIR))

import judge_parity as jp

AXES = ("faithfulness", "fluency", "terminology", "usability")


@pytest.fixture(scope="module")
def jt():
    """Load judge_translation.py the same way test_judge_translation.py
    does - as a standalone module via spec_from_file_location, since it
    isn't part of an installed package."""
    script = EVAL_DIR / "judge_translation.py"
    spec = importlib.util.spec_from_file_location("judge_translation", script)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["judge_translation"] = mod
    spec.loader.exec_module(mod)
    yield mod
    sys.modules.pop("judge_translation", None)


def _seed_scorecard(
    root: Path,
    *,
    comet_scores: dict[str, float],
    qwen_scores: dict[str, float],
) -> Path:
    """Write a scorecard dir with explicit per-segment scores (the
    rubric score is applied to all four axes for simplicity)."""
    root.mkdir(parents=True, exist_ok=True)
    comet_mean = sum(comet_scores.values()) / len(comet_scores) if comet_scores else 0.0
    qwen_mean = sum(qwen_scores.values()) / len(qwen_scores) if qwen_scores else 0.0
    (root / "summary.json").write_text(
        json.dumps(
            {
                "meeting_id": "test",
                "tag": "synthetic",
                "segments": len(comet_scores),
                "cometkiwi": {
                    "mean": comet_mean,
                    "stdev": 0.0,
                    "coverage": len(comet_scores),
                    "total": len(comet_scores),
                },
                "qwen_local": {
                    "axes": {
                        a: {"mean": qwen_mean, "stdev": 0.0, "n": len(qwen_scores)} for a in AXES
                    },
                    "overall_mean": qwen_mean,
                    "coverage": len(qwen_scores),
                    "total": len(qwen_scores),
                },
            }
        )
    )
    (root / "cometkiwi.jsonl").write_text(
        "\n".join(json.dumps({"segment_id": sid, "score": v}) for sid, v in comet_scores.items())
    )
    (root / "qwen-local.jsonl").write_text(
        "\n".join(
            json.dumps({"segment_id": sid, "scores": dict.fromkeys(AXES, v)})
            for sid, v in qwen_scores.items()
        )
    )
    return root


# ─── load_parity_thresholds ────────────────────────────────────────────


def test_load_parity_thresholds_writes_defaults_when_absent(tmp_path):
    target = tmp_path / "thresholds.json"
    assert not target.exists()
    thresholds = jp.load_parity_thresholds(target)
    assert thresholds == jp.DEFAULT_PARITY_THRESHOLDS
    assert target.exists()
    assert json.loads(target.read_text()) == jp.DEFAULT_PARITY_THRESHOLDS


def test_load_parity_thresholds_respects_existing_custom_file(tmp_path):
    target = tmp_path / "thresholds.json"
    custom = dict(jp.DEFAULT_PARITY_THRESHOLDS, max_regression_rate=0.10)
    target.write_text(json.dumps(custom))
    thresholds = jp.load_parity_thresholds(target)
    assert thresholds["max_regression_rate"] == 0.10
    # Loader must not overwrite an already-existing config.
    assert json.loads(target.read_text())["max_regression_rate"] == 0.10


# ─── regression-rate criterion edge cases ──────────────────────────────


def test_regression_rate_exactly_at_max_passes():
    """1/20 = 0.05 regressed segments is exactly the default max
    regression rate - must PASS (rate <= max, not strictly less)."""
    matched = [(f"s{i}", 0.60, 0.60) for i in range(19)]
    matched.append(("s19", 0.60, 0.49))  # delta -0.11, below -0.10 floor
    c = jp._regression_rate_criterion(matched, regression_floor=-0.10, max_rate=0.05)
    assert c["matched"] == 20
    assert c["regressed"] == 1
    assert c["rate"] == pytest.approx(0.05)
    assert c["pass"] is True


def test_regression_rate_just_over_max_fails():
    """2/20 = 0.10 regressed segments exceeds the 0.05 max - must FAIL."""
    matched = [(f"s{i}", 0.60, 0.60) for i in range(18)]
    matched.append(("s18", 0.60, 0.49))
    matched.append(("s19", 0.60, 0.40))
    c = jp._regression_rate_criterion(matched, regression_floor=-0.10, max_rate=0.05)
    assert c["regressed"] == 2
    assert c["rate"] == pytest.approx(0.10)
    assert c["pass"] is False


def test_regression_rate_delta_exactly_at_floor_is_not_a_regression():
    """A delta of exactly the floor (-0.10) is NOT counted as a
    regression - strict '<' comparison, matching Gate-T's convention."""
    matched = [("s0", 0.60, 0.50)]  # delta exactly -0.10
    c = jp._regression_rate_criterion(matched, regression_floor=-0.10, max_rate=0.05)
    assert c["regressed"] == 0
    assert c["rate"] == 0.0
    assert c["pass"] is True


def test_regression_rate_empty_matched_set_is_zero_not_divide_by_zero():
    c = jp._regression_rate_criterion([], regression_floor=-0.10, max_rate=0.05)
    assert c["matched"] == 0
    assert c["rate"] == 0.0
    assert c["pass"] is True


# ─── coverage criterion edge cases ─────────────────────────────────────


def test_coverage_criterion_passes_at_exact_floor():
    c = jp._coverage_criterion(matched_count=9, total=10, min_coverage=0.90)
    assert c["coverage"] == pytest.approx(0.90)
    assert c["pass"] is True


def test_coverage_criterion_fails_below_floor():
    c = jp._coverage_criterion(matched_count=8, total=10, min_coverage=0.90)
    assert c["coverage"] == pytest.approx(0.80)
    assert c["pass"] is False


def test_coverage_criterion_zero_total_is_zero_not_divide_by_zero():
    c = jp._coverage_criterion(matched_count=0, total=0, min_coverage=0.90)
    assert c["coverage"] == 0.0
    assert c["pass"] is False


# ─── matched-segment denominator ───────────────────────────────────────


def test_matched_deltas_denominator_is_the_union_not_the_intersection():
    """A segment scored on only one side must count against coverage
    (via the union denominator) instead of being silently dropped."""
    baseline = {"a": 0.5, "b": 0.6}
    candidate = {"b": 0.6, "c": 0.7}
    matched, total = jp._matched_deltas(baseline, candidate)
    assert matched == [("b", 0.6, 0.6)]
    assert total == 3  # {a, b, c}


# ─── sha256 traceability ────────────────────────────────────────────────


def test_hash_scorecard_changes_when_a_score_changes(tmp_path):
    root = _seed_scorecard(tmp_path / "card", comet_scores={"s0": 0.5}, qwen_scores={"s0": 7.0})
    sha_before = jp._hash_scorecard(root)
    (root / "cometkiwi.jsonl").write_text(json.dumps({"segment_id": "s0", "score": 0.9}))
    sha_after = jp._hash_scorecard(root)
    assert sha_before != sha_after


def test_hash_scorecard_stable_for_identical_content(tmp_path):
    root_a = _seed_scorecard(tmp_path / "a", comet_scores={"s0": 0.5}, qwen_scores={"s0": 7.0})
    root_b = _seed_scorecard(tmp_path / "b", comet_scores={"s0": 0.5}, qwen_scores={"s0": 7.0})
    assert jp._hash_scorecard(root_a) == jp._hash_scorecard(root_b)


# ─── parity_verdict integration ─────────────────────────────────────────


def test_parity_verdict_passes_within_all_bounds(tmp_path):
    comet = {f"s{i}": 0.60 for i in range(10)}
    qwen = {f"s{i}": 7.0 for i in range(10)}
    baseline = _seed_scorecard(tmp_path / "base", comet_scores=comet, qwen_scores=qwen)
    comet_c = {sid: v - 0.01 for sid, v in comet.items()}
    qwen_c = {sid: v - 0.1 for sid, v in qwen.items()}
    candidate = _seed_scorecard(tmp_path / "cand", comet_scores=comet_c, qwen_scores=qwen_c)

    v = jp.parity_verdict(baseline, candidate, jp.DEFAULT_PARITY_THRESHOLDS)
    assert v["verdict"] == "PASS"
    assert all(c["pass"] for c in v["criteria"].values())
    assert v["comet_kiwi_mean_delta"] == pytest.approx(-0.01)
    assert v["rubric_mean_delta"] == pytest.approx(-0.1)
    assert len(v["baseline_scorecard_sha256"]) == 64
    assert len(v["candidate_scorecard_sha256"]) == 64
    assert v["thresholds"] == jp.DEFAULT_PARITY_THRESHOLDS


def test_parity_verdict_fails_on_mean_delta_below_floor(tmp_path):
    comet = {f"s{i}": 0.60 for i in range(10)}
    qwen = {f"s{i}": 7.0 for i in range(10)}
    baseline = _seed_scorecard(tmp_path / "base", comet_scores=comet, qwen_scores=qwen)
    comet_c = {sid: v - 0.05 for sid, v in comet.items()}  # -0.05 < -0.03 floor
    candidate = _seed_scorecard(tmp_path / "cand", comet_scores=comet_c, qwen_scores=qwen)

    v = jp.parity_verdict(baseline, candidate, jp.DEFAULT_PARITY_THRESHOLDS)
    assert v["verdict"] == "FAIL"
    assert v["criteria"]["comet_kiwi_mean_delta_floor"]["pass"] is False
    assert v["criteria"]["rubric_mean_delta_floor"]["pass"] is True


def test_parity_verdict_fails_on_regression_rate_even_when_mean_holds(tmp_path):
    """A candidate can pass the mean-delta floor while still failing on
    regression rate if the losses cluster on a few segments - exactly
    what zero-tolerance Gate-T catches, and parity catches too, just
    with a nonzero allowance."""
    comet = {f"s{i}": 0.60 for i in range(20)}
    qwen = {f"s{i}": 7.0 for i in range(20)}
    baseline = _seed_scorecard(tmp_path / "base", comet_scores=comet, qwen_scores=qwen)

    comet_c = dict(comet)
    comet_c["s0"] = 0.30  # -0.30 delta: a big regression, but mean barely moves
    comet_c["s1"] = 0.30
    candidate = _seed_scorecard(tmp_path / "cand", comet_scores=comet_c, qwen_scores=qwen)

    v = jp.parity_verdict(baseline, candidate, jp.DEFAULT_PARITY_THRESHOLDS)
    assert v["criteria"]["comet_kiwi_regression_rate"]["pass"] is False
    assert v["criteria"]["comet_kiwi_regression_rate"]["regressed"] == 2
    assert v["verdict"] == "FAIL"


def test_parity_verdict_fails_on_low_judge_coverage(tmp_path):
    """Fewer than min_judge_coverage of segments scoreable on both sides
    must fail even if every matched segment looks fine."""
    baseline = _seed_scorecard(
        tmp_path / "base",
        comet_scores={f"s{i}": 0.6 for i in range(10)},
        qwen_scores={f"s{i}": 7.0 for i in range(10)},
    )
    # Candidate only scored 5 of the 10 baseline segments (matched=5,
    # union=10 -> coverage 0.50, well under the 0.90 floor).
    candidate = _seed_scorecard(
        tmp_path / "cand",
        comet_scores={f"s{i}": 0.6 for i in range(5)},
        qwen_scores={f"s{i}": 7.0 for i in range(5)},
    )

    v = jp.parity_verdict(baseline, candidate, jp.DEFAULT_PARITY_THRESHOLDS)
    assert v["criteria"]["comet_kiwi_judge_coverage"]["pass"] is False
    assert v["criteria"]["comet_kiwi_judge_coverage"]["coverage"] == pytest.approx(0.5)
    assert v["verdict"] == "FAIL"


def test_parity_verdict_uses_custom_thresholds(tmp_path):
    """A wider max_regression_rate config must let through a candidate
    the default thresholds would fail."""
    comet = {f"s{i}": 0.60 for i in range(20)}
    qwen = {f"s{i}": 7.0 for i in range(20)}
    baseline = _seed_scorecard(tmp_path / "base", comet_scores=comet, qwen_scores=qwen)
    comet_c = dict(comet)
    comet_c["s0"] = 0.30
    comet_c["s1"] = 0.30
    candidate = _seed_scorecard(tmp_path / "cand", comet_scores=comet_c, qwen_scores=qwen)

    strict = jp.parity_verdict(baseline, candidate, jp.DEFAULT_PARITY_THRESHOLDS)
    assert strict["verdict"] == "FAIL"

    lenient_thresholds = dict(jp.DEFAULT_PARITY_THRESHOLDS, max_regression_rate=0.20)
    lenient = jp.parity_verdict(baseline, candidate, lenient_thresholds)
    assert lenient["verdict"] == "PASS"


# ─── CLI wiring: compare --parity ──────────────────────────────────────


def test_cmd_compare_parity_dispatches_and_exits_nonzero_on_fail(jt, tmp_path):
    comet = {f"s{i}": 0.60 for i in range(10)}
    qwen = {f"s{i}": 7.0 for i in range(10)}
    baseline = _seed_scorecard(tmp_path / "base", comet_scores=comet, qwen_scores=qwen)
    comet_c = {sid: v - 0.05 for sid, v in comet.items()}  # exceeds mean floor
    candidate = _seed_scorecard(tmp_path / "cand", comet_scores=comet_c, qwen_scores=qwen)

    ns = argparse.Namespace(
        baseline=str(baseline),
        candidate=str(candidate),
        json=True,
        parity=True,
        thresholds=str(tmp_path / "thresholds.json"),
    )
    rc = jt.cmd_compare(ns)
    assert rc == 1
    assert (tmp_path / "thresholds.json").exists()  # defaults written on first use


def test_cmd_compare_parity_pass_exits_zero(jt, tmp_path):
    comet = {f"s{i}": 0.60 for i in range(10)}
    qwen = {f"s{i}": 7.0 for i in range(10)}
    baseline = _seed_scorecard(tmp_path / "base", comet_scores=comet, qwen_scores=qwen)
    candidate = _seed_scorecard(tmp_path / "cand", comet_scores=comet, qwen_scores=qwen)

    ns = argparse.Namespace(
        baseline=str(baseline),
        candidate=str(candidate),
        json=True,
        parity=True,
        thresholds=str(tmp_path / "thresholds.json"),
    )
    rc = jt.cmd_compare(ns)
    assert rc == 0


def test_cmd_compare_stock_mode_unchanged_when_parity_absent(jt, tmp_path):
    """--parity absent must still run the original Gate-T verdict path -
    stock behavior is a hard requirement, not just a fallback default."""
    comet = {f"s{i}": 0.50 for i in range(5)}
    qwen = {f"s{i}": 6.0 for i in range(5)}
    baseline = _seed_scorecard(tmp_path / "base", comet_scores=comet, qwen_scores=qwen)
    comet_c = {sid: v + 0.05 for sid, v in comet.items()}
    qwen_c = {sid: v + 1.0 for sid, v in qwen.items()}
    candidate = _seed_scorecard(tmp_path / "cand", comet_scores=comet_c, qwen_scores=qwen_c)

    ns = argparse.Namespace(
        baseline=str(baseline),
        candidate=str(candidate),
        json=True,
        parity=False,
        thresholds=None,
    )
    rc = jt.cmd_compare(ns)
    assert rc == 0  # Gate-T PASS: +0.05 comet, +1.0 rubric, no regressions
