"""Presentation teleprompter: sidecar identity/version guards + the render path.

Hermetic: the FakeTranslateWriter records presentation enters/exits/blocks, the
admin notes GET is a fake client, and the render path is driven either through
``_render_item`` (deterministic, one item at a time) or a short ``_write_loop``
run. Covers:

* identity + monotonic-version gating of the slide/deck/presentation frames;
* the meeting_meta snapshot adopting the full slide/presentation state;
* the generation- + deck-guarded notes fetch dropping a raced response;
* the write loop entering/exiting presentation exactly on the flip and rendering
  the held 2+2 block from CURRENT state (note before the first translation);
* ViewClient naming the new control frames (never counted as filtered transcript);
* OCR mismatch suppression while a presentation block is held.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import AsyncIterator, Callable

from sovereignsight_hub import lens_store
from sovereignsight_hub.config import DisplaySidecarConfig
from sovereignsight_hub.display_sidecar import DisplaySidecar
from sovereignsight_hub.display_sidecar_presentation import _RERENDER
from sovereignsight_hub.lens_capture import LensCaptureCoordinator
from sovereignsight_hub.models import (
    DisplayLine,
    LensMeetingMeta,
    SendOutcome,
    parse_presentation_meta,
    parse_presentation_mode_changed,
    parse_slide_change,
    parse_slide_deck_changed,
    parse_slide_notes_ready,
)
from sovereignsight_hub.translate_writer import FakeTranslateWriter
from sovereignsight_hub.view_client import ViewClient

# A byte blob that sniffs as a PNG (magic only); the injected OCR extractor means
# the pixels never need to decode for the capture-suppression test.
_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


class _FakeControl:
    """A ServerControlClient stand-in: hand back queued (or a fixed) get_json body."""

    def __init__(self, response: dict | None = None, *, responses: list | None = None) -> None:
        self._response = response
        self._responses = responses
        self.gets: list[str] = []

    async def get_json(self, path: str) -> dict | None:
        self.gets.append(path)
        if self._responses is not None:
            return self._responses.pop(0)
        return self._response

    async def post_json(self, path: str, body: dict) -> dict:
        return {}


def _sidecar(writer: FakeTranslateWriter | None = None, **cfg_kw) -> DisplaySidecar:
    writer = writer or FakeTranslateWriter()
    cfg = DisplaySidecarConfig(
        keepalive_enabled=False, buttons_enabled=False, capture_enabled=False, **cfg_kw
    )
    return DisplaySidecar(cfg, writer)


def _line(
    seg: str = "s1", *, original: str = "hello", translation: str = "こんにちは"
) -> DisplayLine:
    return DisplayLine(
        segment_id=seg,
        revision=0,
        original=original,
        translation=translation,
        target_language="ja",
        source_language="en",
        seq=1,
    )


def _meta(**over) -> dict:
    base = {
        "meeting_id": "m1",
        "deck_id": "d1",
        "current_slide_index": 0,
        "slide_state_version": 1,
        "presentation_mode": False,
        "presentation_version": 1,
    }
    base.update(over)
    return base


async def _drain_control_tasks(sidecar: DisplaySidecar) -> None:
    """Await any in-flight notes fetch tasks the reader-path handlers spawned."""
    for _ in range(5):
        tasks = list(sidecar._control_tasks)
        if not tasks:
            return
        await asyncio.gather(*tasks, return_exceptions=True)


async def _source(items: list) -> AsyncIterator[str]:
    for it in items:
        if isinstance(it, (int, float)):
            await asyncio.sleep(it)
            continue
        yield it


async def _wait_until(predicate: Callable[[], bool], *, timeout: float = 0.5) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate() and loop.time() < deadline:
        await asyncio.sleep(0.005)


# --- parse: the dropped frames are now named ---------------------------------


def test_parse_presentation_meta_carries_full_snapshot():
    frame = {
        "type": "meeting_meta",
        "meeting_id": "m1",
        "deck_id": "d1",
        "current_slide_index": 2,
        "slide_state_version": 5,
        "presentation_mode": True,
        "presentation_version": 3,
    }
    parsed = parse_presentation_meta(frame)
    assert parsed == {
        "meeting_id": "m1",
        "deck_id": "d1",
        "current_slide_index": 2,
        "slide_state_version": 5,
        "presentation_mode": True,
        "presentation_version": 3,
    }


def test_parse_presentation_meta_idle_snapshot_defaults_slide_fields():
    # No live meeting: id None, deck/slide absent, presentation still present.
    frame = {
        "type": "meeting_meta",
        "meeting_id": None,
        "presentation_mode": False,
        "presentation_version": 7,
    }
    parsed = parse_presentation_meta(frame)
    assert parsed["meeting_id"] is None
    assert parsed["deck_id"] is None
    assert parsed["current_slide_index"] is None
    assert parsed["slide_state_version"] == 0
    assert parsed["presentation_version"] == 7


def test_parse_presentation_meta_none_without_version():
    # meeting_started never carries presentation_version, so it never clobbers.
    assert parse_presentation_meta({"type": "meeting_started", "meeting_id": "m1"}) is None
    assert parse_presentation_meta({"segment_id": "s1"}) is None


def test_parse_slide_frames():
    assert parse_slide_change(
        {
            "type": "slide_change",
            "meeting_id": "m1",
            "deck_id": "d1",
            "slide_index": 3,
            "slide_state_version": 9,
        }
    ) == {"meeting_id": "m1", "deck_id": "d1", "slide_index": 3, "slide_state_version": 9}
    # A frame missing the index or version is malformed.
    assert parse_slide_change({"type": "slide_change", "meeting_id": "m1"}) is None
    assert parse_slide_deck_changed(
        {
            "type": "slide_deck_changed",
            "meeting_id": "m1",
            "deck_id": "d2",
            "slide_state_version": 4,
            "current_slide_index": 0,
            "total_slides": 3,
        }
    ) == {"meeting_id": "m1", "deck_id": "d2", "slide_state_version": 4, "current_slide_index": 0}
    assert parse_presentation_mode_changed(
        {
            "type": "presentation_mode_changed",
            "presentation_mode": True,
            "version": 2,
            "meeting_id": "m1",
        }
    ) == {"meeting_id": "m1", "presentation_mode": True, "version": 2}
    assert parse_slide_notes_ready(
        {"type": "slide_notes_ready", "meeting_id": "m1", "deck_id": "d2"}
    ) == {"meeting_id": "m1", "deck_id": "d2"}


# --- identity + version gating -----------------------------------------------


async def test_meeting_meta_adopts_all_fields():
    sidecar = _sidecar()
    sidecar._server_control = _FakeControl(
        {"meeting_id": "m1", "deck_id": "d1", "notes": ["a", "b", "c", "d"]}
    )
    sidecar._apply_meeting_meta(
        _meta(
            current_slide_index=2,
            slide_state_version=5,
            presentation_mode=True,
            presentation_version=3,
        )
    )
    assert sidecar._meeting_id == "m1"
    assert sidecar._deck_id == "d1"
    assert sidecar._current_slide == 2
    assert sidecar._slide_state_version == 5
    assert sidecar._presentation_on is True
    assert sidecar._presentation_version == 3
    assert sidecar.queue.qsize() >= 1  # a re-render was enqueued
    await _drain_control_tasks(sidecar)
    assert sidecar._notes_cache == ["a", "b", "c", "d"]
    assert sidecar._current_note == "c"  # note at the current slide index 2


async def test_foreign_meeting_events_ignored():
    sidecar = _sidecar()
    sidecar._server_control = _FakeControl(None)  # notes fetch returns nothing
    sidecar._apply_meeting_meta(_meta(current_slide_index=0, slide_state_version=1))
    await _drain_control_tasks(sidecar)

    sidecar._apply_slide_change(
        {"meeting_id": "other", "deck_id": "d1", "slide_index": 3, "slide_state_version": 9}
    )
    assert sidecar._current_slide == 0  # foreign slide ignored
    sidecar._apply_slide_deck_changed(
        {"meeting_id": "other", "deck_id": "d2", "slide_state_version": 9, "current_slide_index": 0}
    )
    assert sidecar._deck_id == "d1"  # foreign deck ignored
    sidecar._apply_presentation_mode(
        {"meeting_id": "other", "presentation_mode": True, "version": 9}
    )
    assert sidecar._presentation_on is False  # foreign presentation ignored


async def test_non_increasing_slide_version_ignored():
    sidecar = _sidecar()
    sidecar._server_control = _FakeControl(None)
    sidecar._apply_meeting_meta(_meta(current_slide_index=4, slide_state_version=5))
    await _drain_control_tasks(sidecar)

    sidecar._apply_slide_change(
        {"meeting_id": "m1", "deck_id": "d1", "slide_index": 9, "slide_state_version": 5}
    )  # equal version
    assert sidecar._current_slide == 4
    sidecar._apply_slide_change(
        {"meeting_id": "m1", "deck_id": "d1", "slide_index": 9, "slide_state_version": 4}
    )  # lower version
    assert sidecar._current_slide == 4
    sidecar._apply_slide_change(
        {"meeting_id": "m1", "deck_id": "d1", "slide_index": 7, "slide_state_version": 6}
    )  # higher version adopts
    assert sidecar._current_slide == 7
    assert sidecar._slide_state_version == 6


async def test_slide_deck_changed_adopts_atomically_and_invalidates_cache():
    sidecar = _sidecar()
    sidecar._server_control = _FakeControl(
        responses=[
            {"meeting_id": "m1", "deck_id": "d1", "notes": ["n0", "n1"]},
            {"meeting_id": "m1", "deck_id": "d2", "notes": ["x0", "x1", "x2"]},
        ]
    )
    sidecar._apply_meeting_meta(_meta(current_slide_index=1, slide_state_version=2))
    await _drain_control_tasks(sidecar)
    assert sidecar._notes_cache == ["n0", "n1"]
    assert sidecar._current_note == "n1"

    sidecar._apply_slide_deck_changed(
        {"meeting_id": "m1", "deck_id": "d2", "slide_state_version": 3, "current_slide_index": 0}
    )
    # Deck, reset cursor, and version adopt together; the cache is invalidated NOW.
    assert sidecar._deck_id == "d2"
    assert sidecar._current_slide == 0
    assert sidecar._slide_state_version == 3
    assert sidecar._notes_cache is None
    await _drain_control_tasks(sidecar)
    assert sidecar._notes_cache == ["x0", "x1", "x2"]
    assert sidecar._current_note == "x0"


async def test_notes_response_racing_a_deck_switch_is_dropped():
    sidecar = _sidecar()
    sidecar._meeting_id = "m1"
    sidecar._deck_id = "d2"  # already switched to the new deck
    sidecar._current_slide = 0
    sidecar._notes_generation = 5
    sidecar._server_control = _FakeControl(
        {"meeting_id": "m1", "deck_id": "d1", "notes": ["stale"]}
    )

    # A fetch captured at an OLDER generation returns: dropped (superseded).
    await sidecar._fetch_notes("m1", "d1", 4)
    assert sidecar._notes_cache is None
    # Current generation, but the response is for the OLD deck d1, not the held
    # d2: dropped (raced a deck switch).
    await sidecar._fetch_notes("m1", "d1", 5)
    assert sidecar._notes_cache is None


async def test_meeting_end_clears_slide_state():
    sidecar = _sidecar()
    sidecar._server_control = _FakeControl({"meeting_id": "m1", "deck_id": "d1", "notes": ["n0"]})
    sidecar._apply_meeting_meta(_meta())
    await _drain_control_tasks(sidecar)
    assert sidecar._meeting_id == "m1"

    sidecar._apply_meeting_end()
    assert sidecar._meeting_id is None
    assert sidecar._deck_id is None
    assert sidecar._notes_cache is None
    assert sidecar._current_note is None
    assert sidecar._current_slide is None


async def test_meeting_started_mid_connection_enables_presentation():
    """A long-lived sidecar connected before any meeting adopts the active id from
    meeting_started (via on_meta), so a meeting that STARTS mid-connection is no
    longer gated out of every slide/presentation event."""
    sidecar = _sidecar()
    sidecar._server_control = _FakeControl(None)  # notes fetch returns nothing
    assert sidecar._meeting_id is None  # the connect snapshot had no live meeting

    # meeting_started carries the id but no presentation_version: on_meta adopts it.
    sidecar._adopt_active_meeting(LensMeetingMeta(meeting_id="M"))
    assert sidecar._meeting_id == "M"
    assert sidecar._deck_id is None
    assert sidecar._slide_state_version == 0  # reset so version-1 events are accepted

    # A deck + slide for "M" are now ACCEPTED (previously ignored, id was None).
    sidecar._apply_slide_deck_changed(
        {"meeting_id": "M", "deck_id": "dM", "slide_state_version": 1, "current_slide_index": 0}
    )
    assert sidecar._deck_id == "dM"
    assert sidecar._slide_state_version == 1
    sidecar._apply_slide_change(
        {"meeting_id": "M", "deck_id": "dM", "slide_index": 2, "slide_state_version": 2}
    )
    assert sidecar._current_slide == 2

    # A FOREIGN meeting's event is still ignored.
    sidecar._apply_slide_change(
        {"meeting_id": "OTHER", "deck_id": "dX", "slide_index": 9, "slide_state_version": 99}
    )
    assert sidecar._current_slide == 2
    await _drain_control_tasks(sidecar)


async def test_new_meeting_resets_slide_state_but_keeps_global_presentation():
    """A meeting_started for a NEW meeting resets the per-meeting slide state (stale
    deck/notes/cursor/version dropped) while the GLOBAL presentation mode + version
    carry over (they are a server-wide settings counter, not per-meeting)."""
    sidecar = _sidecar()
    sidecar._server_control = _FakeControl(None)

    # Meeting A: a deck, notes, cursor, and presentation ON at global version 4.
    sidecar._adopt_active_meeting(LensMeetingMeta(meeting_id="A"))
    sidecar._apply_slide_deck_changed(
        {"meeting_id": "A", "deck_id": "dA", "slide_state_version": 1, "current_slide_index": 0}
    )
    sidecar._notes_cache = ["a-note"]
    sidecar._current_note = "a-note"
    sidecar._presentation_on = True
    sidecar._presentation_version = 4

    # Meeting B starts (meeting_started, no version).
    sidecar._adopt_active_meeting(LensMeetingMeta(meeting_id="B"))
    assert sidecar._meeting_id == "B"
    assert sidecar._deck_id is None  # stale deck dropped
    assert sidecar._current_slide == 0
    assert sidecar._notes_cache is None  # stale notes dropped
    assert sidecar._current_note is None
    assert sidecar._slide_state_version == 0  # so B's version-1 events are accepted
    assert sidecar._presentation_on is True  # global, carried over
    assert sidecar._presentation_version == 4  # global, carried over
    await _drain_control_tasks(sidecar)


# --- render path -------------------------------------------------------------


async def test_first_presentation_intent_enters_before_first_block():
    writer = FakeTranslateWriter()
    sidecar = _sidecar(writer)
    sidecar._presentation_on = True
    sidecar._current_note = "note-0"

    applied = await sidecar._render_item(_RERENDER, False, buttons=False)

    assert applied is True
    assert writer.presentation_enters == 1
    # The note renders before any transcript line: empty bottom slot.
    assert writer.presentation_blocks == [("note-0", "")]


async def test_presentation_stays_entered_across_items_and_exits_on_flip():
    writer = FakeTranslateWriter()
    sidecar = _sidecar(writer)
    sidecar._presentation_on = True
    sidecar._current_note = "n"

    applied = await sidecar._render_item(_RERENDER, False, buttons=False)
    applied = await sidecar._render_item(_RERENDER, applied, buttons=False)
    # Entered once (the flag flipped only after the first transition), two blocks.
    assert writer.presentation_enters == 1
    assert len(writer.presentation_blocks) == 2
    assert applied is True

    # Turning presentation off drives exactly one exit and no further block.
    sidecar._presentation_on = False
    applied = await sidecar._render_item(_RERENDER, applied, buttons=False)
    assert applied is False
    assert writer.presentation_exits == 1
    assert len(writer.presentation_blocks) == 2  # off + sentinel = no block


async def test_presentation_bottom_tracks_last_line_and_mode():
    writer = FakeTranslateWriter()
    sidecar = _sidecar(writer)
    sidecar._apply_pair(("en", "ja"))
    sidecar._emit_line(_line(original="hello", translation="こんにちは"))
    sidecar.queue.get_nowait()  # drop the emit enqueue
    sidecar.queue.task_done()
    sidecar._presentation_on = True
    sidecar._current_note = "note"

    # both: the bottom shows the translation column.
    await sidecar._render_item(_RERENDER, False, buttons=False)
    assert writer.presentation_blocks[-1] == ("note", "こんにちは")

    # en (pair[0]): the bottom shows the English (original) text.
    sidecar._display_mode = "en"
    await sidecar._render_item(_RERENDER, True, buttons=False)
    assert writer.presentation_blocks[-1] == ("note", "hello")


async def test_presentation_renders_note_once_it_arrives():
    writer = FakeTranslateWriter()
    sidecar = _sidecar(writer)
    sidecar._meeting_id = "m1"
    sidecar._deck_id = "d1"
    sidecar._current_slide = 0
    sidecar._server_control = _FakeControl(
        {"meeting_id": "m1", "deck_id": "d1", "notes": ["first"]}
    )

    # Presentation turns on before notes exist: the first block shows an empty note.
    sidecar._apply_presentation_mode({"meeting_id": "m1", "presentation_mode": True, "version": 2})
    assert sidecar._current_note is None
    applied = await sidecar._render_item(_RERENDER, False, buttons=False)
    assert writer.presentation_blocks[-1] == ("", "")

    # Notes finish extracting; the fetch populates the current note; re-render shows it.
    sidecar._apply_slide_notes_ready({"meeting_id": "m1", "deck_id": "d1"})
    await _drain_control_tasks(sidecar)
    assert sidecar._current_note == "first"
    await sidecar._render_item(_RERENDER, applied, buttons=False)
    assert writer.presentation_blocks[-1] == ("first", "")


async def test_sentinel_before_translation_does_not_overwrite_it():
    """Presentation OFF: a bare re-render intent queued before a newer translation
    is a no-op and never displaces the real line at drain time."""
    writer = FakeTranslateWriter()
    sidecar = _sidecar(writer)
    sidecar._enqueue(_RERENDER)
    sidecar._enqueue(_line("s2", original="hello", translation="やあ"))

    task = asyncio.create_task(sidecar._write_loop())
    try:
        await _wait_until(lambda: writer.sent)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    assert [line.original for line in writer.sent] == ["hello"]
    assert writer.presentation_blocks == []  # never entered presentation


async def test_write_loop_enters_presentation_and_holds_the_note():
    """End-to-end through the real write loop: a presentation-on state + a queued
    re-render intent drives one enter and one held block from current state."""
    writer = FakeTranslateWriter()
    sidecar = _sidecar(writer)
    sidecar._presentation_on = True
    sidecar._current_note = "agenda"
    sidecar._enqueue(_RERENDER)

    task = asyncio.create_task(sidecar._write_loop())
    try:
        await _wait_until(lambda: writer.presentation_blocks)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    assert writer.presentation_enters == 1
    assert writer.presentation_blocks[0] == ("agenda", "")


# --- ViewClient names the control frames (never filtered transcript) ---------


async def test_view_client_routes_slide_and_presentation_frames():
    seen: dict[str, list] = {"slide": [], "deck": [], "pres": [], "notes": [], "meta": []}
    vc = ViewClient(
        emit=lambda _line: None,
        catchup_idle_s=0.05,
        on_slide=seen["slide"].append,
        on_slide_deck=seen["deck"].append,
        on_presentation=seen["pres"].append,
        on_notes_ready=seen["notes"].append,
        on_meeting_meta=seen["meta"].append,
    )
    items = [
        0.1,  # go straight to live
        json.dumps(
            {
                "type": "meeting_meta",
                "meeting_id": "m1",
                "deck_id": "d1",
                "current_slide_index": 0,
                "slide_state_version": 2,
                "presentation_mode": True,
                "presentation_version": 4,
                "lens_display_mode": "both",
            }
        ),
        json.dumps(
            {
                "type": "slide_change",
                "meeting_id": "m1",
                "deck_id": "d1",
                "slide_index": 1,
                "slide_state_version": 3,
            }
        ),
        json.dumps(
            {
                "type": "slide_deck_changed",
                "meeting_id": "m1",
                "deck_id": "d2",
                "slide_state_version": 4,
                "current_slide_index": 0,
                "total_slides": 3,
            }
        ),
        json.dumps(
            {
                "type": "presentation_mode_changed",
                "meeting_id": "m1",
                "presentation_mode": False,
                "version": 5,
            }
        ),
        json.dumps({"type": "slide_notes_ready", "meeting_id": "m1", "deck_id": "d2"}),
    ]
    await vc.consume(_source(items))

    assert len(seen["meta"]) == 1 and seen["meta"][0]["presentation_version"] == 4
    assert seen["slide"][0]["slide_index"] == 1
    assert seen["deck"][0]["deck_id"] == "d2"
    assert seen["pres"][0]["version"] == 5
    assert seen["notes"][0]["deck_id"] == "d2"
    # Control frames are NAMED + consumed, never a transcript event.
    assert vc.filtered_out == 0
    assert vc.emitted == 0


# --- capture: OCR mismatch suppressed while a presentation block is held ------


async def _run_process_once(coord: LensCaptureCoordinator) -> None:
    task = asyncio.create_task(coord.process_loop())
    await asyncio.sleep(0.05)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def test_ocr_mismatch_suppressed_while_presentation_active(tmp_path):
    writer = FakeTranslateWriter(capture_image=_PNG)
    await writer.enter_presentation()  # a block is held on the lens
    assert writer.presentation_active is True
    coord = LensCaptureCoordinator(
        writer,
        runtime_root=str(tmp_path),
        enabled=True,
        interval_s=0.0,
        # A read that shares nothing with the delivered pair would score `mismatch`
        # if the frame were compared to it.
        extractor=lambda _b: "totally unrelated text",
    )
    coord.set_meeting(LensMeetingMeta(meeting_id="m1"))
    delivered = DisplayLine(
        segment_id="s",
        revision=0,
        original="good morning",
        translation="おはよう",
        target_language="ja",
        source_language="en",
        seq=5,
    )
    coord.record_delivery(SendOutcome(line=delivered, delivered=True, ts=time.time(), seq=5))

    await coord.grab_frame()
    await _run_process_once(coord)

    manifest = lens_store.read_manifest(lens_store.lens_dir(str(tmp_path), "m1"))
    assert manifest is not None
    # Suppressed to `unavailable` (ambiguous), never a false `mismatch`.
    assert manifest["verdict"]["verdict"] == "unavailable"
