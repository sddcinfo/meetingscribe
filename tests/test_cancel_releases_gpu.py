"""Cancel must release the GPU lease AND stop every late writer before deleting.

start_meeting acquires the host-global GPU admission (and recording lease) at
record start. Every stop path releases it; the cancel path did not, so after any
cancel the admission stayed held and the next record (or the dev sidecar) was
refused with HTTP 409 until a process restart. Cancel also used to cancel-and-
forget its background tasks and ignore in-flight ASR submits, then rmtree the
meeting dir, so a late append could write into a deleted meeting. These pin the
release, the bounded drain, and the gate-close-before-delete onto cancel.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import meeting_scribe.routes.meeting_lifecycle as _ml
from meeting_scribe.routes import meeting_finalize
from meeting_scribe.runtime import state


class _FakeAdmission:
    def __init__(self):
        self.releases = 0

    async def release(self) -> None:
        self.releases += 1


class _FakeAsr:
    def __init__(self):
        self.drained = False

    async def _drain_inflight_tasks(self) -> None:
        self.drained = True


def _common_patches(monkeypatch, tmp_path, fake_admission):
    monkeypatch.setattr(
        "meeting_scribe.runtime.gpu_admission.gpu_admission", lambda: fake_admission
    )
    monkeypatch.setattr(_ml, "_is_background_finalize_enabled", lambda: False)

    async def _noop_broadcast(_data):
        return None

    monkeypatch.setattr(_ml, "_broadcast_json", _noop_broadcast)
    monkeypatch.setattr(meeting_finalize, "_clear_active_meeting", lambda: None)
    monkeypatch.setattr("meeting_scribe.runtime.ephemeral.unmark_ephemeral", lambda _mid: None)
    monkeypatch.setattr(state, "current_meeting", SimpleNamespace(meeting_id="m-cancel"))
    monkeypatch.setattr(state, "audio_writer", None)
    monkeypatch.setattr(
        state, "storage", SimpleNamespace(_meeting_dir=lambda _mid: tmp_path / "absent")
    )


async def test_cancel_releases_gpu_admission(monkeypatch, tmp_path):
    fake = _FakeAdmission()
    _common_patches(monkeypatch, tmp_path, fake)

    resp = await meeting_finalize._cancel_meeting_locked()

    assert resp.status_code == 200
    assert fake.releases == 1  # admission released exactly once on cancel


async def test_cancel_drains_background_tasks_and_asr_and_closes_gate(monkeypatch, tmp_path):
    fake = _FakeAdmission()
    _common_patches(monkeypatch, tmp_path, fake)
    asr = _FakeAsr()
    monkeypatch.setattr(state, "asr_backend", asr)

    # A real background task that outlives the meeting: cancel must await it to
    # completion (cancelled), not orphan it.
    bg = asyncio.create_task(asyncio.sleep(30))
    monkeypatch.setattr(state, "_background_tasks", {bg})

    resp = await meeting_finalize._cancel_meeting_locked()

    assert resp.status_code == 200
    assert state.current_meeting is None  # storage gate closed
    assert asr.drained is True  # in-flight ASR submits drained
    assert bg.done()  # background task drained, not orphaned
