"""Unit tests for storage_recovery: crash-recovery helpers (B1).

Covers the pure module functions (artifact sweeps, the reprocess-lock liveness
probe) and the Phase B progress sidecar read/write/clear surface via a minimal
host that mixes in ``_RecoveryMixin`` and supplies ``_meeting_dir``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from meeting_scribe import storage_recovery as sr
from meeting_scribe.storage_recovery import (
    _PHASE_A_PARTIAL_ARTIFACTS,
    _PHASE_B_ARTIFACTS,
    _is_reprocess_active,
    _RecoveryMixin,
)


class _FakeStorage(_RecoveryMixin):
    def __init__(self, root: Path) -> None:
        self._root = root

    def _meeting_dir(self, meeting_id: str) -> Path:
        d = self._root / meeting_id
        d.mkdir(parents=True, exist_ok=True)
        return d


# ── reprocess-lock liveness ──────────────────────────────────────


def test_reprocess_inactive_when_no_lock(tmp_path: Path) -> None:
    assert _is_reprocess_active(tmp_path) is False


def test_reprocess_inactive_on_dead_pid(tmp_path: Path) -> None:
    (tmp_path / ".reprocess.lock").write_text(json.dumps({"pid": 2_000_000_000}))
    assert _is_reprocess_active(tmp_path) is False


def test_reprocess_active_on_live_pid(tmp_path: Path) -> None:
    (tmp_path / ".reprocess.lock").write_text(json.dumps({"pid": os.getpid()}))
    assert _is_reprocess_active(tmp_path) is True


def test_reprocess_inactive_on_malformed_lock(tmp_path: Path) -> None:
    (tmp_path / ".reprocess.lock").write_text("{garbage")
    assert _is_reprocess_active(tmp_path) is False


def test_reprocess_inactive_on_nonpositive_pid(tmp_path: Path) -> None:
    (tmp_path / ".reprocess.lock").write_text(json.dumps({"pid": 0}))
    assert _is_reprocess_active(tmp_path) is False


# ── artifact sweeps ──────────────────────────────────────────────


def test_sweep_phase_a_artifacts_idempotent(tmp_path: Path) -> None:
    for name in _PHASE_A_PARTIAL_ARTIFACTS:
        (tmp_path / name).write_text("x")
    sr._sweep_phase_a_artifacts(tmp_path)
    assert not any((tmp_path / n).exists() for n in _PHASE_A_PARTIAL_ARTIFACTS)
    sr._sweep_phase_a_artifacts(tmp_path)  # idempotent, no raise


def test_best_effort_cleanup_removes_phase_b_artifacts(tmp_path: Path) -> None:
    for name in _PHASE_B_ARTIFACTS:
        (tmp_path / name).write_text("x")
    # An unrelated file must survive.
    (tmp_path / "keepme.txt").write_text("keep")
    sr.best_effort_cleanup_finalize_artifacts(tmp_path)
    assert not any((tmp_path / n).exists() for n in _PHASE_B_ARTIFACTS)
    assert (tmp_path / "keepme.txt").exists()


# ── Phase B progress sidecar ─────────────────────────────────────


def test_phase_b_progress_write_read_clear(tmp_path: Path) -> None:
    st = _FakeStorage(tmp_path)
    assert st.read_phase_b_progress("m1") is None
    st.write_phase_b_progress(
        "m1",
        step=3,
        total=7,
        label="Diarizing",
        eta_seconds=12.7,
        session_uuid="sess-1",
        started_at=100.0,
    )
    got = st.read_phase_b_progress("m1")
    assert got is not None
    assert got["terminal"] is False
    assert got["step"] == 3
    assert got["eta_seconds"] == 12  # int-coerced
    assert got["session_uuid"] == "sess-1"
    st.clear_phase_b_progress("m1")
    assert st.read_phase_b_progress("m1") is None
    st.clear_phase_b_progress("m1")  # idempotent


def test_phase_b_failure_sidecar(tmp_path: Path) -> None:
    st = _FakeStorage(tmp_path)
    st.write_phase_b_failure(
        "m1",
        step=5,
        total=7,
        label="Summarizing",
        code="summary_failed",
        message="LLM unavailable",
    )
    got = st.read_phase_b_progress("m1")
    assert got is not None
    assert got["terminal"] is True
    assert got["error"]["code"] == "summary_failed"
    assert got["error"]["message"] == "LLM unavailable"


def test_read_phase_b_tolerates_malformed(tmp_path: Path) -> None:
    st = _FakeStorage(tmp_path)
    st._phase_b_sidecar_path("m1").write_text("{not json")
    assert st.read_phase_b_progress("m1") is None
