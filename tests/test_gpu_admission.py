"""Tests for the host-global cross-process GPU admission lease.

Covers the plan A0 invariants:

* dev defers to a prod holder (non-blocking refuse on initial acquire),
* dev runs when prod is idle,
* re-entrancy per holder (coarse session makes inner per-call acquires free),
* stale (dead-PID) holders self-heal,
* prod's reservation preempts a dev holder at chunk boundaries
  (:meth:`check_preempt`) and on abortable single calls
  (:meth:`run_preemptible`),
* prod force-takes when a dev holder will not yield (hard "prod wins").

Both "instances" share one PID in-test, so holders are keyed on (role, pid):
a dev acquire never mistakes a prod holder for itself.
"""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path

import pytest

from meeting_scribe.runtime.gpu_admission import (
    AdmissionRefused,
    GpuAdmission,
    PreemptedByProd,
)


def _prod(lock: Path, **kw: float) -> GpuAdmission:
    return GpuAdmission(role="prod", lock_path=lock, **kw)  # type: ignore[arg-type]


def _dev(lock: Path, **kw: float) -> GpuAdmission:
    return GpuAdmission(role="dev", lock_path=lock, **kw)  # type: ignore[arg-type]


def test_dev_granted_when_idle(tmp_path: Path) -> None:
    lock = tmp_path / "gpu.lock"

    async def scenario() -> None:
        dev = _dev(lock)
        await dev.acquire("reprocess")
        assert dev.held
        await dev.release()
        assert not dev.held

    asyncio.run(scenario())


def test_dev_refused_when_prod_holds(tmp_path: Path) -> None:
    lock = tmp_path / "gpu.lock"

    async def scenario() -> None:
        prod = _prod(lock)
        dev = _dev(lock)
        await prod.acquire("record")
        with pytest.raises(AdmissionRefused):
            await dev.acquire("reprocess")
        assert not dev.held
        await prod.release()
        # Once prod releases, dev is admitted.
        await dev.acquire("reprocess")
        assert dev.held
        await dev.release()

    asyncio.run(scenario())


def test_reentrant_per_holder(tmp_path: Path) -> None:
    lock = tmp_path / "gpu.lock"

    async def scenario() -> None:
        dev = _dev(lock)
        async with dev.session("coarse"):
            assert dev.held
            # Inner per-call acquire by the same holder is free.
            await dev.acquire("inner")
            await dev.release()
            assert dev.held  # coarse session still holds
        assert not dev.held

    asyncio.run(scenario())


def test_stale_holder_is_ignored(tmp_path: Path) -> None:
    lock = tmp_path / "gpu.lock"

    async def scenario() -> None:
        # A holder with a dead PID must not block a fresh acquire.
        ghost = GpuAdmission(role="prod", lock_path=lock, pid=2_000_000_000)
        with ghost._flock():
            state = ghost._read_state()
            state["holder"] = ghost._record("stale-record")
            ghost._write_state(state)
        dev = _dev(lock)
        await dev.acquire("reprocess")
        assert dev.held
        await dev.release()

    asyncio.run(scenario())


def test_release_clears_holder(tmp_path: Path) -> None:
    lock = tmp_path / "gpu.lock"

    async def scenario() -> None:
        prod = _prod(lock)
        await prod.acquire("record")
        await prod.release()
        # State holder cleared, so a fresh dev acquire is admitted.
        dev = _dev(lock)
        await dev.acquire("reprocess")
        assert dev.held
        await dev.release()

    asyncio.run(scenario())


def test_prod_reservation_preempts_dev_at_chunk_boundary(tmp_path: Path) -> None:
    lock = tmp_path / "gpu.lock"

    async def scenario() -> None:
        dev = _dev(lock, poll_interval_s=0.02, acquire_timeout_s=5.0)
        prod = _prod(lock, poll_interval_s=0.02, acquire_timeout_s=5.0)
        await dev.acquire("reprocess")

        preempted = asyncio.Event()

        async def dev_driver() -> None:
            # Chunked dev work: checks the reservation flag between chunks.
            try:
                for _ in range(1000):
                    dev.check_preempt()
                    await asyncio.sleep(0.01)
            except PreemptedByProd:
                preempted.set()
                await dev.release()

        async def prod_acquire() -> None:
            await prod.acquire("record")

        driver = asyncio.create_task(dev_driver())
        acq = asyncio.create_task(prod_acquire())
        await asyncio.wait_for(asyncio.gather(driver, acq), timeout=4.0)

        assert preempted.is_set(), "dev did not observe the prod reservation"
        assert prod.held, "prod did not acquire after dev yielded"
        await prod.release()

    asyncio.run(scenario())


def test_run_preemptible_cancels_on_reservation(tmp_path: Path) -> None:
    lock = tmp_path / "gpu.lock"

    async def scenario() -> None:
        dev = _dev(lock, poll_interval_s=0.02, acquire_timeout_s=5.0)
        prod = _prod(lock, poll_interval_s=0.02, acquire_timeout_s=5.0)
        await dev.acquire("finalize")

        cancelled = asyncio.Event()

        async def long_call() -> str:
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.set()
                raise
            return "done"

        async def dev_call() -> None:
            with contextlib.suppress(PreemptedByProd):
                await dev.run_preemptible(long_call())
            await dev.release()

        call = asyncio.create_task(dev_call())
        acq = asyncio.create_task(prod.acquire("record"))
        await asyncio.wait_for(asyncio.gather(call, acq), timeout=4.0)

        assert cancelled.is_set(), "dev in-flight call was not aborted on preemption"
        assert prod.held
        await prod.release()

    asyncio.run(scenario())


def test_run_preemptible_returns_when_no_reservation(tmp_path: Path) -> None:
    lock = tmp_path / "gpu.lock"

    async def scenario() -> None:
        prod = _prod(lock, poll_interval_s=0.02)
        async with prod.session("record"):

            async def quick() -> str:
                await asyncio.sleep(0.05)
                return "ok"

            # Prod never sees a reservation above itself, so the call completes.
            result = await prod.run_preemptible(quick())
            assert result == "ok"

    asyncio.run(scenario())


def test_prod_force_takes_from_wedged_dev(tmp_path: Path) -> None:
    lock = tmp_path / "gpu.lock"

    async def scenario() -> None:
        dev = _dev(lock)
        await dev.acquire("wedged")  # dev holds and never yields
        prod = _prod(lock, poll_interval_s=0.02, acquire_timeout_s=0.2)
        # Prod must win even though dev ignores the reservation.
        await asyncio.wait_for(prod.acquire("record"), timeout=3.0)
        assert prod.held
        await prod.release()

    asyncio.run(scenario())


def test_guarded_call_refused_when_prod_holds(tmp_path: Path) -> None:
    """The A0c backend-client boundary: a dev call is refused while prod holds."""
    lock = tmp_path / "gpu.lock"

    async def scenario() -> None:
        prod = _prod(lock)
        await prod.acquire("record")
        dev = _dev(lock)
        called = False

        def make_coro():  # type: ignore[no-untyped-def]
            nonlocal called
            called = True

            async def _c() -> str:
                return "should not run"

            return _c()

        with pytest.raises(AdmissionRefused):
            await dev.guarded_call(make_coro, label="translate")
        assert not called, "the backend call ran despite a refused admission"
        await prod.release()

    asyncio.run(scenario())


def test_guarded_call_preempted_mid_flight(tmp_path: Path) -> None:
    """A dev backend call in flight is aborted when prod reserves the GPU."""
    lock = tmp_path / "gpu.lock"

    async def scenario() -> None:
        dev = _dev(lock, poll_interval_s=0.02, acquire_timeout_s=5.0)
        prod = _prod(lock, poll_interval_s=0.02, acquire_timeout_s=5.0)
        await dev.acquire("finalize")  # coarse session held by dev
        aborted = asyncio.Event()

        def make_coro():  # type: ignore[no-untyped-def]
            async def _c() -> str:
                try:
                    await asyncio.sleep(30)
                except asyncio.CancelledError:
                    aborted.set()
                    raise
                return "done"

            return _c()

        async def dev_call() -> None:
            with contextlib.suppress(PreemptedByProd):
                # re-entrant under the coarse session; preemptible by prod
                await dev.guarded_call(make_coro, label="translate")
            await dev.release()

        call = asyncio.create_task(dev_call())
        acq = asyncio.create_task(prod.acquire("record"))
        await asyncio.wait_for(asyncio.gather(call, acq), timeout=4.0)
        assert aborted.is_set()
        assert prod.held
        await prod.release()

    asyncio.run(scenario())


def test_guarded_call_completes_for_prod(tmp_path: Path) -> None:
    lock = tmp_path / "gpu.lock"

    async def scenario() -> None:
        prod = _prod(lock, poll_interval_s=0.02)

        def make_coro():  # type: ignore[no-untyped-def]
            async def _c() -> str:
                await asyncio.sleep(0.05)
                return "ok"

            return _c()

        result = await prod.guarded_call(make_coro, label="translate")
        assert result == "ok"
        assert not prod.held  # released after the call

    asyncio.run(scenario())


def test_prod_outranks_concurrent_idle_acquire(tmp_path: Path) -> None:
    lock = tmp_path / "gpu.lock"

    async def scenario() -> None:
        prod = _prod(lock, poll_interval_s=0.02)
        await prod.acquire("record")
        assert prod.held
        # A dev acquire while prod holds is refused, not queued.
        dev = _dev(lock)
        with pytest.raises(AdmissionRefused):
            await dev.acquire("reprocess")
        await prod.release()

    asyncio.run(scenario())


def test_dev_skips_full_audio_diarize(monkeypatch) -> None:
    """A0e: full-audio diarize is excluded from the dev shared-backend path.

    On a dev sidecar, _diarize_full_audio returns an empty result WITHOUT
    invoking the impl (which would hit the non-abortable pyannote backend).
    """
    monkeypatch.setenv("SCRIBE_INSTANCE", "dev")
    from meeting_scribe.runtime.gpu_admission import _reset_gpu_admission_for_tests

    _reset_gpu_admission_for_tests()
    from meeting_scribe.pipeline import diarize

    async def _boom(*a, **k):  # type: ignore[no-untyped-def]
        raise AssertionError("dev must not call the full-audio diarize impl")

    monkeypatch.setattr(diarize, "_diarize_full_audio_impl", _boom)

    async def scenario() -> None:
        result = await diarize._diarize_full_audio(b"\x00\x00", "http://pyannote:8001")
        assert not result.segments
        assert not result.exclusive_segments
        assert not result

    asyncio.run(scenario())


def test_prod_runs_full_audio_diarize(monkeypatch) -> None:
    """Prod still runs full-audio diarize (the impl is invoked)."""
    monkeypatch.delenv("SCRIBE_INSTANCE", raising=False)
    from meeting_scribe.runtime.gpu_admission import _reset_gpu_admission_for_tests

    _reset_gpu_admission_for_tests()
    from meeting_scribe.pipeline import diarize

    called = {"impl": False}

    async def _fake_impl(*a, **k):  # type: ignore[no-untyped-def]
        called["impl"] = True
        return diarize.DiarizeResult()

    monkeypatch.setattr(diarize, "_diarize_full_audio_impl", _fake_impl)

    async def scenario() -> None:
        await diarize._diarize_full_audio(b"\x00\x00", "http://pyannote:8001")

    asyncio.run(scenario())
    assert called["impl"], "prod did not invoke the full-audio diarize impl"


# ── A0d: dev never mutates shared backend lifecycle ──────────────


def test_dev_no_backend_recovery_flag(monkeypatch) -> None:
    from meeting_scribe.runtime.gpu_admission import dev_no_backend_recovery

    monkeypatch.delenv("SCRIBE_DEV_NO_BACKEND_RECOVERY", raising=False)
    assert dev_no_backend_recovery() is False
    monkeypatch.setenv("SCRIBE_DEV_NO_BACKEND_RECOVERY", "1")
    assert dev_no_backend_recovery() is True


def test_restart_container_noop_on_dev(monkeypatch) -> None:
    """The shared destructive primitive short-circuits on a dev sidecar."""
    monkeypatch.setenv("SCRIBE_DEV_NO_BACKEND_RECOVERY", "1")
    from meeting_scribe.server_support import backend_health

    async def _boom(*a, **k):  # type: ignore[no-untyped-def]
        raise AssertionError("dev must not spawn a docker restart")

    monkeypatch.setattr(backend_health.asyncio, "create_subprocess_exec", _boom)

    async def scenario() -> None:
        issued = await backend_health._restart_container("scribe-diarization")
        assert issued is False

    asyncio.run(scenario())


def test_auto_recreate_disabled_on_dev(monkeypatch) -> None:
    monkeypatch.setenv("SCRIBE_RELIABILITY_AUTO_RECREATE", "1")
    from meeting_scribe.runtime import recovery_supervisor

    monkeypatch.delenv("SCRIBE_DEV_NO_BACKEND_RECOVERY", raising=False)
    assert recovery_supervisor._auto_recreate_enabled() is True
    monkeypatch.setenv("SCRIBE_DEV_NO_BACKEND_RECOVERY", "1")
    assert recovery_supervisor._auto_recreate_enabled() is False


def test_deferred_diarization_teardown_skipped_on_dev(monkeypatch) -> None:
    monkeypatch.setenv("SCRIBE_DEV_NO_BACKEND_RECOVERY", "1")
    from meeting_scribe.infra import deployment
    from meeting_scribe.runtime import init as runtime_init

    def _boom(*a, **k):  # type: ignore[no-untyped-def]
        raise AssertionError("dev must not tear down the shared pyannote pod")

    monkeypatch.setattr(deployment, "apply_diarization_disable_teardown", _boom)

    async def scenario() -> None:
        await runtime_init._retry_deferred_diarization_teardown()  # must not raise

    asyncio.run(scenario())
