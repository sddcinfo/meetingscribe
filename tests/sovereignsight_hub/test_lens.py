"""Lens preview: storage, OCR verdict, capture coordinator, delivery, meta.

All hermetic: no Bluetooth, no Tesseract binary (the OCR extractor is injected),
no meeting-scribe server. The capture path is driven through FakeTranslateWriter.
"""

from __future__ import annotations

import asyncio
import time

from sovereignsight_hub import lens_ocr, lens_store
from sovereignsight_hub.config import DisplaySidecarConfig
from sovereignsight_hub.display_sidecar import DisplaySidecar
from sovereignsight_hub.lens_capture import LensCaptureCoordinator
from sovereignsight_hub.models import (
    DisplayLine,
    LensMeetingMeta,
    SendOutcome,
    parse_language_pair,
    parse_meeting_end,
    parse_meeting_meta,
)
from sovereignsight_hub.translate_writer import FakeTranslateWriter

# A byte blob that sniffs as a PNG (magic only); the injected OCR extractor means
# the pixels never need to decode for the coordinator/store tests.
_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def _line(original="hello", translation="こんにちは", *, src="en", tgt="ja", seq=1) -> DisplayLine:
    return DisplayLine(
        segment_id="s",
        revision=0,
        original=original,
        translation=translation,
        target_language=tgt,
        source_language=src,
        seq=seq,
    )


# --- storage -------------------------------------------------------------


def test_lens_dir_never_under_durable_or_tmp():
    # An ephemeral, memory-backed lens path resolves under the runtime root only,
    # never a durable meetings tree or plain /tmp.
    runtime = "/run/user/1000/meeting-scribe-lens"
    resolved = str(lens_store.lens_dir(runtime, "m-123"))
    assert resolved.startswith(runtime)
    assert "/data/meeting-scribe/meetings" not in resolved
    assert not resolved.startswith("/tmp")


def test_publish_frame_ring_is_bounded(tmp_path):
    directory = lens_store.lens_dir(str(tmp_path), "m1")
    verdict = lens_store.Verdict(verdict="ok", score=1.0)
    for _ in range(20):
        assert (
            lens_store.publish_frame(
                directory, meeting_id="m1", image=_PNG, verdict=verdict, ring_size=5
            )
            is not None
        )
    frames = [p for p in directory.iterdir() if p.name.startswith("lens_")]
    assert len(frames) <= 5  # no unbounded growth
    manifest = lens_store.read_manifest(directory)
    assert manifest is not None
    # The manifest names a frame that still exists on disk.
    assert lens_store.frame_path(directory, manifest["frame_id"]) is not None


def test_publish_frame_rejects_non_image(tmp_path):
    directory = lens_store.lens_dir(str(tmp_path), "m1")
    assert (
        lens_store.publish_frame(
            directory, meeting_id="m1", image=b"not-an-image", verdict=lens_store.Verdict("ok")
        )
        is None
    )


def test_frame_path_rejects_traversal(tmp_path):
    directory = lens_store.lens_dir(str(tmp_path), "m1")
    assert lens_store.frame_path(directory, "../etc/passwd") is None
    assert lens_store.frame_path(directory, "not-hex!") is None


# --- OCR verdict (exact pair, per column) --------------------------------


def test_ocr_ok_when_both_columns_present():
    # A read that contains both the original and the translation is an ok.
    verdict = lens_ocr.evaluate(
        _PNG, _line(seq=7), delivered_seq=7, extractor=lambda _b: "hello world こんにちは"
    )
    assert verdict.verdict == "ok"
    assert verdict.delivered_ref == "seq:7"


def test_ocr_not_ok_when_one_column_only():
    # Only the original column readable: the missing translation blocks an ok.
    verdict = lens_ocr.evaluate(_PNG, _line(), extractor=lambda _b: "hello")
    assert verdict.verdict == "mismatch"


def test_ocr_mismatch_on_stale_frame():
    # The frame shows an OLDER line's text, not the last delivered pair.
    current = _line(original="good morning", translation="おはよう")
    verdict = lens_ocr.evaluate(_PNG, current, extractor=lambda _b: "hello こんにちは")
    assert verdict.verdict == "mismatch"


def test_ocr_unavailable_when_not_en_ja():
    verdict = lens_ocr.evaluate(
        _PNG, _line(src="fr", tgt="de"), extractor=lambda _b: "bonjour hallo"
    )
    assert verdict.verdict == "unavailable"


def test_ocr_unavailable_when_extractor_absent():
    verdict = lens_ocr.evaluate(_PNG, _line(), extractor=lambda _b: None)
    assert verdict.verdict == "unavailable"


def test_ocr_unavailable_when_no_delivered_pair():
    verdict = lens_ocr.evaluate(_PNG, None, extractor=lambda _b: "anything")
    assert verdict.verdict == "unavailable"


# --- meta / terminal frame parsing ---------------------------------------


def test_parse_meeting_meta_active():
    meta = parse_meeting_meta(
        {"type": "meeting_started", "meeting_id": "m1", "instance_id": "prod", "ephemeral": True}
    )
    assert meta == LensMeetingMeta(meeting_id="m1", instance_id="prod", ephemeral=True)


def test_parse_meeting_meta_snapshot_minimal():
    # A minimal meeting_meta with just the id is still an active meta.
    meta = parse_meeting_meta({"type": "meeting_meta", "meeting_id": "m9"})
    assert meta is not None and meta.meeting_id == "m9"


def test_parse_meeting_end_terminal_and_idle():
    assert parse_meeting_end({"type": "meeting_stopped", "meeting_id": "m1"}) is True
    assert parse_meeting_end({"type": "meeting_cancelled", "meeting_id": "m1"}) is True
    # Idle snapshot: meeting_meta with no active id.
    assert parse_meeting_end({"type": "meeting_meta", "meeting_id": None}) is True
    # An active meta is NOT an end.
    assert parse_meeting_end({"type": "meeting_meta", "meeting_id": "m1"}) is False
    # A transcript event is neither.
    assert parse_meeting_end({"is_final": True}) is False


def test_meeting_started_frame_carries_pair_and_meta():
    frame = {
        "type": "meeting_started",
        "meeting_id": "m1",
        "instance_id": "prod",
        "ephemeral": False,
        "language_pair": ["en", "ja"],
    }
    assert parse_meeting_meta(frame) is not None
    assert parse_language_pair(frame) == ("en", "ja")


# --- capture coordinator --------------------------------------------------


async def _run_process_once(coord: LensCaptureCoordinator) -> None:
    task = asyncio.create_task(coord.process_loop())
    await asyncio.sleep(0.05)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


async def test_coordinator_captures_and_publishes(tmp_path):
    writer = FakeTranslateWriter(capture_image=_PNG)
    coord = LensCaptureCoordinator(
        writer,
        runtime_root=str(tmp_path),
        enabled=True,
        interval_s=0.0,
        extractor=lambda _b: "hello こんにちは",
    )
    coord.set_meeting(LensMeetingMeta(meeting_id="m1"))
    coord.record_delivery(SendOutcome(line=_line(seq=5), delivered=True, ts=time.time(), seq=5))
    await coord.grab_frame()
    await _run_process_once(coord)

    directory = lens_store.lens_dir(str(tmp_path), "m1")
    manifest = lens_store.read_manifest(directory)
    assert manifest is not None
    assert manifest["meeting_id"] == "m1"
    assert manifest["verdict"]["verdict"] == "ok"
    assert manifest["verdict"]["delivered_ref"] == "seq:5"


async def test_coordinator_clear_meeting_removes_frames(tmp_path):
    writer = FakeTranslateWriter(capture_image=_PNG)
    coord = LensCaptureCoordinator(
        writer, runtime_root=str(tmp_path), enabled=True, interval_s=0.0, extractor=lambda _b: "x"
    )
    coord.set_meeting(LensMeetingMeta(meeting_id="m1"))
    coord.record_delivery(SendOutcome(line=_line(seq=1), delivered=True, ts=time.time(), seq=1))
    await coord.grab_frame()
    await _run_process_once(coord)
    directory = lens_store.lens_dir(str(tmp_path), "m1")
    assert lens_store.read_manifest(directory) is not None

    coord.clear_meeting()
    assert not directory.exists()
    # Capture is off after a clear (idle), so nothing new is scheduled.
    assert coord.next_delay() is None


async def test_coordinator_drops_frame_on_meeting_transition(tmp_path):
    writer = FakeTranslateWriter(capture_image=_PNG)
    coord = LensCaptureCoordinator(
        writer, runtime_root=str(tmp_path), enabled=True, interval_s=0.0, extractor=lambda _b: "x"
    )
    coord.set_meeting(LensMeetingMeta(meeting_id="m1"))
    await coord.grab_frame()  # enqueues a job tagged m1
    coord.set_meeting(LensMeetingMeta(meeting_id="m2"))  # transition before processing
    await _run_process_once(coord)

    # The m1 frame must never be published under m2, and m1's dir was wiped.
    assert not lens_store.lens_dir(str(tmp_path), "m1").exists()
    assert lens_store.read_manifest(lens_store.lens_dir(str(tmp_path), "m2")) is None
    assert coord.captures_dropped >= 1


async def test_display_loop_ranks_translation_ahead_of_capture(tmp_path):
    # A capture is scheduled, but a queued line is drained FIRST (get_nowait
    # before any capture), so translation is not delayed by the capture cadence.
    writer = FakeTranslateWriter(capture_image=_PNG)
    cfg = DisplaySidecarConfig(
        capture_enabled=True,
        capture_interval_s=0.5,
        lens_runtime_root=str(tmp_path),
    )
    sidecar = DisplaySidecar(cfg, writer)
    sidecar.coordinator.set_meeting(LensMeetingMeta(meeting_id="m1"))
    line = _line(seq=1)
    sidecar.queue.put_nowait(line)

    write_task = asyncio.create_task(sidecar._write_loop())
    process_task = asyncio.create_task(sidecar.coordinator.process_loop())
    # The line must land well before the 0.5s capture interval elapses.
    deadline = asyncio.get_running_loop().time() + 0.2
    while not writer.sent and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.005)
    write_task.cancel()
    process_task.cancel()
    for task in (write_task, process_task):
        try:
            await task
        except asyncio.CancelledError:
            pass
    assert writer.sent == [line]


def test_delivery_outcome_only_delivered_scored(tmp_path):
    # A dropped (undelivered) line does not become the scored pair or the
    # recent-write health; a delivered line does.
    writer = FakeTranslateWriter(capture_image=_PNG)
    coord = LensCaptureCoordinator(writer, runtime_root=str(tmp_path), enabled=True)
    coord.set_meeting(LensMeetingMeta(meeting_id="m1"))
    coord.record_delivery(SendOutcome(line=_line(seq=5), delivered=True, ts=time.time(), seq=5))
    coord.record_delivery(SendOutcome(line=_line(seq=6), delivered=False, ts=time.time(), seq=6))

    health = lens_store.read_health(lens_store.lens_dir(str(tmp_path), "m1"))
    assert health is not None
    assert health["last_delivered_seq"] == 5  # the dropped seq 6 did not overwrite
    assert health["last_error"] == "translation send dropped"
