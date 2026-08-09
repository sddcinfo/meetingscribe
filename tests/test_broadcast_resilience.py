"""A wedged WebSocket client must not stall the broadcast fan-out.

Before the per-send timeout, one client whose TCP buffer filled (it stopped
reading) blocked `await ws.send_text` forever, which froze every other client's
delivery and, because `_handle_audio` awaits the mic-level broadcast, audio
ingest with it. `_send_or_dead` bounds each send and culls a stuck socket.
"""

from __future__ import annotations

import asyncio

from meeting_scribe.server_support import broadcast


class _OkWs:
    def __init__(self):
        self.sent: list[str] = []

    async def send_text(self, text: str) -> None:
        self.sent.append(text)


class _WedgedWs:
    async def send_text(self, text: str) -> None:
        await asyncio.sleep(3600)  # never returns: client stopped reading


class _BrokenWs:
    async def send_text(self, text: str) -> None:
        raise RuntimeError("socket closed")


async def test_send_or_dead_culls_wedged_and_broken_keeps_healthy(monkeypatch):
    monkeypatch.setattr(broadcast, "_SEND_TIMEOUT_S", 0.05)
    ok, wedged, broken = _OkWs(), _WedgedWs(), _BrokenWs()
    dead: list = []

    await broadcast._send_or_dead(ok, "hello", dead)
    await broadcast._send_or_dead(wedged, "hello", dead)
    await broadcast._send_or_dead(broken, "hello", dead)

    assert ok.sent == ["hello"]  # healthy client received it
    assert ok not in dead
    assert wedged in dead  # timed out -> culled
    assert broken in dead  # raised -> culled


async def test_broadcast_json_does_not_block_on_one_wedged_client(monkeypatch):
    """End-to-end: a wedged client in the connection set is removed and the
    healthy client still gets the message, all within the send budget."""
    monkeypatch.setattr(broadcast, "_SEND_TIMEOUT_S", 0.05)
    ok, wedged = _OkWs(), _WedgedWs()
    monkeypatch.setattr(broadcast.state, "ws_connections", {ok, wedged})
    monkeypatch.setattr(broadcast.state, "kiosk_ws_connections", set())

    await asyncio.wait_for(
        broadcast._broadcast_json({"type": "mic_level", "peak_pct": 10}), timeout=2.0
    )

    assert ok.sent  # healthy client delivered
    assert wedged not in broadcast.state.ws_connections  # wedged client pruned
