"""In-process WebRTC signaling relay for screen streaming.

The hub owns one *room* per direction (``present`` / ``desktop``). Each
room has **one source** (the side with the media) and **N sinks**
(viewers). The hub assigns every sink a small id and relays opaque
signaling text between the source and a specific sink:

* sink joins -> the source is told ``{"type":"sink-joined","sink":<id>}``
  and creates a dedicated peer connection / offer for that sink.
* source -> sink: the source tags each message with ``"to":<id>``; the hub
  forwards it to that sink (which ignores the field).
* sink -> source: the hub stamps ``"from":<id>`` so the source can route
  answers/ICE to the matching peer connection.

``present`` allows many sinks (kiosk + admin pop-outs); ``desktop`` is
capped at one sink (the daemon source drives a single webrtcbin), so a
new desktop sink supersedes the previous one. The hub never parses SDP
and carries no media. State is in-process (single-process server).
"""

from __future__ import annotations

import contextlib
import json
import logging
from typing import Protocol

logger = logging.getLogger(__name__)

# Sinks allowed per direction. ``desktop`` is 1:1 (one webrtcbin daemon).
_MAX_SINKS: dict[str, int] = {"present": 0, "desktop": 1}  # 0 = unlimited


class PeerLike(Protocol):
    """The slice of a WebSocket the hub depends on (eases testing)."""

    async def send_text(self, text: str) -> None: ...
    async def close(self, code: int = 1000) -> None: ...


class Peer:
    """Thin wrapper over a Starlette ``WebSocket`` for the hub."""

    def __init__(self, ws: object) -> None:
        self._ws = ws

    async def send_text(self, text: str) -> None:
        await self._ws.send_text(text)  # type: ignore[attr-defined]

    async def send_json(self, obj: dict) -> None:
        await self.send_text(json.dumps(obj))

    async def close(self, code: int = 1000) -> None:
        with contextlib.suppress(Exception):
            await self._ws.close(code)  # type: ignore[attr-defined]


class _Room:
    def __init__(self) -> None:
        self.source: PeerLike | None = None
        self.sinks: dict[str, PeerLike] = {}
        self._next = 0

    def new_id(self) -> str:
        self._next += 1
        return str(self._next)


class SignalingHub:
    """One source + N sinks per direction; routes signaling by sink id."""

    def __init__(self) -> None:
        self._rooms: dict[str, _Room] = {}

    def _room(self, direction: str) -> _Room:
        return self._rooms.setdefault(direction, _Room())

    @staticmethod
    async def _send(peer: PeerLike | None, obj: dict) -> bool:
        if peer is None:
            return False
        with contextlib.suppress(Exception):
            await peer.send_text(json.dumps(obj))
            return True
        return False

    # ── source side ──────────────────────────────────────────────────
    async def join_source(self, direction: str, peer: PeerLike) -> PeerLike | None:
        """Register the room's source. Returns any displaced prior source
        (caller closes it). The new source is told about every sink already
        present so it can offer to each."""
        room = self._room(direction)
        old = room.source
        room.source = peer
        if old is not None and old is not peer:
            await self._send(old, {"type": "superseded"})
        for sid in list(room.sinks):
            await self._send(peer, {"type": "sink-joined", "sink": sid})
        return old

    async def relay_from_source(self, direction: str, text: str) -> bool:
        """Forward a source message (carrying ``"to":<sink id>``) to that sink."""
        room = self._rooms.get(direction)
        if room is None:
            return False
        try:
            sid = str(json.loads(text).get("to"))
        except ValueError, TypeError:
            return False
        sink = room.sinks.get(sid)
        if sink is None:
            return False
        with contextlib.suppress(Exception):
            await sink.send_text(text)
            return True
        return False

    async def leave_source(self, direction: str, peer: PeerLike) -> None:
        room = self._rooms.get(direction)
        if room is None or room.source is not peer:
            return
        room.source = None
        for sink in list(room.sinks.values()):
            await self._send(sink, {"type": "peer-left"})

    # ── sink side ────────────────────────────────────────────────────
    async def join_sink(self, direction: str, peer: PeerLike) -> str:
        """Register a sink; return its id. Tells the source to offer. For
        capped directions (``desktop``) supersedes the previous sink."""
        room = self._room(direction)
        cap = _MAX_SINKS.get(direction, 0)
        if cap == 1:
            for sid, old in list(room.sinks.items()):
                await self._send(old, {"type": "superseded"})
                del room.sinks[sid]
                await self._send(room.source, {"type": "sink-left", "sink": sid})
        sid = room.new_id()
        room.sinks[sid] = peer
        await self._send(room.source, {"type": "sink-joined", "sink": sid})
        return sid

    async def relay_from_sink(self, direction: str, sink_id: str, text: str) -> bool:
        """Stamp ``"from":<sink id>`` on a sink message and send to the source."""
        room = self._rooms.get(direction)
        if room is None or room.source is None:
            return False
        try:
            msg = json.loads(text)
        except ValueError, TypeError:
            return False
        msg["from"] = sink_id
        with contextlib.suppress(Exception):
            await room.source.send_text(json.dumps(msg))
            return True
        return False

    async def leave_sink(self, direction: str, sink_id: str, peer: PeerLike) -> None:
        room = self._rooms.get(direction)
        if room is None or room.sinks.get(sink_id) is not peer:
            return
        del room.sinks[sink_id]
        await self._send(room.source, {"type": "sink-left", "sink": sink_id})


# Module-level singleton used by the route handlers.
hub = SignalingHub()
