"""Fault injection: a hung/slow BT writer must never stall the WS reader."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

from pb_helpers import view_event

from sovereignsight_hub.config import DisplaySidecarConfig
from sovereignsight_hub.display_sidecar import DisplaySidecar
from sovereignsight_hub.translate_writer import FakeTranslateWriter


async def make_source(items: list) -> AsyncIterator[str]:
    for it in items:
        if isinstance(it, (int, float)):
            await asyncio.sleep(it)
            continue
        yield it


def _live_stream(count: int) -> list:
    # Leading gap so the reader leaves catch-up immediately, then N live lines.
    items: list = [0.05]
    for i in range(count):
        items.append(view_event(f"s{i}", 0, True, f"line {i}", "done", f"T{i}"))
    return items


async def test_hung_writer_does_not_stall_reader():
    cfg = DisplaySidecarConfig(queue_maxsize=4, catchup_idle_s=0.02)
    writer = FakeTranslateWriter(hang=True)
    sidecar = DisplaySidecar(cfg, writer)
    await writer.open()

    vc = await sidecar.run_once(make_source(_live_stream(30)))

    # The reader processed every qualifying line despite the writer being wedged.
    assert vc.emitted == 30
    # The writer is stuck on its first send, so nothing was ever delivered...
    assert writer.sent == []
    # ...and the queue stayed bounded by shedding the oldest lines.
    assert sidecar.dropped > 0
    assert sidecar.queue.qsize() <= cfg.queue_maxsize


async def test_slow_writer_delivers_in_order_within_capacity():
    cfg = DisplaySidecarConfig(queue_maxsize=64, catchup_idle_s=0.02)
    writer = FakeTranslateWriter(delay_s=0.001)
    sidecar = DisplaySidecar(cfg, writer)
    await writer.open()

    vc = await sidecar.run_once(make_source(_live_stream(5)), drain=True)

    assert vc.emitted == 5
    assert sidecar.dropped == 0
    assert [line.original for line in writer.sent] == [f"line {i}" for i in range(5)]


async def test_reader_finishes_even_if_writer_never_releases():
    # A stronger statement of the invariant: run_once returns promptly (the
    # reader is never blocked on the writer), verified by a wall-clock bound.
    cfg = DisplaySidecarConfig(queue_maxsize=2, catchup_idle_s=0.02)
    writer = FakeTranslateWriter(hang=True)
    sidecar = DisplaySidecar(cfg, writer)
    await writer.open()

    await asyncio.wait_for(sidecar.run_once(make_source(_live_stream(50))), timeout=2.0)
