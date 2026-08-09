"""Host-global GPU admission lease (cross-process arbitration).

The in-process :class:`meeting_scribe.runtime.gpu_lease.GpuLease` arbitrates
recording vs Phase-B *inside one process*. It cannot see a second front-end.
This module adds the missing layer: a host-global lease, backed by a ``flock``
on the shared file at :func:`meeting_scribe.paths.gpu_lock_path`, so the prod
``:443`` instance and the dev ``:8080`` sidecar arbitrate GPU use across
processes.

Contract (plan A0):

* **Prod always wins.** Prod (``role="prod"``, high priority) sets a shared
  ``reservation`` flag then acquires; its acquire is effectively non-blocking
  because dev yields on seeing the reservation. If a misbehaving dev does not
  yield within :data:`_ACQUIRE_TIMEOUT_S`, prod force-takes (the hard
  guarantee, not a tie-break).
* **Dev defers.** Dev (``role="dev"``, low priority) acquires only when prod is
  idle; its initial acquire is **non-blocking-refused** (:class:`AdmissionRefused`)
  if prod already holds. While dev holds, it polls the reservation flag at every
  chunk boundary (:meth:`check_preempt`) and on any in-flight abortable call
  (:meth:`run_preemptible`); on a prod reservation it releases immediately,
  raising :class:`PreemptedByProd` so the dev driver can persist progress and
  requeue.
* **Re-entrant per holder.** A coarse session-level acquire makes inner
  per-backend-call acquires free for the legitimate holder, while a caller from
  a non-holder (demo voice-clone, live TTS, any future GPU path) is
  admission-checked by construction.

Holder/reservation liveness is keyed on PID: a crashed holder's stale entry is
ignored (its PID is dead), so the lease self-heals across a process restart.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any, Final, Literal, TypeVar

from meeting_scribe import paths

logger = logging.getLogger(__name__)

T = TypeVar("T")

InstanceRole = Literal["prod", "dev"]

#: Priority by role. Higher wins; a reservation only outranks a strictly lower
#: holder, so prod (10) preempts dev (0) but never vice versa.
_PRIORITY: Final[dict[InstanceRole, int]] = {"prod": 10, "dev": 0}

#: How often dev polls the reservation flag while holding the lease.
_POLL_INTERVAL_S: Final[float] = 0.2

#: Upper bound on prod's wait for a dev holder to yield before force-taking.
#: Dev yields within one in-flight backend call (sub-second to a few seconds),
#: so this is only hit when dev is wedged or its abort path failed.
_ACQUIRE_TIMEOUT_S: Final[float] = 8.0


class AdmissionRefused(RuntimeError):
    """Dev's initial acquire was refused because prod holds the lease.

    Surfaced to the dev UI/CLI as a clear "prod is recording, try again when
    idle" error. Never raised for prod.
    """


class PreemptedByProd(Exception):
    """Prod reserved the GPU while a dev job held the lease.

    The dev driver catches this, persists progress, and requeues/aborts so prod
    acquires within one in-flight backend call.
    """


def _alive(pid: int) -> bool:
    """True if ``pid`` is a live process (used for stale-holder detection)."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by someone else
    return True


class GpuAdmission:
    """Cross-process GPU admission lease for one front-end instance.

    Parameters
    ----------
    role :
        ``"prod"`` (sovereign, never preempted) or ``"dev"`` (preemptible).
    lock_path :
        The shared ``flock`` file. Both instances must resolve the same path
        (see :func:`meeting_scribe.paths.gpu_lock_path`).
    pid :
        Override the holder PID (tests). Defaults to ``os.getpid()``.
    poll_interval_s / acquire_timeout_s :
        Tunables; tests pass small values to keep the preempt round-trip fast.
    """

    def __init__(
        self,
        *,
        role: InstanceRole,
        lock_path: Path,
        pid: int | None = None,
        poll_interval_s: float = _POLL_INTERVAL_S,
        acquire_timeout_s: float = _ACQUIRE_TIMEOUT_S,
    ) -> None:
        self._role: InstanceRole = role
        self._priority = _PRIORITY[role]
        self._lock_path = lock_path
        self._state_path = lock_path.with_name(lock_path.name + ".state.json")
        self._pid = pid if pid is not None else os.getpid()
        self._poll_interval_s = poll_interval_s
        self._acquire_timeout_s = acquire_timeout_s
        self._inproc = asyncio.Lock()
        self._depth = 0  # in-process re-entrancy refcount

    @property
    def role(self) -> InstanceRole:
        return self._role

    @property
    def held(self) -> bool:
        """True if this object currently holds the lease (any depth)."""
        return self._depth > 0

    # ─── cross-process state file (under flock) ───────────────────────

    @contextmanager
    def _flock(self):  # type: ignore[no-untyped-def]
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self._lock_path), os.O_RDWR | os.O_CREAT, 0o660)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _read_state(self) -> dict[str, Any]:
        try:
            raw = self._state_path.read_text(encoding="utf-8")
        except FileNotFoundError, NotADirectoryError, OSError:
            return {}
        try:
            data = json.loads(raw)
        except ValueError, TypeError:
            return {}
        return data if isinstance(data, dict) else {}

    def _write_state(self, state: dict[str, Any]) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._state_path.with_name(self._state_path.name + ".tmp")
        tmp.write_text(json.dumps(state), encoding="utf-8")
        os.replace(tmp, self._state_path)

    def _live(self, entry: Any) -> dict[str, Any] | None:
        """Return ``entry`` iff it is a live holder/reservation record."""
        if not isinstance(entry, dict):
            return None
        pid = entry.get("pid")
        if not isinstance(pid, int) or not _alive(pid):
            return None
        return entry

    def _is_self(self, entry: dict[str, Any]) -> bool:
        return entry.get("role") == self._role and entry.get("pid") == self._pid

    def _record(self, label: str) -> dict[str, Any]:
        return {
            "role": self._role,
            "pid": self._pid,
            "priority": self._priority,
            "ts": time.time(),
            "label": label,
        }

    # ─── public coarse API ────────────────────────────────────────────

    @asynccontextmanager
    async def session(self, label: str = "gpu"):  # type: ignore[no-untyped-def]
        """Coarse GPU work-session: acquire on enter, release on exit.

        ``async with gpu_admission().session("reprocess"):`` wraps a whole GPU
        driver. Inner per-call acquires (the backend clients) are then free for
        this holder by re-entrancy.
        """
        await self.acquire(label)
        try:
            yield self
        finally:
            await self.release()

    async def acquire(self, label: str = "gpu") -> None:
        """Acquire the host-global lease (re-entrant per holder).

        Prod: bounded-wait + reservation (effectively non-blocking).
        Dev: non-blocking; raises :class:`AdmissionRefused` if prod holds.
        """
        async with self._inproc:
            if self._depth > 0:
                self._depth += 1
                return
            if self._role == "prod":
                await self._acquire_prod(label)
            else:
                self._acquire_dev(label)
            self._depth = 1

    async def release(self) -> None:
        async with self._inproc:
            if self._depth == 0:
                return
            self._depth -= 1
            if self._depth > 0:
                return
            with self._flock():
                state = self._read_state()
                holder = state.get("holder")
                if isinstance(holder, dict) and self._is_self(holder):
                    state["holder"] = None
                # Clearing our own reservation too keeps the file tidy.
                res = state.get("reservation")
                if isinstance(res, dict) and self._is_self(res):
                    state["reservation"] = None
                self._write_state(state)

    def _acquire_dev(self, label: str) -> None:
        with self._flock():
            state = self._read_state()
            holder = self._live(state.get("holder"))
            if holder is None or self._is_self(holder):
                state["holder"] = self._record(label)
                self._write_state(state)
                return
            raise AdmissionRefused(
                f"GPU held by {holder.get('role')} (pid {holder.get('pid')}, "
                f"{holder.get('label')!r}); dev defers until prod is idle"
            )

    async def _acquire_prod(self, label: str) -> None:
        deadline = time.monotonic() + self._acquire_timeout_s
        while True:
            with self._flock():
                state = self._read_state()
                holder = self._live(state.get("holder"))
                if holder is None or self._is_self(holder):
                    state["holder"] = self._record(label)
                    res = state.get("reservation")
                    if isinstance(res, dict) and self._is_self(res):
                        state["reservation"] = None
                    self._write_state(state)
                    return
                if holder.get("priority", 0) < self._priority:
                    # Outrank the (dev) holder: reserve, then wait for it to yield.
                    state["reservation"] = self._record(label)
                    self._write_state(state)
                if time.monotonic() >= deadline:
                    # Holder did not yield in time (wedged / abort failed). Prod
                    # must win as a hard guarantee, so force-take.
                    logger.warning(
                        "prod force-taking GPU lease from unresponsive holder %r",
                        holder,
                    )
                    state["holder"] = self._record(label)
                    state["reservation"] = None
                    self._write_state(state)
                    return
            await asyncio.sleep(self._poll_interval_s)

    # ─── preemption checks (dev) ──────────────────────────────────────

    def reservation_pending(self) -> bool:
        """True if a strictly-higher-priority live reservation exists.

        Dev calls this at chunk boundaries; prod never sees one above itself.
        Prod short-circuits without touching the lock file: nothing outranks
        the top priority, so per-chunk checks on prod's live hot path cost
        nothing.
        """
        if self._priority >= max(_PRIORITY.values()):
            return False
        with self._flock():
            state = self._read_state()
            res = self._live(state.get("reservation"))
            return res is not None and res.get("priority", 0) > self._priority

    def check_preempt(self) -> None:
        """Raise :class:`PreemptedByProd` if a prod reservation is pending.

        Cheap chunk-boundary guard for chunk-yieldable dev drivers (the
        translation queue, ``synthesize_stream``, per-segment reprocess loops).
        """
        if self.reservation_pending():
            raise PreemptedByProd("prod reserved the GPU; dev yielding")

    async def guarded_call(
        self,
        make_coro: Callable[[], Awaitable[T]],
        *,
        label: str = "backend",
    ) -> T:
        """Run one abort-on-disconnect backend call under admission.

        The authoritative A0c boundary for single-shot GPU clients (ASR,
        translate, summary, non-streaming TTS): acquire (re-entrant, so free
        for a holder that already opened a coarse session), run the call
        preemptibly, release. ``make_coro`` is invoked only after admission is
        granted, so a refused dev acquire never leaves a dangling coroutine.

        Raises :class:`AdmissionRefused` (dev, prod already holds) or
        :class:`PreemptedByProd` (prod reserved mid-call).
        """
        await self.acquire(label)
        try:
            return await self.run_preemptible(make_coro())
        finally:
            await self.release()

    @asynccontextmanager
    async def guarded_stream(self, *, label: str = "backend-stream"):  # type: ignore[no-untyped-def]
        """Admission context for a chunk-yieldable backend stream.

        The authoritative A0c boundary for streaming GPU clients (the
        translation queue, ``synthesize_stream``): acquire on enter, release on
        exit. The caller must invoke :meth:`check_preempt` at each chunk
        boundary so a prod reservation yields the lease promptly.
        """
        await self.acquire(label)
        try:
            yield self
        finally:
            await self.release()

    async def run_preemptible(self, coro: Awaitable[T]) -> T:
        """Run one abort-on-disconnect dev call, cancelling it on preemption.

        Races ``coro`` (typically an in-flight httpx request that the backend
        aborts server-side on client disconnect) against the reservation poll.
        On a prod reservation, cancels the request (frees the lease, aborts the
        server-side compute) and raises :class:`PreemptedByProd`. Prod, having
        the top priority, never sees a reservation, so it runs ``coro`` to
        completion with one extra poll wakeup.
        """
        work: asyncio.Task[T] = asyncio.ensure_future(coro)
        try:
            while True:
                done, _pending = await asyncio.wait({work}, timeout=self._poll_interval_s)
                if work in done:
                    return work.result()
                if self.reservation_pending():
                    work.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await work
                    raise PreemptedByProd("prod reserved the GPU; dev call aborted")
        except BaseException:
            if not work.done():
                work.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await work
            raise


# ─── process-wide singleton ──────────────────────────────────────────


def instance_role() -> InstanceRole:
    """Resolve this process's role from the environment.

    ``SCRIBE_INSTANCE=dev`` marks the sidecar; anything else is prod. The dev
    systemd unit sets it in its A3 env block.
    """
    return "dev" if os.environ.get("SCRIBE_INSTANCE") == "dev" else "prod"


def dev_no_backend_recovery() -> bool:
    """True if this process must never mutate shared backend lifecycle (A0d).

    Set via ``SCRIBE_DEV_NO_BACKEND_RECOVERY=1`` in the dev unit's env block.
    Under it, every pod/container restart/heal/reconcile path is short-circuited
    (the dev sidecar keeps passive health observation + local httpx client
    re-init only) so a dev instance never bounces the shared k3s backends out
    from under prod.
    """
    return os.environ.get("SCRIBE_DEV_NO_BACKEND_RECOVERY") == "1"


_singleton: GpuAdmission | None = None


def gpu_admission() -> GpuAdmission:
    """Process-wide :class:`GpuAdmission` singleton.

    Lazily constructed so test fixtures can build their own instances pointing
    at a shared temp lock without tripping the global.
    """
    global _singleton
    if _singleton is None:
        _singleton = GpuAdmission(
            role=instance_role(),
            lock_path=paths.gpu_lock_path(),
        )
    return _singleton


def _reset_gpu_admission_for_tests() -> None:
    """Test hook: drop the singleton so the next call constructs fresh."""
    global _singleton
    _singleton = None
