"""Anti-flap hysteresis for the TTS and ASR health evaluators.

Both ``tts_health_evaluator`` and ``asr_health_evaluator`` delegate their
dwell decision to the shared, pure ``_next_health_state`` in
``runtime/metrics.py``. It is driven directly here with synthetic latency
series instead of awaiting the real 500 ms loop, so the suite stays
hermetic (no real sleeps, no injected clock beyond a plain float counter).

Background: production e2e p95 hovers around 5.5 s, straddling the 3.5 s
"degraded" threshold. The original evaluator gated only the worsening
direction (entering a worse state needed a dwell) but recovered to a
healthier state on a single good sample, so jitter around a boundary
flapped the operator badge every tick. The fix requires the improving
direction to dwell too, via ``_TTS_RECOVER_DWELL_S`` /
``_ASR_RECOVER_DWELL_S``, wider than either worsening dwell.
"""

from __future__ import annotations

from itertools import pairwise

# Import state before metrics: state.py imports Metrics from metrics at
# module bottom, so importing metrics first (when this is the first test
# module in the run to touch either) hits a partial-init circular import.
# test_asr_health.py and test_tts_metrics.py order it the same way.
from meeting_scribe.runtime import state as _runtime_state  # noqa: F401
from meeting_scribe.runtime.metrics import (
    _ASR_DEGRADED_DWELL_S,
    _ASR_RECOVER_DWELL_S,
    _ASR_STALL_DWELL_S,
    _TTS_DEGRADED_DWELL_S,
    _TTS_RECOVER_DWELL_S,
    _TTS_STALL_DWELL_S,
    _next_health_state,
)

_TICK_S = 0.5


def _conditions_from_latency(e2e_ms: float) -> tuple[bool, bool]:
    """Mirror the evaluators' own e2e_p95 thresholds (3500 / 6000 ms)."""
    return e2e_ms > 6000, e2e_ms > 3500


def _drive(
    latencies_ms: list[float],
    *,
    stall_dwell_s: float,
    degraded_dwell_s: float,
    recover_dwell_s: float,
    start_state: str = "healthy",
) -> tuple[str, list[tuple[float, str]]]:
    """Feed a synthetic latency series through ``_next_health_state``.

    Returns the final committed state and the ordered list of
    ``(sim_time, new_state)`` transitions that were actually committed.
    """
    current = start_state
    candidate_severity: int | None = None
    candidate_since: float | None = None
    now = 0.0
    transitions: list[tuple[float, str]] = []

    for e2e_ms in latencies_ms:
        now += _TICK_S
        stall_condition, degraded_condition = _conditions_from_latency(e2e_ms)
        new_state, candidate_severity, candidate_since = _next_health_state(
            current_state=current,
            stall_condition=stall_condition,
            degraded_condition=degraded_condition,
            now=now,
            candidate_severity=candidate_severity,
            candidate_since=candidate_since,
            stall_dwell_s=stall_dwell_s,
            degraded_dwell_s=degraded_dwell_s,
            recover_dwell_s=recover_dwell_s,
        )
        if new_state is not None:
            transitions.append((now, new_state))
            current = new_state

    return current, transitions


# Pull the real production constants from each evaluator so this suite
# fails if the two ever drift instead of silently testing stale numbers.
_TTS_DWELLS = {
    "stall_dwell_s": _TTS_STALL_DWELL_S,
    "degraded_dwell_s": _TTS_DEGRADED_DWELL_S,
    "recover_dwell_s": _TTS_RECOVER_DWELL_S,
}
_ASR_DWELLS = {
    "stall_dwell_s": _ASR_STALL_DWELL_S,
    "degraded_dwell_s": _ASR_DEGRADED_DWELL_S,
    "recover_dwell_s": _ASR_RECOVER_DWELL_S,
}


class TestNoFlapOnBoundaryJitter:
    """Requirement 1: oscillating around the 3.5 s boundary settles."""

    def _boundary_jitter(self, n_ticks: int) -> list[float]:
        # Alternates just below/above the 3500 ms degraded threshold,
        # every tick (0.5 s period) - faster than either dwell window.
        return [3400.0 if i % 2 == 0 else 3600.0 for i in range(n_ticks)]

    def test_tts_boundary_jitter_does_not_flap(self):
        final_state, transitions = _drive(
            self._boundary_jitter(60), start_state="healthy", **_TTS_DWELLS
        )
        assert len(transitions) <= 1, f"flapped: {transitions}"
        assert final_state in ("healthy", "degraded")

    def test_asr_boundary_jitter_does_not_flap(self):
        final_state, transitions = _drive(
            self._boundary_jitter(60), start_state="healthy", **_ASR_DWELLS
        )
        assert len(transitions) <= 1, f"flapped: {transitions}"
        assert final_state in ("healthy", "degraded")

    def test_wider_swing_settles_after_at_most_one_transition(self):
        """A 2-tick-on / 2-tick-off swing (short of both dwells) also
        must not repeatedly flap once it has settled once."""
        pattern = [3400.0, 3400.0, 3600.0, 3600.0] * 15
        final_state, transitions = _drive(pattern, start_state="healthy", **_TTS_DWELLS)
        # Repeated identical (state) transitions would indicate a flap;
        # committing the SAME state twice in a row cannot happen because
        # _next_health_state short-circuits when raw == current, but as
        # a belt-and-braces check assert no two consecutive transitions
        # land within one recover_dwell_s of each other.
        for (t_prev, _), (t_next, _) in pairwise(transitions):
            assert t_next - t_prev >= _TTS_DWELLS["recover_dwell_s"]
        assert final_state in ("healthy", "degraded")


class TestSustainedStallStillReachesStalled:
    """Requirement 2: a genuinely bad pipeline still alarms."""

    def test_tts_sustained_high_latency_reaches_stalled(self):
        # 10 s sustained at 7000 ms (> 6000 ms stall threshold).
        latencies = [7000.0] * 20
        final_state, transitions = _drive(latencies, start_state="healthy", **_TTS_DWELLS)
        assert final_state == "stalled"
        assert transitions, "never committed a transition"
        first_commit_time = transitions[0][0]
        # Must trip within the stall dwell window, not be silently
        # smothered by the wider recovery dwell.
        assert first_commit_time <= _TTS_DWELLS["stall_dwell_s"] + _TICK_S

    def test_asr_sustained_high_latency_reaches_stalled(self):
        latencies = [7000.0] * 20
        final_state, transitions = _drive(latencies, start_state="healthy", **_ASR_DWELLS)
        assert final_state == "stalled"
        assert transitions[0][0] <= _ASR_DWELLS["stall_dwell_s"] + _TICK_S


class TestRecoveryRequiresSustainedDwell:
    """Requirement 3: recovery to healthy needs the recover dwell, not
    just the first good sample."""

    def test_tts_single_good_sample_does_not_recover(self):
        # Start already "stalled" (as if committed by a prior bad run),
        # then feed exactly one good sample.
        final_state, transitions = _drive([500.0], start_state="stalled", **_TTS_DWELLS)
        assert final_state == "stalled"
        assert transitions == []

    def test_tts_sustained_recovery_returns_to_healthy_after_dwell(self):
        recover_dwell = _TTS_DWELLS["recover_dwell_s"]
        ticks_needed = int(recover_dwell / _TICK_S) + 2
        latencies = [500.0] * ticks_needed
        final_state, transitions = _drive(latencies, start_state="stalled", **_TTS_DWELLS)
        assert final_state == "healthy"
        assert transitions, "never recovered"
        commit_time = transitions[-1][0]
        # The commit must land no earlier than the recover dwell after
        # the first good sample (at sim time _TICK_S).
        assert commit_time - _TICK_S >= recover_dwell

    def test_asr_sustained_recovery_returns_to_healthy_after_dwell(self):
        recover_dwell = _ASR_DWELLS["recover_dwell_s"]
        ticks_needed = int(recover_dwell / _TICK_S) + 2
        latencies = [500.0] * ticks_needed
        final_state, transitions = _drive(latencies, start_state="stalled", **_ASR_DWELLS)
        assert final_state == "healthy"
        commit_time = transitions[-1][0]
        assert commit_time - _TICK_S >= recover_dwell

    def test_recovery_dwell_is_at_least_the_worsening_dwells(self):
        """Guard the design invariant: recovery must not be faster than
        either worsening dwell, or the asymmetry that caused the flap
        creeps back in."""
        for dwells in (_TTS_DWELLS, _ASR_DWELLS):
            assert dwells["recover_dwell_s"] >= dwells["stall_dwell_s"]
            assert dwells["recover_dwell_s"] >= dwells["degraded_dwell_s"]
