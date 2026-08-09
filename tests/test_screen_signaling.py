"""Unit tests for the screen-streaming signaling core.

Covers the pure logic - attach tickets and the one-source-N-sinks
signaling hub (sink-id routing, fan-out, supersede, teardown) - without
a running FastAPI app. Route-level auth is covered in test_screen_routes.py.
"""

from __future__ import annotations

import json

import pytest

from meeting_scribe.screen import tickets
from meeting_scribe.screen.signaling import SignalingHub


class FakePeer:
    """Minimal ``PeerLike`` capturing what the hub sends/closes."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.closed: int | None = None

    async def send_text(self, text: str) -> None:
        self.sent.append(text)

    async def close(self, code: int = 1000) -> None:
        self.closed = code

    def types(self) -> list[str]:
        return [json.loads(m).get("type") for m in self.sent]

    def last(self) -> dict:
        return json.loads(self.sent[-1])


# ── tickets ──────────────────────────────────────────────────────────


def test_ticket_is_single_use() -> None:
    tkt = tickets.mint_ticket("present")
    assert tickets.consume_ticket(tkt, "present") is True
    assert tickets.consume_ticket(tkt, "present") is False


def test_ticket_is_direction_bound() -> None:
    tkt = tickets.mint_ticket("present-sink")
    assert tickets.consume_ticket(tkt, "present") is False  # wrong direction burns it
    assert tickets.consume_ticket(tkt, "present-sink") is False


def test_present_sink_direction_is_valid() -> None:
    tkt = tickets.mint_ticket("present-sink")
    assert tickets.consume_ticket(tkt, "present-sink") is True


def test_ticket_rejects_garbage() -> None:
    assert tickets.consume_ticket(None, "present") is False
    assert tickets.consume_ticket("nope", "present") is False


def test_mint_rejects_unknown_direction() -> None:
    with pytest.raises(ValueError):
        tickets.mint_ticket("bogus")


def test_ticket_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = {"t": 1000.0}
    monkeypatch.setattr(tickets.time, "monotonic", lambda: clock["t"])
    tkt = tickets.mint_ticket("desktop")
    clock["t"] += tickets._TICKET_TTL_SECONDS + 1
    assert tickets.consume_ticket(tkt, "desktop") is False


# ── signaling hub: sink-id routing + fan-out ─────────────────────────


async def test_sink_join_notifies_source_with_id() -> None:
    hub = SignalingHub()
    src = FakePeer()
    await hub.join_source("present", src)
    sid = await hub.join_sink("present", FakePeer())
    assert src.types() == ["sink-joined"]
    assert src.last()["sink"] == sid


async def test_sink_before_source_then_source_learns_it() -> None:
    hub = SignalingHub()
    sink = FakePeer()
    await hub.join_sink("present", sink)
    assert sink.sent == []  # no source yet, sink waits
    src = FakePeer()
    await hub.join_source("present", src)
    assert src.types() == ["sink-joined"]  # source told about the existing sink


async def test_source_to_sink_routes_by_id() -> None:
    hub = SignalingHub()
    src, s1, s2 = FakePeer(), FakePeer(), FakePeer()
    await hub.join_source("present", src)
    id1 = await hub.join_sink("present", s1)
    await hub.join_sink("present", s2)
    assert await hub.relay_from_source("present", json.dumps({"type": "offer", "to": id1})) is True
    assert s1.types() == ["offer"]
    assert s2.sent == []  # only the addressed sink receives it


async def test_sink_to_source_stamps_from() -> None:
    hub = SignalingHub()
    src, sink = FakePeer(), FakePeer()
    await hub.join_source("present", src)
    sid = await hub.join_sink("present", sink)
    src.sent.clear()
    await hub.relay_from_sink("present", sid, json.dumps({"type": "answer", "sdp": "Y"}))
    msg = src.last()
    assert msg["type"] == "answer" and msg["from"] == sid and msg["sdp"] == "Y"


async def test_present_allows_many_sinks() -> None:
    hub = SignalingHub()
    src = FakePeer()
    await hub.join_source("present", src)
    a = await hub.join_sink("present", FakePeer())
    b = await hub.join_sink("present", FakePeer())
    assert a != b
    assert src.types() == ["sink-joined", "sink-joined"]


async def test_desktop_caps_at_one_sink() -> None:
    hub = SignalingHub()
    src, s1, s2 = FakePeer(), FakePeer(), FakePeer()
    await hub.join_source("desktop", src)
    await hub.join_sink("desktop", s1)
    src.sent.clear()
    await hub.join_sink("desktop", s2)  # supersedes s1
    assert s1.types() == ["superseded"]
    assert src.types() == ["sink-left", "sink-joined"]


async def test_leave_sink_notifies_source() -> None:
    hub = SignalingHub()
    src, sink = FakePeer(), FakePeer()
    await hub.join_source("present", src)
    sid = await hub.join_sink("present", sink)
    src.sent.clear()
    await hub.leave_sink("present", sid, sink)
    assert src.types() == ["sink-left"]
    assert src.last()["sink"] == sid


async def test_leave_sink_identity_guard() -> None:
    hub = SignalingHub()
    src, sink, other = FakePeer(), FakePeer(), FakePeer()
    await hub.join_source("present", src)
    sid = await hub.join_sink("present", sink)
    src.sent.clear()
    await hub.leave_sink("present", sid, other)  # wrong peer for that id
    assert src.sent == []


async def test_leave_source_notifies_all_sinks() -> None:
    hub = SignalingHub()
    src, s1, s2 = FakePeer(), FakePeer(), FakePeer()
    await hub.join_source("present", src)
    await hub.join_sink("present", s1)
    await hub.join_sink("present", s2)
    s1.sent.clear()
    s2.sent.clear()
    await hub.leave_source("present", src)
    assert s1.types() == ["peer-left"]
    assert s2.types() == ["peer-left"]


async def test_displaced_source_is_superseded_and_returned() -> None:
    hub = SignalingHub()
    a, b = FakePeer(), FakePeer()
    await hub.join_source("present", a)
    old = await hub.join_source("present", b)
    assert old is a
    assert a.types() == ["superseded"]


async def test_relay_from_source_unknown_sink_drops() -> None:
    hub = SignalingHub()
    src = FakePeer()
    await hub.join_source("present", src)
    assert await hub.relay_from_source("present", json.dumps({"type": "ice", "to": "999"})) is False
