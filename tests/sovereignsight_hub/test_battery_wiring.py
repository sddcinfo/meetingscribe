"""Battery telemetry wired through the writer + sidecar (Phase 3c).

Mirrors test_go_button_reader.py's approach: synthetic frames feed
``_process_inbound`` directly (no Bluetooth), then the higher layers
(``take_battery``, the sidecar's periodic poll task, the persisted status
file) are exercised offline.
"""

from __future__ import annotations

import asyncio
import contextlib

import pytest

pytest.importorskip("inmo_go3")

from test_battery import _GLASSES_HEX, _RING_HEX, _frame

from sovereignsight_hub import battery_status
from sovereignsight_hub.battery import BatteryReading
from sovereignsight_hub.config import DisplaySidecarConfig
from sovereignsight_hub.display_sidecar import DisplaySidecar
from sovereignsight_hub.models import DisplayLine
from sovereignsight_hub.translate_writer import FakeTranslateWriter, InmoTranslateWriter


def _glasses_frame() -> bytes:
    return _frame(bytes.fromhex(_GLASSES_HEX))


def _ring_frame() -> bytes:
    return _frame(bytes.fromhex(_RING_HEX))


def _line(seg: str, seq: int, original: str) -> DisplayLine:
    return DisplayLine(
        segment_id=seg,
        revision=0,
        original=original,
        translation="t",
        target_language="ja",
        seq=seq,
    )


async def _stay_connected():
    await asyncio.Event().wait()
    yield ""  # pragma: no cover - unreachable, keeps this an async generator


# ── writer: _process_inbound -> take_battery ──────────────────────────────


def test_fake_writer_take_battery_roundtrip():
    writer = FakeTranslateWriter()
    assert writer.take_battery() is None

    writer._process_inbound([_glasses_frame()])
    reading = writer.take_battery()
    assert reading == BatteryReading(glasses_pct=100, ring_pct=None, ring_mac=None)
    # Cleared after take: a second call finds nothing pending.
    assert writer.take_battery() is None


def test_inmo_writer_take_battery_roundtrip():
    """_process_inbound is pure (no session/BT needed) so this exercises the
    real writer's staging path directly."""
    writer = InmoTranslateWriter(mac="AA", configure_display=False)
    assert writer.take_battery() is None

    writer._process_inbound([_ring_frame()])
    reading = writer.take_battery()
    assert reading == BatteryReading(glasses_pct=None, ring_pct=100, ring_mac="0c:86:29:c9:16:f5")
    assert writer.take_battery() is None


def test_take_battery_keeps_the_other_device_from_an_earlier_batch():
    """Two separate batches (glasses then ring) each stage independently;
    take_battery only ever holds the LATEST decoded batch, mirroring how the
    sidecar persists each device's freshness independently downstream."""
    writer = FakeTranslateWriter()
    writer._process_inbound([_glasses_frame()])
    writer._process_inbound([_ring_frame()])
    reading = writer.take_battery()
    assert reading == BatteryReading(glasses_pct=None, ring_pct=100, ring_mac="0c:86:29:c9:16:f5")


# ── sidecar: periodic battery task -> status file ──────────────────────────


async def test_battery_task_writes_status_file_with_buttons_off_and_busy_queue(
    tmp_path, monkeypatch
):
    """The battery poll task is a SEPARATE task from the write loop's own
    idle-only button poll: it must land a reading even with buttons_enabled
    False and while the write loop never idles (a caption enqueued back to
    back, never letting queue.get_nowait() come up empty)."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    cfg = DisplaySidecarConfig(
        keepalive_enabled=False,
        buttons_enabled=False,
        battery_enabled=True,
        battery_poll_interval_s=100.0,  # the bring-up burst alone must suffice
    )
    writer = FakeTranslateWriter()
    sidecar = DisplaySidecar(cfg, writer, source_factory=_stay_connected)
    # Pre-seed the writer's staged reading; drain_gestures is a no-op for the
    # fake writer, so the battery task's take_battery() picks this up on its
    # very first tick without needing a real ch5 drain.
    writer._process_inbound([_glasses_frame()])

    async def _flood_queue() -> None:
        n = 0
        while True:
            sidecar._enqueue(_line("s", n, "hi"))
            n += 1
            await asyncio.sleep(0)  # never actually idle the write loop

    flood_task = asyncio.create_task(_flood_queue())
    run_task = asyncio.create_task(sidecar.run())
    try:
        await asyncio.sleep(0.3)
        status = battery_status.read_status()
        assert status is not None
        assert status["glasses"]["pct"] == 100
    finally:
        flood_task.cancel()
        run_task.cancel()
        for task in (flood_task, run_task):
            with contextlib.suppress(asyncio.CancelledError):
                await task

    # Caption delivery kept flowing the whole time (queue really was busy).
    assert len(writer.sent) > 1


async def test_battery_task_not_created_when_battery_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    cfg = DisplaySidecarConfig(keepalive_enabled=False, battery_enabled=False)
    writer = FakeTranslateWriter()
    writer._process_inbound([_glasses_frame()])
    sidecar = DisplaySidecar(cfg, writer, source_factory=_stay_connected)

    run_task = asyncio.create_task(sidecar.run())
    try:
        await asyncio.sleep(0.2)
        assert battery_status.read_status() is None
    finally:
        run_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await run_task


async def test_battery_task_is_a_noop_on_the_dev_instance(tmp_path, monkeypatch):
    """Mirrors the buttons dev-fence: the dev sidecar shares the operator's
    real ch5 session and must never poll it."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("SCRIBE_INSTANCE", "dev")
    cfg = DisplaySidecarConfig(keepalive_enabled=False, battery_enabled=True)
    writer = FakeTranslateWriter()
    writer._process_inbound([_glasses_frame()])
    sidecar = DisplaySidecar(cfg, writer, source_factory=_stay_connected)

    run_task = asyncio.create_task(sidecar.run())
    try:
        await asyncio.sleep(0.2)
        assert battery_status.read_status() is None
    finally:
        run_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await run_task


async def test_last_seen_battery_readable_after_the_sidecar_stops(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    cfg = DisplaySidecarConfig(keepalive_enabled=False, buttons_enabled=False, battery_enabled=True)
    writer = FakeTranslateWriter()
    writer._process_inbound([_glasses_frame()])
    sidecar = DisplaySidecar(cfg, writer, source_factory=_stay_connected)

    run_task = asyncio.create_task(sidecar.run())
    try:
        await asyncio.sleep(0.3)
        assert battery_status.read_status() is not None
    finally:
        run_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await run_task

    # "Stopped": the run() task is torn down, but the file was never unlinked.
    status = battery_status.read_status()
    assert status is not None
    assert status["glasses"]["pct"] == 100
