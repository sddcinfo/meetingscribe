"""Single-use attach tickets for screen-signaling WebSocket sessions.

An admin browser cannot open a screen-signaling WebSocket on the
strength of its ``scribe_admin`` cookie alone: it must first
``POST /api/admin/screen/mint-ticket`` (admin-gated) to obtain a
direction-bound, single-use ticket, then present it as the first WS
message. This binds each WebRTC session to a fresh admin-authenticated
action (CSRF-style defence) and prevents a stale tab from silently
re-grabbing the singleton ``present``/``desktop`` room.

Modelled on :mod:`meeting_scribe.kiosk.nonces`: in-process is correct
because the meeting-scribe server is single-process and the tickets are
only ever minted and consumed within it. Tickets are 32 random bytes
(hex), 60 s TTL, strictly single-use, bound to a direction so a
``present`` ticket can't be replayed on the ``desktop`` route.
"""

from __future__ import annotations

import secrets
import time
from threading import Lock
from typing import Final

# Directions a ticket may be minted for. ``present`` = Direction A
# (laptop -> HDMI), ``desktop`` = Direction B (GB10 desktop -> browser).
VALID_DIRECTIONS: Final[frozenset[str]] = frozenset({"present", "present-sink", "desktop"})

# 60 s mirrors the kiosk nonce TTL: generous slack between the mint POST
# and the WS open, with no meaningful replay window.
_TICKET_TTL_SECONDS: Final[float] = 60.0

# {ticket -> (direction, expires_at_monotonic)}
_tickets: dict[str, tuple[str, float]] = {}
_lock = Lock()


def _gc_locked(now: float) -> None:
    """Drop expired tickets. Caller holds ``_lock``."""
    for tkt in [t for t, (_d, exp) in _tickets.items() if exp <= now]:
        _tickets.pop(tkt, None)


def mint_ticket(direction: str) -> str:
    """Mint a fresh single-use ticket bound to ``direction``.

    Raises ``ValueError`` for an unknown direction (caller bug - the
    REST handler validates the request body before reaching here).
    """
    if direction not in VALID_DIRECTIONS:
        raise ValueError(f"unknown screen direction: {direction!r}")
    now = time.monotonic()
    ticket = secrets.token_hex(32)
    with _lock:
        _gc_locked(now)
        _tickets[ticket] = (direction, now + _TICKET_TTL_SECONDS)
    return ticket


def consume_ticket(ticket: str | None, direction: str) -> bool:
    """Atomically validate + remove a ticket for ``direction``.

    Returns True only for a single matching, unexpired ticket minted for
    the *same* direction. False for missing, expired, already-consumed,
    or wrong-direction tickets.
    """
    if not ticket or not isinstance(ticket, str):
        return False
    now = time.monotonic()
    with _lock:
        _gc_locked(now)
        entry = _tickets.pop(ticket, None)
        if entry is None:
            return False
        tkt_direction, exp = entry
        return tkt_direction == direction and exp > now


def _debug_pool_size() -> int:
    """Test helper: current live ticket count. Not for app code."""
    with _lock:
        return len(_tickets)
