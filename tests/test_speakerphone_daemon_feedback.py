"""Daemon-side operator feedback: a hung action surfaces a bounded "timed out"
failure, and a recently failed/rejected press lights the LED error pattern.

Both close gaps where a button press could leave the operator with no signal:
the per-action ``asyncio.wait_for`` bounds a slow/hung server independent of the
httpx client default, and ``_collect_signals`` drives the LED ``error`` state
from the most recent press outcome within a short recency window.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from meeting_scribe.speakerphone import constants as sp_constants
from meeting_scribe.speakerphone.daemon import DeviceSession
from meeting_scribe.speakerphone.evdev_listener import PressEvent

_DEVICE = "413c:8223"
_MAPPING = {
    "devices": {_DEVICE: {"buttons": {"phone": {"short": "tts_on", "long": "tts_off"}}}},
}


def _session(client) -> DeviceSession:
    return DeviceSession(
        device_key=_DEVICE,
        evdev_path=Path("/dev/null"),
        hidraw_path=Path("/dev/null"),
        client=client,
        mapping_doc=_MAPPING,
    )


class _SlowClient:
    """Its tts_on hangs past the per-action budget; report_press is recorded."""

    def __init__(self) -> None:
        self.reported: dict | None = None

    async def tts_on(self) -> dict:
        import asyncio

        await asyncio.sleep(0.5)
        return {}

    async def report_press(self, **kw) -> None:
        self.reported = kw


@pytest.mark.asyncio
async def test_emit_press_times_out_and_reports_failed(monkeypatch) -> None:
    monkeypatch.setattr(sp_constants, "DEFAULT_ACTION_TIMEOUT_MS", 20)
    client = _SlowClient()
    session = _session(client)

    await session._emit_press(PressEvent(button="phone", kind="short"))

    assert client.reported is not None
    assert client.reported["status"] == "failed"
    assert client.reported["reason"] == "timed out"
    assert client.reported["action"] == "tts_on"


class _StateClient:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    async def get_state(self) -> dict:
        return self._payload


def _signals_for(last_press: dict | None):
    import asyncio

    client = _StateClient({"interpretation": {}, "meeting": {}, "last_press": last_press})
    return asyncio.run(_session(client)._collect_signals())


def test_collect_signals_error_on_recent_failure() -> None:
    sig = _signals_for({"status": "failed", "at": time.time()})
    assert sig.error is True


def test_collect_signals_error_on_recent_rejection() -> None:
    sig = _signals_for({"status": "rejected", "at": time.time()})
    assert sig.error is True


def test_collect_signals_no_error_after_window() -> None:
    old = time.time() - (sp_constants.ACTION_ERROR_LED_WINDOW_S + 5)
    sig = _signals_for({"status": "failed", "at": old})
    assert sig.error is False


def test_collect_signals_no_error_on_ok_press() -> None:
    sig = _signals_for({"status": "ok", "at": time.time()})
    assert sig.error is False
