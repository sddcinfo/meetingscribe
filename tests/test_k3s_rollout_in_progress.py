"""k3s_rollout_in_progress: converged vs still-warming Deployment reads.

The recovery path uses this to hold fire when a previous rollout restart is
still warming (pyannote takes ~150s to become ready), so it must report True
for every not-yet-converged shape and False only for a fully-converged one.
subprocess is mocked; no live cluster.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from meeting_scribe.infra import k3s_ops


def _run_returning(payload: dict):
    """A subprocess.run stand-in that returns kubectl JSON for the deployment."""

    def rec(_cmd, **_kwargs):
        return MagicMock(returncode=0, stdout=json.dumps(payload), stderr="")

    return rec


def _call(payload: dict) -> bool:
    with patch("meeting_scribe.infra.k3s_ops.subprocess.run", side_effect=_run_returning(payload)):
        return k3s_ops.k3s_rollout_in_progress("pyannote")


def test_converged_returns_false() -> None:
    payload = {
        "metadata": {"generation": 5},
        "spec": {"replicas": 1},
        "status": {"observedGeneration": 5, "updatedReplicas": 1, "readyReplicas": 1},
    }
    assert _call(payload) is False


def test_observed_generation_lag_returns_true() -> None:
    payload = {
        "metadata": {"generation": 6},
        "spec": {"replicas": 1},
        "status": {"observedGeneration": 5, "updatedReplicas": 1, "readyReplicas": 1},
    }
    assert _call(payload) is True


def test_updated_replicas_lag_returns_true() -> None:
    payload = {
        "metadata": {"generation": 4},
        "spec": {"replicas": 2},
        "status": {"observedGeneration": 4, "updatedReplicas": 1, "readyReplicas": 2},
    }
    assert _call(payload) is True


def test_unavailable_replicas_returns_true() -> None:
    payload = {
        "metadata": {"generation": 4},
        "spec": {"replicas": 1},
        "status": {
            "observedGeneration": 4,
            "updatedReplicas": 1,
            "readyReplicas": 1,
            "unavailableReplicas": 1,
        },
    }
    assert _call(payload) is True


def test_unknown_component_raises() -> None:
    with pytest.raises(ValueError, match="unknown backend component"):
        k3s_ops.k3s_rollout_in_progress("not-a-backend")
