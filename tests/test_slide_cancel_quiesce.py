"""Cancel/delete must quiesce every slide writer before the meeting dir is
removed.

The cancel path drained background + ASR tasks but not the slide runner's
in-flight work: the main pipeline job AND the detached post-express
translated-PDF finalizer. A late slide write could recreate files into a
just-deleted tree. ``cancel_meeting_tasks`` cancels and awaits both, and the
cancel route calls it before ``rmtree``.
"""

from __future__ import annotations

import asyncio

import pytest

from meeting_scribe.slides.job import SlideJobRunner


async def _noop_translate(*_a, **_k):
    return None


async def _noop_broadcast(_d):
    return None


def _runner(tmp_path) -> SlideJobRunner:
    return SlideJobRunner(tmp_path, _noop_translate, _noop_broadcast)


@pytest.mark.asyncio
async def test_cancel_meeting_tasks_drains_detached_finalizer(tmp_path) -> None:
    """A tracked fire-and-forget writer (the translated-PDF finalizer) is
    cancelled and awaited, so it cannot write after the dir is deleted."""
    runner = _runner(tmp_path)
    started = asyncio.Event()

    async def long_writer() -> None:
        started.set()
        await asyncio.sleep(30)

    task = asyncio.create_task(long_writer())
    runner._track_detached(task)
    await started.wait()

    await runner.cancel_meeting_tasks("m1")

    assert task.cancelled() or task.done()
    assert task not in runner._detached_tasks  # done-callback discarded it


@pytest.mark.asyncio
async def test_cancel_meeting_tasks_cancels_current_job(tmp_path) -> None:
    runner = _runner(tmp_path)
    started = asyncio.Event()

    async def long_job() -> None:
        started.set()
        await asyncio.sleep(30)

    runner._current_task = asyncio.create_task(long_job())
    await started.wait()

    await runner.cancel_meeting_tasks("m1")

    assert runner._current_task.done()


@pytest.mark.asyncio
async def test_cancel_meeting_tasks_is_safe_with_no_work(tmp_path) -> None:
    runner = _runner(tmp_path)
    # No current job, no detached tasks: must be a clean no-op.
    await runner.cancel_meeting_tasks("m1")
    assert runner._detached_tasks == set()
