"""Browser audio single-source enforcement (claim-on-audio).

Two outages this codifies:

1. 2026-06-17 "3× drift": multiple concurrent browser audio sockets each
   streamed mic PCM into the SAME meeting, so N recorders piled up as N× the
   sample rate into ASR, producing garbled, sped-up transcripts.

2. 2026-06-17 ":443 produces no audio": the first fix claimed the single
   recorder slot on CONNECT. But every client (recorder, view-only, kiosk,
   popout/float) connects to this same WS to RECEIVE transcript events, so a
   non-recording client that connected after the recorder (e.g. opening the
   float window) seized the slot and silenced the real recorder.

The correct rule: a socket becomes ``state.active_recorder_ws`` only when it
sends its FIRST audio frame (claim-on-audio). Non-recording clients never seize
the slot; concurrent recorders still collapse to one (newest audio wins).
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi import WebSocketDisconnect

from meeting_scribe.runtime import state
from meeting_scribe.ws import audio_input


async def _always_admin(_websocket: object) -> bool:
    return True


def _snapshot() -> dict:
    return {
        "ws_connections": set(state.ws_connections),
        "recorder_ws_connections": set(state.recorder_ws_connections),
        "active_recorder_ws": state.active_recorder_ws,
        "client_prefs": dict(state._client_prefs),
    }


def _restore(snap: dict) -> None:
    state.ws_connections.clear()
    state.ws_connections.update(snap["ws_connections"])
    state.recorder_ws_connections.clear()
    state.recorder_ws_connections.update(snap["recorder_ws_connections"])
    state.active_recorder_ws = snap["active_recorder_ws"]
    state._client_prefs.clear()
    state._client_prefs.update(snap["client_prefs"])


class _BaseWS:
    def __init__(self, name: str = "ws") -> None:
        self.name = name
        self.closed: tuple[int, str] | None = None

    async def accept(self) -> None:
        return None

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = (code, reason)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch):
    """Isolate shared registries + stub admin gate / server-mic for each test."""
    monkeypatch.setattr(audio_input, "require_admin_ws", _always_admin)
    monkeypatch.setattr(state, "server_mic_active", False)
    snap = _snapshot()
    state.ws_connections.clear()
    state.recorder_ws_connections.clear()
    state.active_recorder_ws = None
    state._client_prefs.clear()
    try:
        yield
    finally:
        _restore(snap)


@pytest.mark.asyncio
async def test_view_only_socket_never_silences_the_recorder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The 2026-06-17 ":443 no audio" regression: a non-recording socket that
    connects AFTER the recorder must not seize the source slot."""
    handled: list[bytes] = []

    async def _fake_handle(data: bytes) -> None:
        handled.append(data)

    monkeypatch.setattr(audio_input, "_handle_audio", _fake_handle)

    rec_sent = asyncio.Event()  # recorder has emitted its first frame
    view_done = asyncio.Event()  # view-only socket has connected + disconnected
    rec_release = asyncio.Event()  # let the recorder finish

    class _RecorderWS(_BaseWS):
        def __init__(self) -> None:
            super().__init__("recorder")
            self._first = True

        async def receive(self) -> dict:
            if self._first:
                self._first = False
                rec_sent.set()
                return {"bytes": b"REC-AUDIO-1"}
            # After the view-only socket has come and gone, send one more frame
            # to prove the recorder still owns the slot, then disconnect.
            await view_done.wait()
            if not rec_release.is_set():
                rec_release.set()
                return {"bytes": b"REC-AUDIO-2"}
            raise WebSocketDisconnect()

    class _ViewOnlyWS(_BaseWS):
        """Connects to receive transcripts; never sends a binary frame."""

        async def receive(self) -> dict:
            raise WebSocketDisconnect()

    rec = _RecorderWS()
    t_rec = asyncio.create_task(audio_input.websocket_audio(rec))
    await rec_sent.wait()
    # Recorder claimed the slot by sending audio.
    assert state.active_recorder_ws is rec

    # A view-only client connects AFTER the recorder and disconnects.
    await audio_input.websocket_audio(_ViewOnlyWS())
    view_done.set()

    await t_rec
    # The view-only socket never sent audio, so it never became active and
    # never evicted the recorder: BOTH recorder frames reached ASR.
    assert handled == [b"REC-AUDIO-1", b"REC-AUDIO-2"]
    assert rec.closed is None  # recorder was never superseded


@pytest.mark.asyncio
async def test_newer_recorder_evicts_older_on_audio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two genuine recorders collapse to one: the newer audio source wins and
    the older is evicted, so ASR never sees 2× the rate."""
    handled: list[bytes] = []

    async def _fake_handle(data: bytes) -> None:
        handled.append(data)

    monkeypatch.setattr(audio_input, "_handle_audio", _fake_handle)

    old_active = asyncio.Event()
    new_active = asyncio.Event()
    old_try_again = asyncio.Event()
    finish = asyncio.Event()

    class _OldWS(_BaseWS):
        def __init__(self) -> None:
            super().__init__("old")
            self._step = 0

        async def receive(self) -> dict:
            self._step += 1
            if self._step == 1:
                old_active.set()
                return {"bytes": b"OLD-1"}
            if self._step == 2:
                # Try to send again AFTER being superseded - must be dropped.
                await new_active.wait()
                old_try_again.set()
                return {"bytes": b"OLD-2-DROPPED"}
            await finish.wait()
            raise WebSocketDisconnect()

    class _NewWS(_BaseWS):
        def __init__(self) -> None:
            super().__init__("new")
            self._sent = False

        async def receive(self) -> dict:
            if not self._sent:
                self._sent = True
                await old_active.wait()
                new_active.set()
                return {"bytes": b"NEW-1"}
            await finish.wait()
            raise WebSocketDisconnect()

    old = _OldWS()
    new = _NewWS()
    t_old = asyncio.create_task(audio_input.websocket_audio(old))
    await old_active.wait()
    assert state.active_recorder_ws is old

    t_new = asyncio.create_task(audio_input.websocket_audio(new))
    await old_try_again.wait()
    # New recorder claimed on its audio frame; old was evicted.
    assert state.active_recorder_ws is new
    assert old.closed == (4002, "superseded by newer audio source")

    finish.set()
    await asyncio.gather(t_old, t_new)
    # OLD-1 (before supersede) reached ASR; OLD-2 (after supersede) dropped.
    assert b"OLD-1" in handled
    assert b"NEW-1" in handled
    assert b"OLD-2-DROPPED" not in handled


@pytest.mark.asyncio
async def test_sole_recorder_feeds_asr(monkeypatch: pytest.MonkeyPatch) -> None:
    """The single recorder's audio reaches ``_handle_audio`` and the slot
    clears on disconnect."""
    handled: list[bytes] = []

    async def _fake_handle(data: bytes) -> None:
        handled.append(data)

    monkeypatch.setattr(audio_input, "_handle_audio", _fake_handle)

    class _SoloWS(_BaseWS):
        def __init__(self) -> None:
            super().__init__("solo")
            self._frames = [{"bytes": b"SOLO-AUDIO"}]

        async def receive(self) -> dict:
            if self._frames:
                return self._frames.pop(0)
            raise WebSocketDisconnect()

    await audio_input.websocket_audio(_SoloWS())
    assert handled == [b"SOLO-AUDIO"]
    assert state.active_recorder_ws is None  # cleared after disconnect
