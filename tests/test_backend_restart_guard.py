"""_restart_container's rollout-in-progress guard.

A rollout restart fired while the previous one is still warming kills the
recovery in flight and extends the outage. The guard skips the restart when
``k3s_rollout_in_progress`` reports True, and does so BEFORE stamping the
cooldown so a restart can fire the moment the rollout converges. A guard that
raises must never disable recovery, so the restart still proceeds.

All module attributes touched are monkeypatched (never assigned) to avoid
cross-test contamination.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

import meeting_scribe.infra.k3s_ops as k3s_ops
import meeting_scribe.runtime.gpu_admission as gpu_admission
import meeting_scribe.server_support.backend_health as bh


@pytest.fixture
def guard_env(monkeypatch):
    """Prod (recovery enabled) with a clean cooldown map."""
    monkeypatch.setattr(bh, "_container_restart_cooldown", {})
    monkeypatch.setattr(gpu_admission, "dev_no_backend_recovery", lambda: False)
    return monkeypatch


@pytest.mark.asyncio
async def test_restart_skipped_and_cooldown_untouched_when_rollout_in_progress(guard_env):
    guard_env.setattr(k3s_ops, "k3s_rollout_in_progress", lambda _component, **_kw: True)
    fail_restart = MagicMock(
        side_effect=AssertionError("k3s_restart must not run while a rollout is in progress")
    )
    guard_env.setattr(k3s_ops, "k3s_restart", fail_restart)

    result = await bh._restart_container("scribe-diarization")

    assert result is False
    fail_restart.assert_not_called()
    # Cooldown must be free so a restart can fire as soon as the rollout
    # converges if the backend is still degraded.
    assert "scribe-diarization" not in bh._container_restart_cooldown


@pytest.mark.asyncio
async def test_restart_proceeds_and_stamps_cooldown_when_converged(guard_env):
    guard_env.setattr(k3s_ops, "k3s_rollout_in_progress", lambda _component, **_kw: False)
    restart_calls: list[str] = []
    guard_env.setattr(
        k3s_ops, "k3s_restart", lambda component, **_kw: restart_calls.append(component)
    )

    result = await bh._restart_container("scribe-diarization")

    assert result is True
    assert restart_calls == ["pyannote"]
    assert "scribe-diarization" in bh._container_restart_cooldown


@pytest.mark.asyncio
async def test_restart_proceeds_when_guard_raises(guard_env):
    def _boom(_component, **_kw):
        raise RuntimeError("kubectl exploded")

    guard_env.setattr(k3s_ops, "k3s_rollout_in_progress", _boom)
    restart_calls: list[str] = []
    guard_env.setattr(
        k3s_ops, "k3s_restart", lambda component, **_kw: restart_calls.append(component)
    )

    result = await bh._restart_container("scribe-diarization")

    assert result is True
    assert restart_calls == ["pyannote"]
