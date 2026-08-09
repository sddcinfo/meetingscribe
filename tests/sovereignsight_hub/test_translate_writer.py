"""InmoTranslateWriter: a wedged ch5 write poisons the connection and is retried
ONCE on a fresh session, never on the stuck one.

The wedge here is a REAL blocking call on a REAL single-thread executor (a
``threading.Event`` that never releases), not a cancellable async sleep: that is
the whole point, because ``asyncio.wait_for`` cancels the await but leaves the
executor thread blocked in the kernel send. So the test proves the stuck session
is abandoned (aborted, its thread never reused) and a fresh session carries the
retry.
"""

from __future__ import annotations

import threading

import pytest

import inmo_go3.core.messages as messages
import inmo_go3.core.transport as transport
from sovereignsight_hub.models import DisplayLine
from sovereignsight_hub.translate_writer import InmoTranslateWriter


class BlockingSession:
    """A ch5 session whose send_payload never returns (a wedged BT write)."""

    def __init__(self) -> None:
        self.aborted = False
        self.closed = False
        self.send_calls = 0
        self._gate = threading.Event()  # never set unless abort() releases it

    def send_payload(self, payload, **_kw):
        self.send_calls += 1
        self._gate.wait()  # permanent, non-cancellable block
        return b""

    def abort(self) -> None:
        self.aborted = True
        self._gate.set()  # let the abandoned writer thread unwind (test hygiene)

    def close(self) -> None:
        self.closed = True


class WorkingSession:
    """A ch5 session that accepts writes normally."""

    def __init__(self) -> None:
        self.sent: list[bytes] = []
        self.aborted = False
        self.closed = False

    def send_payload(self, payload, **_kw):
        self.sent.append(payload)
        return b""

    def abort(self) -> None:
        self.aborted = True

    def close(self) -> None:
        self.closed = True


def _install_transport(monkeypatch, sessions: list) -> list[str]:
    """Hand out ``sessions`` in order from transport.establish; record the calls.

    _bring_up_session calls transport.establish (bond + ch5 connect + the app
    level bind handshake), so the fakes here stand in for the returned bound
    session and establish is what's mocked. A short list is deliberate: a
    StopIteration on an extra establish would fail the test, proving the writer
    reconnects at most once per line.
    """
    it = iter(sessions)
    establish_calls: list[str] = []

    def _establish(mac, account, **_kw):
        establish_calls.append(mac)
        return next(it)

    monkeypatch.setattr(transport, "establish", _establish)
    monkeypatch.setattr(messages, "translation_text", lambda *a, **k: b"payload")
    return establish_calls


def _line() -> DisplayLine:
    return DisplayLine(
        segment_id="s1", revision=0, original="hi", translation="やあ", target_language="ja"
    )


async def test_healthy_write_delivers_without_reconnect(monkeypatch):
    s = WorkingSession()
    calls = _install_transport(monkeypatch, [s])
    w = InmoTranslateWriter(mac="AA", configure_display=False, write_timeout_s=1.0)
    await w.open()

    await w.send(_line())

    assert s.sent == [b"payload"]
    assert w.sends_ok == 1
    assert w.sends_timed_out == 0
    assert w.reconnects == 0
    assert len(calls) == 1  # open only, no reconnect
    await w.close()
    assert s.closed is True


async def test_wedged_write_poisons_and_retries_once_on_fresh_session(monkeypatch):
    stuck = BlockingSession()
    fresh = WorkingSession()
    calls = _install_transport(monkeypatch, [stuck, fresh])
    w = InmoTranslateWriter(
        mac="AA", configure_display=False, write_timeout_s=0.05, connect_timeout_s=1.0
    )
    await w.open()
    assert w._session is stuck

    await w.send(_line())

    # The stuck session was aborted (driver-level teardown) and NEVER written to
    # twice: no overlap with the retry.
    assert stuck.aborted is True
    assert stuck.send_calls == 1
    # The retry landed on a DISTINCT, freshly reconnected session.
    assert fresh.sent == [b"payload"]
    assert w._session is fresh
    assert w.sends_ok == 1
    assert w.sends_timed_out == 1
    assert w.reconnects == 1
    assert w.sends_dropped == 0
    assert len(calls) == 2  # open + exactly one reconnect


async def test_two_persistent_wedges_drop_after_exactly_one_retry(monkeypatch):
    first = BlockingSession()
    second = BlockingSession()
    calls = _install_transport(monkeypatch, [first, second])
    w = InmoTranslateWriter(
        mac="AA", configure_display=False, write_timeout_s=0.05, connect_timeout_s=1.0
    )
    await w.open()

    await w.send(_line())

    # Both sessions wedged: poison, reconnect once, retry wedged, DROP. Neither
    # session was ever written to more than once (no overlap, no requeue onto a
    # stuck connection), and no third connect was attempted.
    assert first.aborted is True and second.aborted is True
    assert first.send_calls == 1
    assert second.send_calls == 1
    assert first is not second
    assert w._session is None  # poisoned again, awaiting the next send's reconnect
    assert w.sends_ok == 0
    assert w.sends_timed_out == 2
    assert w.sends_dropped == 1
    assert len(calls) == 2  # open + one reconnect, no more


async def test_set_brightness_healthy_write_delivers_without_reconnect(monkeypatch):
    s = WorkingSession()
    calls = _install_transport(monkeypatch, [s])
    w = InmoTranslateWriter(mac="AA", configure_display=False, write_timeout_s=1.0)
    await w.open()

    ok = await w.set_brightness(75)

    assert ok is True
    assert s.sent == [messages.control_brightness(75)]
    assert len(calls) == 1  # open only, no reconnect
    await w.close()


async def test_set_volume_healthy_write_delivers_without_reconnect(monkeypatch):
    s = WorkingSession()
    calls = _install_transport(monkeypatch, [s])
    w = InmoTranslateWriter(mac="AA", configure_display=False, write_timeout_s=1.0)
    await w.open()

    ok = await w.set_volume(40)

    assert ok is True
    assert s.sent == [messages.control_volume(40)]
    assert len(calls) == 1
    await w.close()


async def test_set_brightness_and_volume_clamp_before_the_driver_builder(monkeypatch):
    """The driver's control_brightness/control_volume builders do not clamp;
    the writer's own _clamp is the safety net at the wire boundary."""
    s = WorkingSession()
    _install_transport(monkeypatch, [s])
    w = InmoTranslateWriter(mac="AA", configure_display=False, write_timeout_s=1.0)
    await w.open()

    await w.set_brightness(150)
    await w.set_volume(-10)

    assert s.sent == [messages.control_brightness(100), messages.control_volume(0)]


async def test_set_brightness_reconnects_when_no_session_yet(monkeypatch):
    """send_control_setting reconnects a session-less writer directly: unlike
    ``send`` it has no dirty-flag reissue to worry about."""
    s = WorkingSession()
    calls = _install_transport(monkeypatch, [s])
    w = InmoTranslateWriter(mac="AA", configure_display=False, write_timeout_s=1.0)
    assert w._session is None  # never opened

    ok = await w.set_brightness(20)

    assert ok is True
    assert s.sent == [messages.control_brightness(20)]
    assert len(calls) == 1


async def test_set_brightness_wedge_retries_once_on_fresh_session(monkeypatch):
    stuck = BlockingSession()
    fresh = WorkingSession()
    calls = _install_transport(monkeypatch, [stuck, fresh])
    w = InmoTranslateWriter(
        mac="AA", configure_display=False, write_timeout_s=0.05, connect_timeout_s=1.0
    )
    await w.open()

    ok = await w.set_brightness(60)

    assert ok is True
    assert stuck.aborted is True
    assert stuck.send_calls == 1
    assert fresh.sent == [messages.control_brightness(60)]
    assert len(calls) == 2  # open + exactly one reconnect


async def test_set_volume_two_persistent_wedges_gives_up_after_one_retry(monkeypatch):
    first = BlockingSession()
    second = BlockingSession()
    calls = _install_transport(monkeypatch, [first, second])
    w = InmoTranslateWriter(
        mac="AA", configure_display=False, write_timeout_s=0.05, connect_timeout_s=1.0
    )
    await w.open()

    ok = await w.set_volume(30)

    assert ok is False
    assert first.aborted is True and second.aborted is True
    assert first.send_calls == 1
    assert second.send_calls == 1
    assert w._session is None
    assert len(calls) == 2  # open + one reconnect, no more


async def test_poisoned_session_reconnects_on_the_next_send(monkeypatch):
    stuck = BlockingSession()
    later = WorkingSession()
    calls = _install_transport(monkeypatch, [stuck, later])
    w = InmoTranslateWriter(
        mac="AA", configure_display=False, write_timeout_s=0.05, connect_timeout_s=1.0
    )
    await w.open()

    # First send wedges on ``stuck``; reconnect to ``later`` is fine, retry lands.
    await w.send(_line())
    assert w._session is later
    # A second, DISTINCT send reuses the healthy reconnected session, no new
    # connect (a repeat of the same line would be deduped, so use a new line).
    other = DisplayLine(
        segment_id="s2", revision=0, original="bye", translation="またね", target_language="ja"
    )
    await w.send(other)

    assert later.sent == [b"payload", b"payload"]
    assert w.sends_ok == 2
    assert len(calls) == 2  # open + the single reconnect from the first send


async def test_open_retries_transient_bringup_then_succeeds(monkeypatch):
    s = WorkingSession()
    calls = {"n": 0}

    def _establish(mac, account, **_kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise transport.TransportError("transient bring-up blip")
        return s

    monkeypatch.setattr(transport, "establish", _establish)
    monkeypatch.setattr(messages, "translation_text", lambda *a, **k: b"payload")
    w = InmoTranslateWriter(
        mac="AA",
        configure_display=False,
        write_timeout_s=1.0,
        open_attempts=3,
        open_retry_delay_s=0.0,
    )

    await w.open()

    # A single transient bring-up failure is retried in-process, no sidecar crash.
    assert w._session is s
    assert calls["n"] == 2
    await w.close()


async def test_open_raises_after_exhausting_bringup_attempts(monkeypatch):
    def _establish(mac, account, **_kw):
        raise transport.TransportError("persistent bring-up failure")

    monkeypatch.setattr(transport, "establish", _establish)
    monkeypatch.setattr(messages, "translation_text", lambda *a, **k: b"payload")
    w = InmoTranslateWriter(
        mac="AA",
        configure_display=False,
        write_timeout_s=1.0,
        open_attempts=2,
        open_retry_delay_s=0.0,
    )

    # A persistent failure still surfaces so the unit restart + watchdog recover.
    with pytest.raises(transport.TransportError):
        await w.open()


async def test_identical_consecutive_lines_are_deduped(monkeypatch):
    """A segment revision that refines only the hidden column re-sends the same
    shown text. The writer suppresses the exact repeat so the lens does not
    restack the caption (the 'duplication on the glasses' report). A genuinely
    different line still writes."""
    s = WorkingSession()
    _install_transport(monkeypatch, [s])
    w = InmoTranslateWriter(mac="AA", configure_display=False, write_timeout_s=1.0)
    await w.open()

    await w.send(_line())
    await w.send(_line())  # identical columns, suppressed

    assert s.sent == [b"payload"]  # one write, not two
    assert w.sends_ok == 1
    assert w.sends_deduped == 1

    other = DisplayLine(
        segment_id="s2", revision=0, original="bye", translation="またね", target_language="ja"
    )
    await w.send(other)
    assert s.sent == [b"payload", b"payload"]
    assert w.sends_ok == 2
    await w.close()


async def test_single_language_mode_newline_separates_captions_after_the_first(monkeypatch):
    """The GO3 appends single-language captions onto one running line, so each
    caption after the first is newline-prefixed to grow the transcript into the
    lens's rolling line window; the first caption (fresh lens after the mode
    change) starts clean with no leading newline."""
    s = WorkingSession()
    _install_transport(monkeypatch, [s])
    captured: list[tuple[str, str]] = []
    monkeypatch.setattr(
        messages, "translation_text", lambda o, t, **k: captured.append((o, t)) or b"payload"
    )
    w = InmoTranslateWriter(mac="AA", configure_display=False, write_timeout_s=1.0)
    await w.open()
    w.set_display_mode("en")

    await w.send(_line())
    other = DisplayLine(
        segment_id="s2", revision=0, original="bye", translation="またね", target_language="ja"
    )
    await w.send(other)

    shown = [t for (_o, t) in captured if t]
    assert shown[0] == "hi"  # first caption: no leading newline
    assert shown[-1] == "\nbye"  # later caption: newline-prefixed
    await w.close()
