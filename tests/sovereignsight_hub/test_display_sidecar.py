"""End-to-end (offline): view stream -> queue -> fake BT writer -> lens lines."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator

import pytest
from pb_helpers import view_event

from sovereignsight_hub import lens_store
from sovereignsight_hub.config import DisplaySidecarConfig
from sovereignsight_hub.display_sidecar import DisplaySidecar, SidecarWorkerDied
from sovereignsight_hub.models import DisplayLine, LensMeetingMeta
from sovereignsight_hub.translate_writer import FakeTranslateWriter


async def _stay_connected() -> AsyncIterator[str]:
    """A view source that connects and never closes (no frames, stays open)."""
    await asyncio.Event().wait()
    yield ""  # pragma: no cover - unreachable, keeps this an async generator


async def make_source(items: list) -> AsyncIterator[str]:
    for it in items:
        if isinstance(it, (int, float)):
            await asyncio.sleep(it)
            continue
        yield it


async def test_full_pipeline_pushes_expected_bilingual_lines():
    cfg = DisplaySidecarConfig(queue_maxsize=32, catchup_idle_s=0.05)
    writer = FakeTranslateWriter()
    sidecar = DisplaySidecar(cfg, writer)
    await writer.open()

    items = [
        # Backlog replay: two completed segments; only the newest catches up.
        view_event("s1", 0, True, "old one", "done", "furui"),
        view_event("s2", 0, True, "recent one", "done", "saikin"),
        0.15,  # replay done
        # Live: an in-progress event (filtered), then a completed one.
        view_event("s3", 0, False, "typing", "in_progress", None),
        view_event("s3", 1, True, "typed", "done", "nyuuryoku"),
    ]
    vc = await sidecar.run_once(make_source(items), drain=True)

    delivered = [(line.original, line.translation) for line in writer.sent]
    assert delivered == [("recent one", "saikin"), ("typed", "nyuuryoku")]
    assert vc.filtered_out == 1
    assert sidecar.dropped == 0
    assert writer.opened is True


async def test_reconnect_forwards_backlog_between_shown_and_newest():
    """The sidecar carries the last-shown seq across a reconnect: the first
    connect collapses the backlog to the newest line, the reconnect forwards every
    replayed line after it (not just the newest again)."""
    cfg = DisplaySidecarConfig(queue_maxsize=32, catchup_idle_s=0.05)
    writer = FakeTranslateWriter()
    sidecar = DisplaySidecar(cfg, writer)
    await writer.open()

    def replay(*seqs: int) -> list:
        items = [view_event(f"s{n}", 0, True, f"line {n}", "done", f"T{n}", seq=n) for n in seqs]
        items.append(0.15)  # idle gap flushes catch-up
        return items

    # First connect: journal has seq 1, 2; collapse to the newest (seq 2).
    await sidecar.run_once(make_source(replay(1, 2)), drain=True)
    assert [line.seq for line in writer.sent] == [2]

    # Reconnect: journal now replays 1..5; forward the tail after seq 2.
    await sidecar.run_once(make_source(replay(1, 2, 3, 4, 5)), drain=True)
    assert [line.seq for line in writer.sent] == [2, 3, 4, 5]


class _FakeKeepalive:
    """A keepalive whose ready state the test drives, no BT/PipeWire."""

    def __init__(self) -> None:
        self.ready = asyncio.Event()
        self.started = False
        self.stopped = False

    async def start(self) -> None:
        self.started = True
        self.ready.set()

    async def stop(self) -> None:
        self.stopped = True
        self.ready.clear()


async def test_run_once_does_not_build_keepalive():
    """The dry-run / run_once path never constructs or spawns a keepalive."""
    cfg = DisplaySidecarConfig(queue_maxsize=32, catchup_idle_s=0.05)
    writer = FakeTranslateWriter()
    sidecar = DisplaySidecar(cfg, writer)
    await writer.open()

    items = [view_event("s1", 0, True, "hi", "done", "yaa"), 0.1]
    await sidecar.run_once(make_source(items), drain=True)

    assert sidecar.keepalive is None
    assert [line.original for line in writer.sent] == ["hi"]


async def test_write_loop_pauses_until_keepalive_ready():
    """A lens send waits while ``keepalive.ready`` is clear and fires once set."""
    cfg = DisplaySidecarConfig(queue_maxsize=32, keepalive_ready_timeout_s=5.0)
    writer = FakeTranslateWriter()
    ka = _FakeKeepalive()  # ready starts clear (a respawn is in flight)
    sidecar = DisplaySidecar(cfg, writer, keepalive=ka)
    await writer.open()

    sidecar._enqueue(
        DisplayLine(
            segment_id="s1",
            revision=0,
            original="hi",
            translation="yaa",
            target_language="ja",
            seq=1,
        )
    )
    task = asyncio.create_task(sidecar._write_loop())
    try:
        await asyncio.sleep(0.05)
        assert writer.sent == []  # paused: the sink is not confirmed active

        ka.ready.set()  # keepalive re-activated the sink
        await asyncio.sleep(0.05)
        assert [line.original for line in writer.sent] == ["hi"]  # resumed
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


# --- worker supervision (1b): a dead worker must not hide behind an active unit ---


async def test_worker_death_raises_and_records_worker_error(tmp_path):
    """A worker task dying while the reader stays connected must fail the process
    (nonzero exit for Restart=on-failure) and stamp the error into health, not let
    the reader reconnect forever over a silently dead lens."""
    cfg = DisplaySidecarConfig(keepalive_enabled=False, lens_runtime_root=str(tmp_path))
    writer = FakeTranslateWriter()
    sidecar = DisplaySidecar(cfg, writer, source_factory=_stay_connected)
    sidecar.coordinator.set_meeting(LensMeetingMeta(meeting_id="m1"))

    async def boom() -> None:
        raise RuntimeError("writer boom")

    # Inject a writer-task failure; the view WS source stays open (never closes).
    sidecar._write_loop = boom

    with pytest.raises(SidecarWorkerDied):
        await sidecar.run()

    health = lens_store.read_health(lens_store.lens_dir(str(tmp_path), "m1"))
    assert health is not None
    assert health["worker_error"] is not None
    assert "writer boom" in health["worker_error"]
    assert health["state"] == "error"


async def test_clean_cancel_records_no_worker_error(tmp_path):
    """A normal shutdown cancel is NOT a worker death: it must exit cleanly with no
    false error record and no SidecarWorkerDied."""
    cfg = DisplaySidecarConfig(
        keepalive_enabled=False, lens_runtime_root=str(tmp_path), reconnect_backoff_s=0.05
    )
    writer = FakeTranslateWriter()
    sidecar = DisplaySidecar(cfg, writer, source_factory=_stay_connected)
    sidecar.coordinator.set_meeting(LensMeetingMeta(meeting_id="m1"))

    task = asyncio.create_task(sidecar.run())
    await asyncio.sleep(0.1)  # healthy: workers alive, reader blocked on the open WS
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    health = lens_store.read_health(lens_store.lens_dir(str(tmp_path), "m1"))
    assert health is not None
    assert health["worker_error"] is None
    assert health["state"] != "error"
