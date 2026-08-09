"""Glasses lens brightness/volume (0-100): the standalone SET controls.

Mirrors test_lens_display_mode.py's shape for the two simpler controls:

* the sidecar's _apply_brightness/_apply_volume schedule a tracked
  background task against the writer rather than call it synchronously (the
  writer methods are async, unlike the sync ``set_display_mode``);
* parse_glasses_brightness/parse_glasses_volume read their own dedicated
  control frames;
* the ViewClient on_brightness/on_volume wiring.

Unlike the display mode, neither value is reissued on reconnect (both
persist on the glasses hardware itself), so there is no meta-snapshot
carrier and no re-render-last-line behavior to cover here.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

from sovereignsight_hub.config import DisplaySidecarConfig
from sovereignsight_hub.display_sidecar import DisplaySidecar
from sovereignsight_hub.models import parse_glasses_brightness, parse_glasses_volume
from sovereignsight_hub.translate_writer import FakeTranslateWriter
from sovereignsight_hub.view_client import ViewClient

# ── sidecar: schedule as a tracked background task, never awaited ──────────


async def test_apply_brightness_schedules_a_tracked_task_and_forwards_to_writer():
    cfg = DisplaySidecarConfig(queue_maxsize=32, catchup_idle_s=0.05)
    writer = FakeTranslateWriter()
    sidecar = DisplaySidecar(cfg, writer)

    sidecar._apply_brightness(75)  # returns synchronously: only schedules a task

    assert len(sidecar._control_tasks) == 1
    task = next(iter(sidecar._control_tasks))
    assert not task.done()  # create_task only schedules it, it hasn't run yet

    await task  # let it run
    assert writer.brightness_sets == [75]
    # The done-callback discards the task once it completes, so the tracking
    # set never grows without bound.
    assert sidecar._control_tasks == set()


async def test_apply_volume_schedules_a_tracked_task_and_forwards_to_writer():
    cfg = DisplaySidecarConfig(queue_maxsize=32, catchup_idle_s=0.05)
    writer = FakeTranslateWriter()
    sidecar = DisplaySidecar(cfg, writer)

    sidecar._apply_volume(40)

    assert len(sidecar._control_tasks) == 1
    task = next(iter(sidecar._control_tasks))
    assert not task.done()

    await task
    assert writer.volume_sets == [40]
    assert sidecar._control_tasks == set()


async def test_apply_brightness_and_volume_can_be_in_flight_together():
    cfg = DisplaySidecarConfig(queue_maxsize=32, catchup_idle_s=0.05)
    writer = FakeTranslateWriter()
    sidecar = DisplaySidecar(cfg, writer)

    sidecar._apply_brightness(10)
    sidecar._apply_volume(90)
    assert len(sidecar._control_tasks) == 2

    await asyncio.gather(*sidecar._control_tasks)
    assert writer.brightness_sets == [10]
    assert writer.volume_sets == [90]
    assert sidecar._control_tasks == set()


# ── parse ────────────────────────────────────────────────────────────────


def test_parse_glasses_brightness_from_control_frame():
    frame = {"type": "glasses_brightness_changed", "brightness": 62}
    assert parse_glasses_brightness(frame) == 62


def test_parse_glasses_volume_from_control_frame():
    frame = {"type": "glasses_volume_changed", "volume": 10}
    assert parse_glasses_volume(frame) == 10


def test_parse_glasses_brightness_accepts_the_boundary_values():
    assert parse_glasses_brightness({"type": "glasses_brightness_changed", "brightness": 0}) == 0
    assert (
        parse_glasses_brightness({"type": "glasses_brightness_changed", "brightness": 100}) == 100
    )


def test_parse_glasses_brightness_ignores_absent_wrong_type_bool_or_out_of_range():
    assert parse_glasses_brightness({"type": "glasses_brightness_changed"}) is None
    assert (
        parse_glasses_brightness({"type": "glasses_brightness_changed", "brightness": "70"}) is None
    )
    assert (
        parse_glasses_brightness({"type": "glasses_brightness_changed", "brightness": True}) is None
    )
    assert (
        parse_glasses_brightness({"type": "glasses_brightness_changed", "brightness": 101}) is None
    )
    assert (
        parse_glasses_brightness({"type": "glasses_brightness_changed", "brightness": -1}) is None
    )
    assert parse_glasses_brightness({"segment_id": "s1", "text": "hi"}) is None
    assert parse_glasses_brightness("not a dict") is None


def test_parse_glasses_volume_ignores_absent_wrong_type_bool_or_out_of_range():
    assert parse_glasses_volume({"type": "glasses_volume_changed"}) is None
    assert parse_glasses_volume({"type": "glasses_volume_changed", "volume": "70"}) is None
    assert parse_glasses_volume({"type": "glasses_volume_changed", "volume": False}) is None
    assert parse_glasses_volume({"type": "glasses_volume_changed", "volume": 101}) is None
    assert parse_glasses_volume({"type": "glasses_volume_changed", "volume": -1}) is None
    assert parse_glasses_volume({"segment_id": "s1", "text": "hi"}) is None
    assert parse_glasses_volume("not a dict") is None


def test_parse_glasses_brightness_ignores_the_volume_frame_and_vice_versa():
    assert parse_glasses_brightness({"type": "glasses_volume_changed", "volume": 50}) is None
    assert parse_glasses_volume({"type": "glasses_brightness_changed", "brightness": 50}) is None


# ── ViewClient wiring ───────────────────────────────────────────────────


async def _source(items: list) -> AsyncIterator[str]:
    for it in items:
        if isinstance(it, (int, float)):
            await asyncio.sleep(it)
            continue
        yield it


async def test_view_client_calls_on_brightness_and_on_volume_and_does_not_count_filtered():
    brightness_seen: list[int] = []
    volume_seen: list[int] = []
    vc = ViewClient(
        emit=lambda _line: None,
        catchup_idle_s=0.05,
        on_brightness=brightness_seen.append,
        on_volume=volume_seen.append,
    )
    items = [
        0.1,  # idle first: go straight to live
        json.dumps({"type": "glasses_brightness_changed", "brightness": 33}),
        json.dumps({"type": "glasses_volume_changed", "volume": 66}),
    ]
    await vc.consume(_source(items))
    assert brightness_seen == [33]
    assert volume_seen == [66]
    # A control frame is not a transcript event: it must not inflate
    # filtered_out or emitted.
    assert vc.filtered_out == 0
    assert vc.emitted == 0
