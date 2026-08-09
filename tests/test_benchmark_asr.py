"""Unit tests for scripts/benchmark_asr.py's paired-comparison math.

Covers the pieces added for --compare-urls: the percentile helper, the
bootstrap confidence interval, the per-sample delta aggregation, and the
per-language delta grouping. All synthetic - no network, no live ASR
endpoint. The WER/CER edit-distance algorithm itself is exercised
elsewhere (this module's expected values call the same helper functions
to build fixtures, since what's under test here is the NEW aggregation
logic, not the edit-distance math).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "benchmark_asr.py"

spec = importlib.util.spec_from_file_location("benchmark_asr", SCRIPT)
mod = importlib.util.module_from_spec(spec)
assert spec.loader is not None
# Register before exec so the @dataclass decorators in the script resolve
# cls.__module__ back to this module while spec.loader.exec_module runs.
sys.modules["benchmark_asr"] = mod
spec.loader.exec_module(mod)


# ── _percentile ──────────────────────────────────────────────


def test_percentile_empty_is_zero():
    assert mod._percentile([], 95) == 0.0


def test_percentile_matches_numpy():
    import numpy as np

    values = [12.0, 45.0, 7.0, 89.0, 23.0, 56.0, 3.0]
    assert mod._percentile(values, 95) == pytest.approx(float(np.percentile(values, 95)))


# ── bootstrap_ci ─────────────────────────────────────────────


def test_bootstrap_ci_empty_deltas():
    assert mod.bootstrap_ci([]) == (0.0, 0.0, 0.0)


def test_bootstrap_ci_constant_deltas_are_exact():
    """A constant series has zero variance - every resample mean equals the
    constant, so the CI collapses to a point at that value."""
    mean, lower, upper = mod.bootstrap_ci([2.0, 2.0, 2.0, 2.0], n_boot=500, seed=1)
    assert mean == pytest.approx(2.0)
    assert lower == pytest.approx(2.0)
    assert upper == pytest.approx(2.0)


def test_bootstrap_ci_mean_matches_arithmetic_mean():
    """The reported mean is the observed sample mean, not a bootstrap
    statistic - it must not move when the seed changes."""
    deltas = [0.1, -0.05, 0.2, 0.0, 0.15]
    expected = sum(deltas) / len(deltas)
    mean_a, _, _ = mod.bootstrap_ci(deltas, n_boot=1000, seed=1)
    mean_b, _, _ = mod.bootstrap_ci(deltas, n_boot=1000, seed=42)
    assert mean_a == pytest.approx(expected)
    assert mean_b == pytest.approx(expected)


def test_bootstrap_ci_bounds_within_data_range():
    """A bootstrap resample mean is a convex combination of the input, so
    the CI can never fall outside [min(deltas), max(deltas)]."""
    deltas = [0.0, 0.0, 0.0, 0.0, 0.0, 10.0]
    mean, lower, upper = mod.bootstrap_ci(deltas, n_boot=2000, seed=7)
    assert min(deltas) <= lower <= mean <= upper <= max(deltas)


def test_bootstrap_ci_seeded_is_reproducible():
    deltas = [0.3, -0.1, 0.05, 0.22, -0.02, 0.18]
    run_1 = mod.bootstrap_ci(deltas, n_boot=1000, seed=123)
    run_2 = mod.bootstrap_ci(deltas, n_boot=1000, seed=123)
    assert run_1 == run_2


def test_bootstrap_ci_narrows_with_more_samples():
    """More independent paired observations at the same noise level should
    narrow the interval - a basic sanity check on the CI's shape."""
    small = mod.bootstrap_ci([0.1, -0.1, 0.1, -0.1], n_boot=3000, seed=5)
    large = mod.bootstrap_ci([0.1, -0.1, 0.1, -0.1] * 25, n_boot=3000, seed=5)
    small_width = small[2] - small[1]
    large_width = large[2] - large[1]
    assert large_width < small_width


# ── _paired_sample_result ────────────────────────────────────


def _sample(name: str = "s1", language: str = "en", reference: str = "one two three"):
    return mod.Sample(
        name=name, language=language, audio_path=Path("unused.wav"), reference=reference
    )


def _result(text: str, latency_ms: float) -> mod.TranscriptionResult:
    return mod.TranscriptionResult(
        text=text, language="en", latency_ms=latency_ms, model_name="test"
    )


def test_paired_sample_result_averages_repeats_and_computes_delta():
    sample = _sample(reference="one two three")
    # Endpoint A: two repeats, both exact matches (wer/cer 0.0).
    results_a = [_result("one two three", 100.0), _result("one two three", 200.0)]
    # Endpoint B: one repeat with a substitution.
    results_b = [_result("one two four", 50.0)]

    expected_wer_b = mod.word_error_rate(sample.reference, "one two four")
    expected_cer_b = mod.character_error_rate(sample.reference, "one two four")

    paired = mod._paired_sample_result(sample, results_a, results_b)

    assert paired.sample == "s1"
    assert paired.language == "en"
    assert paired.wer_a == pytest.approx(0.0)
    assert paired.cer_a == pytest.approx(0.0)
    assert paired.wer_b == pytest.approx(expected_wer_b)
    assert paired.cer_b == pytest.approx(expected_cer_b)
    assert paired.wer_delta == pytest.approx(expected_wer_b - 0.0)
    assert paired.cer_delta == pytest.approx(expected_cer_b - 0.0)
    # Latency averages across repeats, independently per endpoint.
    assert paired.latency_a_ms == pytest.approx(150.0)
    assert paired.latency_b_ms == pytest.approx(50.0)


def test_paired_sample_result_zero_delta_when_endpoints_agree():
    sample = _sample(reference="hello world")
    results_a = [_result("hello world", 10.0)]
    results_b = [_result("hello world", 20.0)]

    paired = mod._paired_sample_result(sample, results_a, results_b)

    assert paired.wer_delta == pytest.approx(0.0)
    assert paired.cer_delta == pytest.approx(0.0)
    # Latency deltas are not collapsed - each endpoint keeps its own mean.
    assert paired.latency_a_ms == pytest.approx(10.0)
    assert paired.latency_b_ms == pytest.approx(20.0)


# ── mean_delta_by_language ───────────────────────────────────


def _paired(language: str, wer_delta: float) -> mod.PairedSampleResult:
    return mod.PairedSampleResult(
        sample=f"{language}-{wer_delta}",
        language=language,
        wer_a=0.0,
        wer_b=wer_delta,
        cer_a=0.0,
        cer_b=0.0,
        wer_delta=wer_delta,
        cer_delta=0.0,
        latency_a_ms=0.0,
        latency_b_ms=0.0,
    )


def test_mean_delta_by_language_groups_correctly():
    paired = [
        _paired("en", 0.1),
        _paired("en", 0.3),
        _paired("ja", -0.2),
        _paired("ja", 0.0),
        _paired("ja", 0.2),
    ]

    means = mod.mean_delta_by_language(paired)

    assert means == pytest.approx({"en": 0.2, "ja": 0.0})


def test_mean_delta_by_language_single_language():
    paired = [_paired("en", 0.05), _paired("en", -0.05)]
    means = mod.mean_delta_by_language(paired)
    assert means == pytest.approx({"en": 0.0})
