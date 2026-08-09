"""SP325 LED-echo guard on the speakerphone meeting-record toggle.

Regression for the 2026-06-17 "start a meeting and it ends with nothing
captured" outage: when a meeting starts, the LED loop drives the off-hook /
recording LED and the SP325 firmware answers with a phantom call-button report
(~1 s later) that decodes as a Teams short-press. That press toggled the
just-started meeting straight back off. ``apply_meeting_record_toggle`` now
ignores a stop-toggle that arrives within ``_RECORD_TOGGLE_START_GUARD_S`` of the
meeting start, since no human starts then stops that fast.
"""

from __future__ import annotations

import time

import pytest

from meeting_scribe.runtime import state
from meeting_scribe.speakerphone import api as sp_api


@pytest.fixture
def _capture(monkeypatch: pytest.MonkeyPatch):
    calls: list[str] = []

    async def _fake_stop() -> dict:
        calls.append("stop")
        return {"did": "stop"}

    async def _fake_start() -> dict:
        calls.append("start")
        return {"did": "start"}

    monkeypatch.setattr(sp_api, "_stop_meeting", _fake_stop)
    monkeypatch.setattr(sp_api, "_start_meeting_with_default_profile", _fake_start)
    monkeypatch.setattr(sp_api, "build_state_payload", lambda: {"did": "noop"})
    return calls


@pytest.mark.asyncio
async def test_echo_within_guard_window_does_not_stop(
    monkeypatch: pytest.MonkeyPatch, _capture: list
) -> None:
    monkeypatch.setattr(state, "current_meeting", object())  # recording
    monkeypatch.setattr(state, "meeting_start_time", time.monotonic())  # just now
    out = await sp_api.apply_meeting_record_toggle()
    assert _capture == []  # the phantom echo was ignored, no stop
    assert out == {"did": "noop"}


@pytest.mark.asyncio
async def test_deliberate_stop_after_guard_window(
    monkeypatch: pytest.MonkeyPatch, _capture: list
) -> None:
    monkeypatch.setattr(state, "current_meeting", object())  # recording
    monkeypatch.setattr(
        state,
        "meeting_start_time",
        time.monotonic() - (sp_api._RECORD_TOGGLE_START_GUARD_S + 1.0),
    )
    await sp_api.apply_meeting_record_toggle()
    assert _capture == ["stop"]  # a real press well after start still stops


@pytest.mark.asyncio
async def test_toggle_from_idle_starts(monkeypatch: pytest.MonkeyPatch, _capture: list) -> None:
    monkeypatch.setattr(state, "current_meeting", None)  # idle
    monkeypatch.setattr(state, "meeting_start_time", 0.0)
    await sp_api.apply_meeting_record_toggle()
    assert _capture == ["start"]
