"""GO3 button reader -> serialized dispatch (Phase 2 sidecar wiring).

Synthetic inbound frames (built with the driver's own Writer + framing, reused
from ``test_go_key``) feed the reader (``_process_inbound`` -> ``take_gestures``);
the sidecar normalizes them (injected clock) and applies each through the single
serialized action worker, with the server client mocked so the exact endpoint +
body per gesture is asserted with no Bluetooth and no server.
"""

from __future__ import annotations

import asyncio
import contextlib

import pytest

pytest.importorskip("inmo_go3")

from test_go_key import _FakeClock, _frame, _ring_payload, _sound_payload, _touch_payload

from inmo_go3.core import enums as E
from sovereignsight_hub.config import DisplaySidecarConfig
from sovereignsight_hub.display_sidecar import DisplaySidecar
from sovereignsight_hub.go_key import GoGesture, GoKeyNormalizer, SoundEventType, TouchActionType
from sovereignsight_hub.models import DisplayLine
from sovereignsight_hub.translate_writer import FakeTranslateWriter


class _RecordingControl:
    """A ServerControlClient stand-in that records (path, body) per POST."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def post_json(self, path: str, body: dict) -> dict:
        self.calls.append((path, body))
        return {}


class _OrderingControl:
    """Records action start/end so a serialization violation would interleave them."""

    def __init__(self) -> None:
        self.order: list[tuple[str, str]] = []

    async def post_json(self, path: str, body: dict) -> dict:
        self.order.append(("start", path))
        await asyncio.sleep(0.01)  # a window a concurrent worker could interleave in
        self.order.append(("end", path))
        return {}


def _writer_with_frames(frames: list[bytes]) -> FakeTranslateWriter:
    writer = FakeTranslateWriter()
    writer._process_inbound(frames)
    return writer


def _click_frames() -> list[bytes]:
    # One GO single-click press: mirrors on sound + ring (the temple single click
    # is the proto3 default, omitted on the wire, so touch carries nothing here).
    return [
        _frame(_sound_payload(int(SoundEventType.SINGLE_CLICK))),
        _frame(_ring_payload(int(E.RingKeyCode.GO_CLICK))),
    ]


def _long_press_frames() -> list[bytes]:
    return [
        _frame(_sound_payload(int(SoundEventType.LONG_PRESS))),
        _frame(_ring_payload(int(E.RingKeyCode.GO_LONG_PRESS))),
        _frame(_touch_payload(int(TouchActionType.PRESS_AND_HOLD))),
    ]


def _sidecar(writer, control) -> DisplaySidecar:
    sidecar = DisplaySidecar(DisplaySidecarConfig(keepalive_enabled=False), writer)
    sidecar._server_control = control
    sidecar._normalizer = GoKeyNormalizer(clock=_FakeClock())
    return sidecar


async def _dispatch_and_drain(sidecar: DisplaySidecar) -> None:
    worker = asyncio.create_task(sidecar._gesture_action_worker())
    try:
        await sidecar._dispatch_pending_gestures()
        await asyncio.wait_for(sidecar._gesture_action_queue().join(), timeout=1.0)
    finally:
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker


def _line(seg: str, seq: int, original: str) -> DisplayLine:
    return DisplayLine(
        segment_id=seg,
        revision=0,
        original=original,
        translation="t",
        target_language="ja",
        seq=seq,
    )


async def test_one_long_press_three_carriers_dispatches_one_toggle():
    sidecar = _sidecar(_writer_with_frames(_long_press_frames()), _RecordingControl())
    await _dispatch_and_drain(sidecar)
    assert sidecar._server_control.calls == [
        ("/api/admin/audio/tts/track/toggle", {"track": "glasses"})
    ]


async def test_click_dispatches_display_mode_cycle():
    sidecar = _sidecar(_writer_with_frames(_click_frames()), _RecordingControl())
    await _dispatch_and_drain(sidecar)
    assert sidecar._server_control.calls == [("/api/admin/audio/glasses/display-mode/cycle", {})]


@pytest.mark.parametrize(
    "action, expected",
    [
        (
            TouchActionType.SWIPE_Y_ADD,
            ("/api/admin/audio/glasses/brightness/adjust", {"direction": "up"}),
        ),
        (
            TouchActionType.SWIPE_Y_MINUS,
            ("/api/admin/audio/glasses/brightness/adjust", {"direction": "down"}),
        ),
        (
            TouchActionType.SWIPE_X_ADD,
            ("/api/admin/audio/glasses/volume/adjust", {"direction": "up"}),
        ),
        (
            TouchActionType.SWIPE_X_MINUS,
            ("/api/admin/audio/glasses/volume/adjust", {"direction": "down"}),
        ),
    ],
)
async def test_swipes_map_to_brightness_and_volume(action, expected):
    sidecar = _sidecar(
        _writer_with_frames([_frame(_touch_payload(int(action)))]), _RecordingControl()
    )
    await _dispatch_and_drain(sidecar)
    assert sidecar._server_control.calls == [expected]


async def test_two_rapid_gestures_dispatch_in_order_via_single_worker():
    # A click then a swipe-up in one batch: the normalizer emits both, and the
    # single worker applies them strictly in order, never overlapping.
    frames = _click_frames() + [_frame(_touch_payload(int(TouchActionType.SWIPE_Y_ADD)))]
    control = _OrderingControl()
    sidecar = _sidecar(_writer_with_frames(frames), control)
    await _dispatch_and_drain(sidecar)
    assert control.order == [
        ("start", "/api/admin/audio/glasses/display-mode/cycle"),
        ("end", "/api/admin/audio/glasses/display-mode/cycle"),
        ("start", "/api/admin/audio/glasses/brightness/adjust"),
        ("end", "/api/admin/audio/glasses/brightness/adjust"),
    ]


async def test_queued_caption_preempts_a_pending_gesture_poll():
    # A gesture is pending AND a caption is queued: the caption is delivered (the
    # loop drains the queue first), and the gesture still dispatches on the idle
    # poll, so neither is dropped.
    control = _RecordingControl()
    sidecar = _sidecar(_writer_with_frames(_click_frames()), control)
    writer = sidecar.writer
    sidecar._enqueue(_line("s1", 1, "hi"))

    worker = asyncio.create_task(sidecar._gesture_action_worker())
    loop_task = asyncio.create_task(sidecar._write_loop())
    try:
        await asyncio.sleep(0.3)
        assert [line.original for line in writer.sent] == ["hi"]
        assert control.calls == [("/api/admin/audio/glasses/display-mode/cycle", {})]
    finally:
        loop_task.cancel()
        worker.cancel()
        for task in (loop_task, worker):
            with contextlib.suppress(asyncio.CancelledError):
                await task


async def test_double_click_freezes_then_resumes_captions():
    writer = FakeTranslateWriter()
    sidecar = DisplaySidecar(DisplaySidecarConfig(keepalive_enabled=False), writer)

    await sidecar._run_gesture_action(GoGesture.DOUBLE_CLICK)
    assert sidecar._frozen is True

    sidecar._enqueue(_line("s1", 1, "hi"))
    loop_task = asyncio.create_task(sidecar._write_loop())
    try:
        await asyncio.sleep(0.15)
        assert writer.sent == []  # frozen: the caption is skipped, last frame holds

        await sidecar._run_gesture_action(GoGesture.DOUBLE_CLICK)  # a second tap resumes
        assert sidecar._frozen is False
        sidecar._enqueue(_line("s2", 2, "bye"))
        await asyncio.sleep(0.15)
        assert [line.original for line in writer.sent] == ["bye"]
    finally:
        loop_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await loop_task


async def test_dev_instance_makes_button_dispatch_a_no_op(monkeypatch):
    monkeypatch.setenv("SCRIBE_INSTANCE", "dev")
    control = _RecordingControl()
    sidecar = _sidecar(_writer_with_frames(_click_frames()), control)
    writer = sidecar.writer
    sidecar._enqueue(_line("s1", 1, "hi"))

    loop_task = asyncio.create_task(sidecar._write_loop())
    try:
        await asyncio.sleep(0.3)
        assert [line.original for line in writer.sent] == ["hi"]  # captions still flow
        assert control.calls == []  # buttons are a no-op on the dev sidecar
    finally:
        loop_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await loop_task
