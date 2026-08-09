"""Presentation-mode state machine on the GO3 lens writer.

Presentation mode holds ONE in-progress translation_text block in the both-mode
(ALL_DISPLAY) 2+2 layout and revises it in place (is_finished=False), finalizing
only on exit. These tests prove enter/send/exit drive the same serialized lock,
reconnect/poison path, and health counters as ``send`` while keeping the lens in
the presentation layout across a mid-presentation reconnect.
"""

from __future__ import annotations

import contextlib
import json
import threading

import inmo_go3.core.messages as messages
import inmo_go3.core.transport as transport
import sovereignsight_hub.messages_ext as messages_ext
from sovereignsight_hub.lens_text import LENS_LINE_CHARS, LENS_MAX_LINES
from sovereignsight_hub.translate_writer import FakeTranslateWriter, InmoTranslateWriter

# ALL_DISPLAY is the both-mode caption (proto3 default 0); the recorder encodes
# the caption int so a test can assert the presentation layout was reissued.
_ALL_DISPLAY = 0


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


class _BlockingSession:
    """A session whose send_payload wedges forever (a stuck BT write)."""

    def __init__(self) -> None:
        self.aborted = False
        self.send_calls = 0
        self._gate = threading.Event()

    def send_payload(self, payload, **_kw):
        self.send_calls += 1
        self._gate.wait()
        return b""

    def abort(self) -> None:
        self.aborted = True
        self._gate.set()

    def close(self) -> None:
        pass


class _WorkingSession:
    """A session that accepts writes normally (payloads are the patched bytes)."""

    def __init__(self) -> None:
        self.sent: list[bytes] = []
        self.aborted = False

    def send_payload(self, payload, **_kw):
        self.sent.append(payload)
        return b""

    def abort(self) -> None:
        self.aborted = True

    def close(self) -> None:
        pass


def _install_recorder(monkeypatch) -> None:
    """Patch the text + setting builders to TAGGED bytes so a test reads wire order.

    The text tag carries the two columns and the is_finished flag; the setting tag
    carries the caption int. Both are the actual arguments the writer passed.
    """

    def fake_text(original, translation, **kw):
        finished = bool(kw.get("is_finished", True))
        return b"TEXT|" + json.dumps([original, translation, finished]).encode()

    def fake_setting(_src, _tgt, **kw):
        return b"SETTING|" + str(int(kw["captions"])).encode()

    monkeypatch.setattr(messages, "translation_text", fake_text)
    monkeypatch.setattr(messages_ext, "translation_setting_with_pickup", fake_setting)


def _install_transport(monkeypatch, sessions: list) -> list[str]:
    """Hand out ``sessions`` in order from transport.establish; record the calls."""
    it = iter(sessions)
    calls: list[str] = []

    def _establish(mac, account, **_kw):
        calls.append(mac)
        return next(it)

    monkeypatch.setattr(transport, "establish", _establish)
    return calls


def _decode(payloads: list[bytes]) -> list:
    """Turn tagged payloads into ("text"/"setting", ...) tuples; skip untagged.

    An untagged payload is the real switch_translation_open the bring-up emits; it
    carries no presentation meaning here, so it is dropped from the decoded view.
    """
    out: list = []
    for payload in payloads:
        if payload.startswith(b"TEXT|"):
            original, translation, finished = json.loads(payload[len(b"TEXT|") :])
            out.append(("text", original, translation, finished))
        elif payload.startswith(b"SETTING|"):
            out.append(("setting", int(payload[len(b"SETTING|") :])))
    return out


async def _cleanup(w: InmoTranslateWriter) -> None:
    with contextlib.suppress(Exception):
        await w.close()


# ── enter: reissue ALL_DISPLAY, reset dedupe, set the flag, idempotent ────────


async def test_enter_reissues_all_display_resets_dedupe_and_sets_flag(monkeypatch):
    _install_recorder(monkeypatch)
    w = InmoTranslateWriter(
        mac="AA", source_language="en", target_language="ja", configure_display=True
    )
    session = _RecordSession()
    w._session = session
    w.set_display_mode("en")  # enter must NOT disturb the live caption filter
    w._last_sent_columns = ("stale", "state")
    w._lens_has_line = True

    await w.enter_presentation()

    assert w.presentation_active is True
    assert w._display_mode == "en"  # untouched by enter
    assert w._last_sent_columns is None
    assert w._lens_has_line is False
    decoded = _decode(session.payloads)
    assert decoded[-1] == ("setting", _ALL_DISPLAY)

    # Idempotent: a second enter re-asserts the setting.
    session.payloads.clear()
    await w.enter_presentation()
    assert w.presentation_active is True
    assert _decode(session.payloads) == [("setting", _ALL_DISPLAY)]

    await _cleanup(w)


# ── send_presentation_block: unfinished both-mode block, stable seq, no dedupe ─


async def test_send_block_writes_unfinished_both_mode_with_stable_seq(monkeypatch):
    _install_recorder(monkeypatch)
    w = InmoTranslateWriter(
        mac="AA", role="phone", source_language="en", target_language="ja", configure_display=True
    )
    session = _RecordSession()
    w._session = session

    out = await w.send_presentation_block("Slide note", "スライド訳")

    assert _decode(session.payloads) == [("text", "Slide note", "スライド訳", False)]
    assert out.delivered is True
    assert out.line.original == "Slide note"
    assert out.line.translation == "スライド訳"
    assert out.seq == 1
    assert w.sends_ok == 1

    # An identical block after a slide re-render must still re-assert (no dedupe),
    # and each block carries a fresh monotonic seq.
    out2 = await w.send_presentation_block("Slide note", "スライド訳")
    assert _decode(session.payloads)[-1] == ("text", "Slide note", "スライド訳", False)
    assert out2.seq == 2
    assert w.sends_ok == 2

    await _cleanup(w)


async def test_send_block_wedge_reconnects_once_then_delivers(monkeypatch):
    stuck = _BlockingSession()
    fresh = _WorkingSession()
    monkeypatch.setattr(messages, "translation_text", lambda *a, **k: b"payload")
    calls = _install_transport(monkeypatch, [stuck, fresh])
    w = InmoTranslateWriter(
        mac="AA", configure_display=False, write_timeout_s=0.05, connect_timeout_s=1.0
    )
    await w.open()

    out = await w.send_presentation_block("note", "訳")

    assert out.delivered is True
    assert stuck.aborted is True and stuck.send_calls == 1
    assert fresh.sent == [b"payload"]
    assert w.sends_ok == 1
    assert w.reconnects == 1
    assert w.sends_dropped == 0
    assert w.sends_timed_out == 1
    assert len(calls) == 2  # open + exactly one reconnect


async def test_send_block_two_persistent_wedges_drop_after_one_retry(monkeypatch):
    first = _BlockingSession()
    second = _BlockingSession()
    monkeypatch.setattr(messages, "translation_text", lambda *a, **k: b"payload")
    calls = _install_transport(monkeypatch, [first, second])
    w = InmoTranslateWriter(
        mac="AA", configure_display=False, write_timeout_s=0.05, connect_timeout_s=1.0
    )
    await w.open()

    out = await w.send_presentation_block("note", "訳")

    assert out.delivered is False
    assert first.aborted is True and second.aborted is True
    assert first.send_calls == 1 and second.send_calls == 1
    assert w._session is None
    assert w.sends_ok == 0
    assert w.sends_dropped == 1
    assert w.sends_timed_out == 2
    assert len(calls) == 2


async def test_send_block_bounds_both_columns(monkeypatch):
    _install_recorder(monkeypatch)
    w = InmoTranslateWriter(mac="AA", target_language="ja", configure_display=True)
    session = _RecordSession()
    w._session = session

    out = await w.send_presentation_block("n" * (LENS_LINE_CHARS * 5), "あ" * (LENS_LINE_CHARS * 5))

    _tag, note_col, tr_col, finished = _decode(session.payloads)[0]
    assert finished is False
    for column in (note_col, tr_col):
        lines = column.split("\n")
        assert len(lines) <= LENS_MAX_LINES
        for line in lines:
            assert len(line) <= LENS_LINE_CHARS
    # The outcome reflects the ACTUAL bounded text shown, not the raw input.
    assert out.line.original == note_col
    assert out.line.translation == tr_col

    await _cleanup(w)


# ── exit: finalize, restore mode, re-arm setting, clear flag, never raise ──────


async def test_exit_finalizes_keeps_live_mode_and_rearms_setting(monkeypatch):
    _install_recorder(monkeypatch)
    w = InmoTranslateWriter(
        mac="AA", source_language="en", target_language="ja", configure_display=True
    )
    session = _RecordSession()
    w._session = session
    w.set_display_mode("ja")
    await w.enter_presentation()
    # A mode flip that lands DURING the presentation is the operator's live
    # choice and must SURVIVE exit (re-armed setting reissues it), not revert.
    w.set_display_mode("en")
    session.payloads.clear()

    await w.exit_presentation()

    decoded = _decode(session.payloads)
    assert ("text", "", "", True) in decoded  # finalizing frame leaves the block
    assert w.presentation_active is False
    assert w._display_mode == "en"  # the live mid-presentation change is kept
    assert w._setting_dirty is True  # next normal send reissues the live setting
    assert w._last_sent_columns is None
    assert w._lens_has_line is False

    await _cleanup(w)


async def test_exit_when_inactive_is_a_noop(monkeypatch):
    _install_recorder(monkeypatch)
    w = InmoTranslateWriter(mac="AA", configure_display=True)
    session = _RecordSession()
    w._session = session

    await w.exit_presentation()

    assert w.presentation_active is False
    assert session.payloads == []  # nothing to finalize

    await _cleanup(w)


async def test_exit_never_raises_when_the_finalizing_send_fails(monkeypatch):
    _install_recorder(monkeypatch)

    class _Raiser:
        def __init__(self) -> None:
            self.aborted = False

        def send_payload(self, payload):
            raise RuntimeError("finalizing write blew up")

        def abort(self) -> None:
            self.aborted = True

        def close(self) -> None:
            pass

    w = InmoTranslateWriter(mac="AA", configure_display=True, write_timeout_s=0.5)
    w._session = _Raiser()
    w._presentation_active = True

    # Called on shutdown / meeting-stop: a write failure must not propagate.
    await w.exit_presentation()

    assert w.presentation_active is False
    assert w._setting_dirty is True
    if w._executor is not None:
        w._executor.shutdown(wait=False)


# ── reconnect keeps presentation config ───────────────────────────────────────


async def test_reconnect_during_presentation_reissues_all_display(monkeypatch):
    _install_recorder(monkeypatch)
    fresh = _RecordSession()
    _install_transport(monkeypatch, [fresh])
    w = InmoTranslateWriter(
        mac="AA",
        source_language="en",
        target_language="ja",
        configure_display=True,
        connect_timeout_s=1.0,
    )
    # Active but session-less: the block send must reconnect, and the fresh
    # session's bring-up must carry the ALL_DISPLAY presentation setting.
    w._presentation_active = True

    out = await w.send_presentation_block("note", "訳")

    assert out.delivered is True
    decoded = _decode(fresh.payloads)
    assert ("setting", _ALL_DISPLAY) in decoded  # bring-up reissued the layout
    assert decoded[-1] == ("text", "note", "訳", False)

    await _cleanup(w)


# ── fake writer mirrors the presentation surface ──────────────────────────────


async def test_fake_mirrors_presentation_methods():
    w = FakeTranslateWriter()
    assert w.presentation_active is False

    await w.enter_presentation()
    assert w.presentation_active is True
    assert w.presentation_enters == 1

    out = await w.send_presentation_block("note", "訳")
    assert out.delivered is True
    assert out.seq == 1
    assert w.presentation_blocks == [("note", "訳")]

    out2 = await w.send_presentation_block("x", "y")
    assert out2.seq == 2

    await w.exit_presentation()
    assert w.presentation_active is False
    assert w.presentation_exits == 1


async def test_fake_presentation_block_bounds_columns_like_the_real_writer():
    w = FakeTranslateWriter()

    await w.send_presentation_block("n" * (LENS_LINE_CHARS * 4), "あ" * (LENS_LINE_CHARS * 4))

    top, bottom = w.presentation_blocks[0]
    for column in (top, bottom):
        assert len(column.split("\n")) <= LENS_MAX_LINES
        for line in column.split("\n"):
            assert len(line) <= LENS_LINE_CHARS
