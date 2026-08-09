"""Regression: DELETE /api/meetings/{id} must refuse while a background
Phase B finalize task is still writing to the meeting directory.

The background-finalize path clears ``state.current_meeting`` the moment
recording stops (so a fresh meeting can start), but its finalize task
keeps writing to the same dir, and every storage write does
``mkdir(parents=True, exist_ok=True)``. So an ``rmtree`` mid-finalize
would be resurrected as a half-finalized, corrupt directory. The delete
route now returns 409 while the task is live.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from meeting_scribe.config import ServerConfig
from meeting_scribe.routes import meeting_crud, meeting_lifecycle
from meeting_scribe.runtime import state as runtime_state
from meeting_scribe.storage import MeetingStorage


@pytest.fixture
def isolated_storage(tmp_path, monkeypatch):
    meetings_dir = tmp_path / "meetings"
    meetings_dir.mkdir()
    storage = MeetingStorage(ServerConfig())
    storage._meetings_dir = meetings_dir
    monkeypatch.setattr(runtime_state, "storage", storage, raising=False)
    monkeypatch.setattr(runtime_state, "current_meeting", None, raising=False)
    monkeypatch.setattr(meeting_lifecycle, "_phase_b_tasks", {}, raising=False)
    return storage


def _make_meeting(storage: MeetingStorage, mid: str) -> None:
    d = storage._meetings_dir / mid
    d.mkdir(parents=True, exist_ok=True)
    (d / "meta.json").write_text(json.dumps({"meeting_id": mid, "state": "complete"}))


async def test_delete_refused_while_phase_b_running(isolated_storage):
    _make_meeting(isolated_storage, "m1")
    meeting_dir = isolated_storage._meetings_dir / "m1"

    # A never-finishing finalize task standing in for live Phase B.
    async def _never():
        await asyncio.Event().wait()

    task = asyncio.create_task(_never())
    meeting_lifecycle._phase_b_tasks["m1"] = task
    try:
        resp = await meeting_crud.delete_meeting("m1")
        assert resp.status_code == 409
        # The directory must NOT have been removed.
        assert meeting_dir.exists()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_delete_allowed_after_phase_b_done(isolated_storage):
    _make_meeting(isolated_storage, "m2")
    meeting_dir = isolated_storage._meetings_dir / "m2"

    async def _noop():
        return None

    task = asyncio.create_task(_noop())
    await task  # task is now done()
    meeting_lifecycle._phase_b_tasks["m2"] = task

    resp = await meeting_crud.delete_meeting("m2")
    assert resp.status_code == 200
    assert not meeting_dir.exists()


async def test_delete_allowed_when_no_phase_b_task(isolated_storage):
    _make_meeting(isolated_storage, "m3")
    meeting_dir = isolated_storage._meetings_dir / "m3"

    resp = await meeting_crud.delete_meeting("m3")
    assert resp.status_code == 200
    assert not meeting_dir.exists()
