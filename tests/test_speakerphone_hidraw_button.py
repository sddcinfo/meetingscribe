"""WS4: the SP325 call (Teams) button is read from its vendor hidraw report.

On this SP325 firmware the call button is a vendor-page HID report the kernel
never turns into an evdev keycode, so the telephony evdev reader is blind to it -
pressing Teams did nothing. Identified by probing /dev/hidraw0:

    10 00 03 00 04 07   press   (report id 0x10, byte[4]=0x04)
    10 00 03 00 05 06   release (byte[4]=0x05)

These pin the decoder + that a press/release drives the SAME ButtonStateMachine ->
``_emit_press`` -> action dispatch the evdev path uses (teams short-press =
meeting_record_toggle), so the button starts/stops a meeting.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from pathlib import Path

import pytest

from meeting_scribe.speakerphone.daemon import DeviceSession, _decode_sp325_button_report


def test_decode_press() -> None:
    assert _decode_sp325_button_report(bytes.fromhex("100003000407")) is True


def test_decode_release() -> None:
    assert _decode_sp325_button_report(bytes.fromhex("100003000506")) is False


def test_decode_volume_report_ignored() -> None:
    # Volume reports (id 0x0c) reach evdev + the consumer observer; the hidraw
    # button reader must not treat them as the call button.
    assert _decode_sp325_button_report(bytes.fromhex("0c01")) is None
    assert _decode_sp325_button_report(bytes.fromhex("0c02")) is None
    assert _decode_sp325_button_report(bytes.fromhex("0c00")) is None


def test_decode_wrong_id_or_short_read() -> None:
    assert _decode_sp325_button_report(b"") is None
    assert _decode_sp325_button_report(bytes.fromhex("1000")) is None  # too short
    assert _decode_sp325_button_report(bytes.fromhex("070003000407")) is None  # wrong id
    assert _decode_sp325_button_report(bytes.fromhex("100003000000")) is None  # unknown state


def _make_session() -> DeviceSession:
    return DeviceSession(
        device_key="413c:8223",
        evdev_path=Path("/dev/null"),
        hidraw_path=Path("/dev/null"),
        client=object(),  # the reader never touches the client
        mapping_doc={"long_press_ms": 1000},
    )


@pytest.mark.asyncio
async def test_hidraw_reader_emits_teams_short_press(monkeypatch) -> None:
    """A press then a quick release on the hidraw node emits a teams short-press
    through the shared dispatch path."""
    monkeypatch.setattr("meeting_scribe.speakerphone.daemon._SP325_TEAMS_BUTTON_ENABLED", True)
    r, w = os.pipe()
    os.set_blocking(r, False)

    session = _make_session()
    presses: list = []

    async def _record(event) -> None:
        presses.append(event)

    async def _open() -> int:
        return r

    monkeypatch.setattr(session, "_emit_press", _record)
    monkeypatch.setattr(session, "_open_hidraw_read_with_retry", _open)

    task = asyncio.create_task(session._run_hidraw_buttons())
    try:
        await asyncio.sleep(0.05)  # let add_reader wire up
        os.write(w, bytes.fromhex("100003000407"))  # press
        await asyncio.sleep(0.05)
        os.write(w, bytes.fromhex("100003000506"))  # release -> short press
        await asyncio.sleep(0.1)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        os.close(w)

    assert any(
        getattr(p, "button", None) == "teams" and getattr(p, "kind", None) == "short"
        for p in presses
    ), f"expected a teams short-press, got {presses}"


@pytest.mark.asyncio
async def test_hidraw_reader_fires_on_lone_edge(monkeypatch) -> None:
    """The SP325 firmware often emits only ONE edge per flaky press; a lone
    release (no preceding press) must still fire one toggle."""
    monkeypatch.setattr("meeting_scribe.speakerphone.daemon._SP325_TEAMS_BUTTON_ENABLED", True)
    r, w = os.pipe()
    os.set_blocking(r, False)

    session = _make_session()
    presses: list = []

    async def _record(event) -> None:
        presses.append(event)

    async def _open() -> int:
        return r

    monkeypatch.setattr(session, "_emit_press", _record)
    monkeypatch.setattr(session, "_open_hidraw_read_with_retry", _open)

    task = asyncio.create_task(session._run_hidraw_buttons())
    try:
        await asyncio.sleep(0.05)
        os.write(w, bytes.fromhex("100003000506"))  # lone release, no press
        await asyncio.sleep(0.1)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        os.close(w)

    assert len(presses) == 1
    assert getattr(presses[0], "button", None) == "teams"


@pytest.mark.asyncio
async def test_hidraw_reader_disabled_by_default(monkeypatch) -> None:
    """Default-off (2026-06-17 firmware LED-echo guard): the reader returns
    immediately and never opens the node or emits a press, so a phantom
    call-button echo cannot toggle meetings."""
    monkeypatch.setattr("meeting_scribe.speakerphone.daemon._SP325_TEAMS_BUTTON_ENABLED", False)
    session = _make_session()
    presses: list = []
    opened = False

    async def _record(event) -> None:
        presses.append(event)

    async def _open() -> int:
        nonlocal opened
        opened = True
        return -1

    monkeypatch.setattr(session, "_emit_press", _record)
    monkeypatch.setattr(session, "_open_hidraw_read_with_retry", _open)

    await session._run_hidraw_buttons()  # returns immediately, no task needed
    assert presses == []
    assert opened is False  # never even opened the hidraw node


@pytest.mark.asyncio
async def test_hidraw_reader_ignores_volume_reports(monkeypatch) -> None:
    """Volume reports on the same hidraw node must not emit any press."""
    r, w = os.pipe()
    os.set_blocking(r, False)

    session = _make_session()
    presses: list = []

    async def _record(event) -> None:
        presses.append(event)

    async def _open() -> int:
        return r

    monkeypatch.setattr(session, "_emit_press", _record)
    monkeypatch.setattr(session, "_open_hidraw_read_with_retry", _open)

    task = asyncio.create_task(session._run_hidraw_buttons())
    try:
        await asyncio.sleep(0.05)
        os.write(w, bytes.fromhex("0c01"))  # volume up down
        os.write(w, bytes.fromhex("0c00"))  # volume up release
        await asyncio.sleep(0.1)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        os.close(w)

    assert presses == []
