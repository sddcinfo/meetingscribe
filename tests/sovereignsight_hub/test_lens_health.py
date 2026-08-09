"""1d: observable + honest lens health (real per-stage state, not delivery-age).

The record must aggregate the pipeline counters, advance during silence via a
heartbeat, carry per-stage errors that each clear on THEIR OWN stage's next
success, and derive a state (idle / flowing / stalled / error) that reads a quiet
meeting as idle rather than a stall.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator

from pb_helpers import meta_event, view_event

from sovereignsight_hub import lens_store
from sovereignsight_hub.config import DisplaySidecarConfig
from sovereignsight_hub.display_sidecar import DisplaySidecar
from sovereignsight_hub.lens_capture import LensCaptureCoordinator
from sovereignsight_hub.models import DisplayLine, LensMeetingMeta, SendOutcome
from sovereignsight_hub.translate_writer import FakeTranslateWriter

_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def _line(seq: int = 1) -> DisplayLine:
    return DisplayLine(
        segment_id="s",
        revision=0,
        original="hello",
        translation="こんにちは",
        target_language="ja",
        source_language="en",
        seq=seq,
    )


def _snapshot(*, last_qualified_ts=None, queue_pending=0) -> dict:
    return {"last_qualified_ts": last_qualified_ts, "counters": {"queue_pending": queue_pending}}


def _coord(tmp_path, *, provider=None, capture_image=_PNG) -> LensCaptureCoordinator:
    writer = FakeTranslateWriter(capture_image=capture_image)
    coord = LensCaptureCoordinator(
        writer,
        runtime_root=str(tmp_path),
        enabled=True,
        interval_s=0.0,
        extractor=lambda _b: "hello こんにちは",
        metrics_provider=provider or (lambda: _snapshot()),
    )
    coord.set_meeting(LensMeetingMeta(meeting_id="m1"))
    return coord


def _health(tmp_path) -> dict:
    health = lens_store.read_health(lens_store.lens_dir(str(tmp_path), "m1"))
    assert health is not None
    return health


async def make_source(items: list) -> AsyncIterator[str]:
    for it in items:
        if isinstance(it, (int, float)):
            await asyncio.sleep(it)
            continue
        yield it


# --- derived state ---------------------------------------------------------


def test_state_idle_on_quiet_meeting(tmp_path):
    # A quiet meeting has no qualified lines and no error, so it reads as idle
    # rather than stalled (the distinction this whole state machine exists for).
    coord = _coord(tmp_path, provider=lambda: _snapshot(last_qualified_ts=None))
    health = coord._health()
    assert health["state"] == "idle"
    assert health["last_error"] is None


def test_state_flowing_when_deliveries_recent(tmp_path):
    coord = _coord(tmp_path, provider=lambda: _snapshot(last_qualified_ts=time.time()))
    coord.record_delivery(SendOutcome(line=_line(1), delivered=True, ts=time.time(), seq=1))
    assert coord._health()["state"] == "flowing"


def test_state_stalled_when_qualified_advances_without_delivery(tmp_path):
    # Reader keeps emitting / the queue is pending, but nothing lands: stalled.
    coord = _coord(
        tmp_path, provider=lambda: _snapshot(last_qualified_ts=time.time(), queue_pending=3)
    )
    assert coord._h_delivered_ts is None
    assert coord._health()["state"] == "stalled"


def test_state_error_when_a_stage_error_is_active(tmp_path):
    coord = _coord(tmp_path, provider=lambda: _snapshot(last_qualified_ts=time.time()))
    coord._h_capture_error = "capture failed: boom"
    coord._h_capture_error_ts = time.time()
    health = coord._health()
    assert health["state"] == "error"
    assert health["capture_error"] == "capture failed: boom"
    assert health["last_error"] == "capture failed: boom"  # aggregate stays truthful


# --- per-stage errors clear on their OWN stage's next success --------------


class _ScriptedCaptureWriter(FakeTranslateWriter):
    """A fake writer whose screenshots follow a script (Exception -> raise)."""

    def __init__(self, results: list) -> None:
        super().__init__()
        self._results = list(results)

    async def capture_screenshot(self, deadline_s: float = 2.0) -> bytes | None:
        result = self._results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


async def test_capture_error_clears_on_next_capture_without_delivery(tmp_path):
    # A capture failure that recovers during SILENCE (no delivery) must clear and
    # leave the error state; a shared error field would go sticky here.
    writer = _ScriptedCaptureWriter([RuntimeError("grab boom"), _PNG])
    coord = LensCaptureCoordinator(
        writer,
        runtime_root=str(tmp_path),
        enabled=True,
        interval_s=0.0,
        extractor=lambda _b: "x",
        metrics_provider=lambda: _snapshot(last_qualified_ts=None),
    )
    coord.set_meeting(LensMeetingMeta(meeting_id="m1"))

    await coord.grab_frame()  # fails
    health = _health(tmp_path)
    assert health["capture_error"] is not None
    assert health["state"] == "error"

    await coord.grab_frame()  # succeeds, NO intervening delivery
    health = _health(tmp_path)
    assert health["capture_error"] is None
    assert health["state"] == "idle"  # quiet meeting, error is gone (not sticky)


async def test_send_error_survives_capture_success_and_clears_on_delivery(tmp_path):
    coord = _coord(tmp_path)
    coord.record_delivery(SendOutcome(line=_line(1), delivered=False, ts=time.time(), seq=1))
    assert coord._health()["send_error"] == "translation send dropped"

    # A successful capture is the CAPTURE stage's success, not the send stage's:
    # it must NOT clear the dropped-send error.
    await coord.grab_frame()
    assert coord._health()["send_error"] == "translation send dropped"

    # Only the next successful DELIVERY clears the send error.
    coord.record_delivery(SendOutcome(line=_line(2), delivered=True, ts=time.time(), seq=2))
    assert coord._health()["send_error"] is None


# --- heartbeat + aggregated counters --------------------------------------


async def test_heartbeat_advances_health_during_silence(tmp_path):
    coord = _coord(tmp_path)
    assert _health(tmp_path)["heartbeat_ts"] is None
    task = asyncio.create_task(coord.heartbeat_loop(0.02))
    try:
        await asyncio.sleep(0.06)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert _health(tmp_path)["heartbeat_ts"] is not None


async def test_health_carries_aggregated_counters_and_state(tmp_path):
    # A full pass through the sidecar publishes real counters + a flowing state,
    # not a bare last-delivered age.
    cfg = DisplaySidecarConfig(
        queue_maxsize=32, catchup_idle_s=0.05, lens_runtime_root=str(tmp_path)
    )
    writer = FakeTranslateWriter()
    sidecar = DisplaySidecar(cfg, writer)
    await writer.open()

    items = [
        meta_event(["en", "ja"], meeting_id="m1"),
        0.1,
        view_event(
            "s1", 0, True, "hello", "done", "こんにちは", target_language="ja", language="en", seq=1
        ),
    ]
    await sidecar.run_once(make_source(items), drain=True)

    health = _health(tmp_path)
    assert health["counters"]["emitted"] >= 1
    assert health["counters"]["queue_pending"] == 0  # drained
    assert health["last_delivered_seq"] == 1
    assert health["last_qualified_ts"] is not None
    assert health["heartbeat_ts"] is None  # run_once runs no heartbeat task
    assert health["state"] == "flowing"
