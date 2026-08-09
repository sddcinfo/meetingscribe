"""Lens display mode (both / en / ja): the display-only single-column filter.

Covers the sidecar half:

* the caption payload byte-parity (ALL_DISPLAY == driver default, ONLY_TRANSLATION
  differs by exactly the captions field);
* the writer's send-time single-column derivation, including a mode flip that
  lands MID-SEND (the content column and caption mode must come from one snapshot
  and never mismatch);
* the writer ``set_display_mode`` dirty-flag reissue;
* the sidecar re-rendering the last shown line on a mode change;
* ``parse_lens_display_mode`` and the ViewClient ``on_display_mode`` wiring.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import AsyncIterator

import pytest

pytest.importorskip("inmo_go3")

import inmo_go3.core.messages as messages
import sovereignsight_hub.messages_ext as messages_ext
from inmo_go3.core import enums as E
from sovereignsight_hub.config import DisplaySidecarConfig
from sovereignsight_hub.display_sidecar import DisplaySidecar
from sovereignsight_hub.messages_ext import translation_setting_with_pickup
from sovereignsight_hub.models import DisplayLine, parse_lens_display_mode
from sovereignsight_hub.translate_writer import FakeTranslateWriter, InmoTranslateWriter
from sovereignsight_hub.view_client import ViewClient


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
    )


# ── caption payload byte-parity ─────────────────────────────────────────────


def test_all_display_caption_is_byte_identical_to_driver_default():
    both = translation_setting_with_pickup("en", "ja", captions=E.GlassesCaptions.ALL_DISPLAY)
    default = translation_setting_with_pickup("en", "ja")
    driver = messages.translation_setting("en", "ja")
    # ALL_DISPLAY is the proto3 default (0), so it is omitted on the wire and the
    # bytes match both this module's default and the driver's own builder.
    assert both == default == driver


def test_only_translation_caption_adds_exactly_the_captions_field():
    both = translation_setting_with_pickup("en", "ja", captions=E.GlassesCaptions.ALL_DISPLAY)
    only = translation_setting_with_pickup("en", "ja", captions=E.GlassesCaptions.ONLY_TRANSLATION)
    assert only != both
    # GLASSES_CAPTIONS is field 4 (varint): tag byte (4<<3)|0 = 0x20, value 1.
    # It is the only difference, so the single-column payload is exactly 2 bytes
    # longer and carries that tag/value pair the both-columns payload omits.
    assert len(only) == len(both) + 2
    assert bytes([0x20, 0x01]) in only
    assert bytes([0x20, 0x01]) not in both


# ── writer: send-time single-column derivation ──────────────────────────────


class _RecordSession:
    """A ch5 session that records every payload written (no Bluetooth)."""

    def __init__(self) -> None:
        self.payloads: list[bytes] = []
        self.aborted = False

    def send_payload(self, payload: bytes) -> None:
        self.payloads.append(payload)

    def abort(self) -> None:
        self.aborted = True

    def close(self) -> None:
        pass


def _install_recorder(monkeypatch) -> None:
    """Patch the text + setting builders to return TAGGED bytes.

    The tag encodes the content columns / caption mode into the payload, so a
    test reads the true WIRE order off the session (not the build order, which
    differs: the text payload is built before the setting is reissued).
    """

    def fake_text(original, translation, **_kw):
        return b"TEXT|" + json.dumps([original, translation]).encode()

    def fake_setting(_src, _tgt, **kw):
        return b"SETTING|" + str(int(kw["captions"])).encode()

    monkeypatch.setattr(messages, "translation_text", fake_text)
    monkeypatch.setattr(messages_ext, "translation_setting_with_pickup", fake_setting)


def _decode(payloads: list[bytes]) -> list:
    """Turn the tagged wire payloads back into ("text"|"setting", ...) tuples."""
    out: list = []
    for payload in payloads:
        tag, _, rest = payload.partition(b"|")
        if tag == b"TEXT":
            original, translation = json.loads(rest)
            out.append(("text", original, translation))
        else:
            out.append(("setting", int(rest)))
    return out


async def test_send_derives_single_column_and_caption_from_mode(monkeypatch):
    _install_recorder(monkeypatch)
    w = InmoTranslateWriter(
        mac="AA", source_language="en", target_language="ja", configure_display=True
    )
    session = _RecordSession()
    w._session = session
    line = _line(original="hello", translation="こんにちは")

    # both (default): both columns, no reissue (dirty starts clear).
    await w.send(line)
    assert _decode(session.payloads) == [("text", "hello", "こんにちは")]

    # en: the English text moves into the translation column, original blanked,
    # and the reissue (which precedes the text on the wire) carries
    # ONLY_TRANSLATION (1).
    w.set_display_mode("en")
    await w.send(line)
    assert _decode(session.payloads)[-2:] == [("setting", 1), ("text", "", "hello")]

    # ja: the Japanese text this time, still single-column.
    w.set_display_mode("ja")
    await w.send(line)
    assert _decode(session.payloads)[-2:] == [("setting", 1), ("text", "", "こんにちは")]

    # back to both: reissue ALL_DISPLAY (0), both columns again.
    w.set_display_mode("both")
    await w.send(line)
    assert _decode(session.payloads)[-2:] == [("setting", 0), ("text", "hello", "こんにちは")]


async def test_set_display_mode_same_value_is_noop(monkeypatch):
    _install_recorder(monkeypatch)
    w = InmoTranslateWriter(
        mac="AA", source_language="en", target_language="ja", configure_display=True
    )
    session = _RecordSession()
    w._session = session
    w.set_display_mode("both")  # already "both": no dirty, no reissue on next send
    await w.send(_line())
    assert _decode(session.payloads) == [("text", "hello", "こんにちは")]
    assert w._setting_dirty is False


class _GatedSession:
    """A session whose SETTING write blocks until a test releases the gate."""

    def __init__(self, gate: threading.Event) -> None:
        self.payloads: list[bytes] = []
        self.aborted = False
        self._gate = gate

    def send_payload(self, payload: bytes) -> None:
        if payload.startswith(b"SETTING"):
            self._gate.wait()
        self.payloads.append(payload)

    def abort(self) -> None:
        self.aborted = True

    def close(self) -> None:
        pass


async def test_mode_flip_mid_send_uses_the_pre_flip_snapshot(monkeypatch):
    """A flip that lands DURING an in-flight send never mismatches content and
    caption: the in-flight send used one snapshot ("en"), the flip only arms the
    NEXT send."""
    _install_recorder(monkeypatch)
    gate = threading.Event()  # unset: the SETTING write blocks until released
    w = InmoTranslateWriter(
        mac="AA",
        source_language="en",
        target_language="ja",
        configure_display=True,
        write_timeout_s=5.0,
    )
    session = _GatedSession(gate)
    w._session = session
    w._executor = InmoTranslateWriter._new_executor()

    w.set_display_mode("en")  # dirty; the send below snapshots "en"
    task = asyncio.create_task(w.send(_line(original="hello", translation="こんにちは")))
    await asyncio.sleep(0.1)  # let the writer thread block on the gated SETTING write
    w.set_display_mode("both")  # flip mid-send
    gate.set()  # release the setting write; the text write follows
    await task

    # Both the reissued caption (ONLY_TRANSLATION=1) and the content (en-only)
    # come from the "en" snapshot, despite the concurrent flip to "both".
    assert _decode(session.payloads) == [("setting", 1), ("text", "", "hello")]
    # The flip re-armed the reissue for the next send (dirty cleared before the
    # await, then re-set by the flip).
    assert w._setting_dirty is True

    w._executor.shutdown(wait=False)


# ── writer: dirty-flag reissue rides the serialized send ─────────────────────


async def test_set_display_mode_marks_setting_dirty(monkeypatch):
    _install_recorder(monkeypatch)
    w = InmoTranslateWriter(
        mac="AA", source_language="en", target_language="ja", configure_display=True
    )
    w._session = _RecordSession()
    assert w._setting_dirty is False
    w.set_display_mode("en")
    assert w._setting_dirty is True
    await w.send(_line())
    # The reissue landed on the serialized send path and cleared the flag.
    assert w._setting_dirty is False


# ── sidecar: re-render the last shown line on a mode change ──────────────────


async def test_apply_display_mode_forwards_to_writer_and_re_enqueues_last_line():
    cfg = DisplaySidecarConfig(queue_maxsize=32, catchup_idle_s=0.05)
    writer = FakeTranslateWriter()
    sidecar = DisplaySidecar(cfg, writer)
    sidecar._apply_pair(("en", "ja"))

    line = _line(original="hello", translation="こんにちは")
    sidecar._emit_line(line)  # places + enqueues + records as the last shown line
    # Drain the enqueue so we can see ONLY the re-render below.
    sidecar.queue.get_nowait()
    sidecar.queue.task_done()

    sidecar._apply_display_mode("en")

    assert writer.display_modes == ["en"]
    # The last shown line was re-enqueued so the reissue + re-render reach the
    # lens even with no new speech.
    assert sidecar.queue.qsize() == 1
    re_rendered = sidecar.queue.get_nowait()
    assert (re_rendered.original, re_rendered.translation) == ("hello", "こんにちは")


async def test_apply_display_mode_same_value_is_noop():
    cfg = DisplaySidecarConfig(queue_maxsize=32, catchup_idle_s=0.05)
    writer = FakeTranslateWriter()
    sidecar = DisplaySidecar(cfg, writer)
    sidecar._apply_pair(("en", "ja"))
    sidecar._emit_line(_line())
    sidecar.queue.get_nowait()
    sidecar.queue.task_done()

    sidecar._apply_display_mode("both")  # already "both"

    assert writer.display_modes == []
    assert sidecar.queue.qsize() == 0


async def test_apply_display_mode_without_last_line_still_sets_writer():
    cfg = DisplaySidecarConfig(queue_maxsize=32, catchup_idle_s=0.05)
    writer = FakeTranslateWriter()
    sidecar = DisplaySidecar(cfg, writer)

    sidecar._apply_display_mode("ja")  # nothing shown yet

    assert writer.display_modes == ["ja"]
    assert sidecar.queue.qsize() == 0  # nothing to re-render


# ── parse + ViewClient wiring ───────────────────────────────────────────────


def test_parse_lens_display_mode_from_control_frame():
    frame = {"type": "lens_display_mode_changed", "mode": "ja"}
    assert parse_lens_display_mode(frame) == "ja"


def test_parse_lens_display_mode_from_meta_snapshot():
    snapshot = {"type": "meeting_meta", "meeting_id": "m1", "lens_display_mode": "en"}
    started = {"type": "meeting_started", "meeting_id": "m1", "lens_display_mode": "both"}
    assert parse_lens_display_mode(snapshot) == "en"
    assert parse_lens_display_mode(started) == "both"


def test_parse_lens_display_mode_ignores_absent_or_invalid():
    # A meta frame without the field, an unknown mode, a transcript event, a
    # non-dict: all leave the mode untouched.
    assert parse_lens_display_mode({"type": "meeting_meta", "meeting_id": "m1"}) is None
    assert parse_lens_display_mode({"type": "lens_display_mode_changed", "mode": "fr"}) is None
    assert parse_lens_display_mode({"segment_id": "s1", "text": "hi"}) is None
    assert parse_lens_display_mode("not a dict") is None


async def _source(items: list) -> AsyncIterator[str]:
    for it in items:
        if isinstance(it, (int, float)):
            await asyncio.sleep(it)
            continue
        yield it


async def test_view_client_calls_on_display_mode_and_does_not_count_it_filtered():
    modes: list[str] = []
    vc = ViewClient(emit=lambda _line: None, catchup_idle_s=0.05, on_display_mode=modes.append)
    items = [
        0.1,  # idle first: go straight to live
        json.dumps({"type": "lens_display_mode_changed", "mode": "en"}),
        json.dumps({"type": "lens_display_mode_changed", "mode": "both"}),
    ]
    await vc.consume(_source(items))
    assert modes == ["en", "both"]
    # A control frame is not a transcript event: it must not inflate filtered_out.
    assert vc.filtered_out == 0
    assert vc.emitted == 0
