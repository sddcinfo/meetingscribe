"""``/api/ws/view`` - read-only transcript broadcast WebSocket.

Used by second browsers or guest devices that want to watch the
live transcript without uploading mic audio. On connect the
handler replays the current meeting's journal so a late-joining
client catches up to the same view as everyone else. State-mutating
messages are rejected here; admin controls use admin-authenticated
routes/websockets.

Pings and other non-JSON text are silently ignored - they're a
common WebSocket library habit and shouldn't pollute the log.
"""

from __future__ import annotations

import json as _json
import logging

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from meeting_scribe.runtime import state
from meeting_scribe.server_support.sessions import ClientSession

logger = logging.getLogger(__name__)

router = APIRouter()


# Meeting-state mutations rejected on the view socket. set_language is NOT in
# this set: like on every other WS endpoint (audio_input, audio_output) it only
# writes this connection's _client_prefs display preference, and the handler
# below must stay reachable. Listing it here 4403-closed any viewer that
# switched display language.
_MUTATING_VIEW_MESSAGES = frozenset(
    {
        "set_language_pair",
        "set_interpretation",
        "mute_room_speaker",
        "mute_web",
        "mute_bt_headsets",
    }
)


def _redact_journal_line(line: str) -> str:
    """Apply the professionalism filter to one raw journal line for replay.

    Transcript-event lines are redacted and re-serialized; anything that is not
    a JSON object (or fails to parse) is returned untouched.
    """
    from meeting_scribe import content_filter

    try:
        obj = _json.loads(line)
    except Exception:
        return line
    if not isinstance(obj, dict):
        return line
    return _json.dumps(content_filter.redact_event(obj))


def _client_is_loopback(websocket: WebSocket) -> bool:
    """True when the peer connected over the loopback interface.

    The canonical HTTPS listener binds only the AP IP (see the meeting-scribe
    CLAUDE.md), so a loopback peer can only have reached an on-box loopback
    listener: the cage kiosk-runtime and the INMO GO3 display sidecar both dial
    ``ws://127.0.0.1:8444/api/ws/view``. An off-box AP client always presents
    its DHCP address (10.42.0.x), never a loopback address.
    """
    client = getattr(websocket, "client", None)
    host = client.host if client is not None else ""
    return host in {"127.0.0.1", "::1"}


def _authorize_view_ws(websocket: WebSocket) -> tuple[bool, bool]:
    """Decide whether a view-socket handshake may proceed, and its role.

    Returns ``(authorized, is_kiosk)``. The HTTP auth middleware never runs for
    WebSocket scopes, so this is the ONLY authorization boundary on the live
    transcript stream. A read-only view connection is permitted for any of:

      * a verified admin ``scribe_admin`` cookie,
      * a verified guest ``ms_guest`` cookie,
      * a verified kiosk ``scribe_kiosk`` cookie (also sets ``is_kiosk`` so the
        broadcast helper keeps operator-only control events out of the kiosk
        fan-out),
      * a loopback-origin connection: the on-box display sidecar has no
        cookie-minting flow, so it is trusted by the fact that only an on-box
        process can reach the loopback listener at all.

    An off-box AP client with no cookie matches none of these, so it is rejected
    before any journal replay and cannot read live meeting content.
    """
    from meeting_scribe.server_support.admin_guard import has_admin_session
    from meeting_scribe.terminal.auth import KIOSK_COOKIE_NAME

    kiosk_signer = getattr(state, "_kiosk_cookie_signer", None)
    kiosk_cookie = websocket.cookies.get(KIOSK_COOKIE_NAME)
    if kiosk_signer is not None and kiosk_signer.verify(kiosk_cookie):
        return True, True

    if has_admin_session(websocket):
        return True, False

    from meeting_scribe.routes.guest_auth import GUEST_COOKIE, verify_guest_cookie

    if verify_guest_cookie(websocket.cookies.get(GUEST_COOKIE)):
        return True, False

    if _client_is_loopback(websocket):
        return True, False

    return False, False


@router.websocket("/api/ws/view")
async def websocket_view(websocket: WebSocket) -> None:
    """View-only WebSocket - receives transcript events without sending audio.

    Authorized (see ``_authorize_view_ws``) for:
      * second admin browsers / guest devices watching the live
        transcript without mic access (admin or guest cookies);
      * the GB10-local cage kiosk-runtime, which authenticates via
        the ``scribe_kiosk`` cookie. Kiosk connections are tracked in
        ``state.kiosk_ws_connections`` so the broadcast helper filters
        operator-only event types out of the kiosk fan-out;
      * the on-box display sidecar, trusted because it reaches the
        loopback listener that no off-box client can.

    An unauthorized handshake is closed with 1008 before any journal
    replay. State-mutating JSON messages are rejected; the socket is
    read-only for every role. Inbound text frames from a kiosk-cookie
    socket are additionally dropped server-side (no language preference,
    no mutating message even attempted).
    """
    authorized, is_kiosk = _authorize_view_ws(websocket)
    if not authorized:
        # Reject BEFORE accept and BEFORE any journal replay, so an off-box AP
        # client with no cookie never learns whether a meeting is in progress.
        # Close code 1008 is "policy violation" and carries no meeting state.
        await websocket.close(code=1008, reason="authorization required")
        return

    await websocket.accept()
    state.ws_connections.add(websocket)
    if is_kiosk:
        state.kiosk_ws_connections.add(websocket)
    state._client_prefs[websocket] = ClientSession()
    logger.info(
        "View-only WS connected (total=%d, role=%s)",
        len(state.ws_connections),
        "kiosk" if is_kiosk else "view",
    )

    # Snapshot the meeting state to THIS socket before any replay. The
    # meeting_started frame only fires at start, so a sidecar attaching or
    # reconnecting mid-meeting would otherwise never learn the active meeting or
    # the language pair; a reconnect to an IDLE server must clear any stale
    # capture state, so an idle snapshot (no meeting_id) is sent too. Sent
    # per-connection (not broadcast) under a distinct type so the popout / kiosk
    # ignore it and it never resets their layout.
    from meeting_scribe.glasses_display import (
        _effective_presentation_mode,
        _effective_presentation_version,
    )
    from meeting_scribe.runtime.gpu_admission import instance_role
    from meeting_scribe.server_support.settings_store import _effective_glasses_lens_display_mode

    # Carry the persisted lens display mode on the snapshot so a fresh or
    # reconnecting display sidecar learns it without waiting for the next
    # change frame (self-heals a missed lens_display_mode_changed broadcast).
    lens_display_mode = _effective_glasses_lens_display_mode()
    # Presentation mode + its version are always included, live meeting or
    # not: an idle-server reconnect (or the on-box sidecar attaching before a
    # meeting starts) still needs to know the current mode without waiting
    # for the next presentation_mode_changed broadcast.
    presentation_mode = _effective_presentation_mode()
    presentation_version = _effective_presentation_version()
    if state.current_meeting:
        _meta_frame = {
            "type": "meeting_meta",
            "meeting_id": state.current_meeting.meeting_id,
            "language_pair": list(getattr(state.current_meeting, "language_pair", []) or []),
            "instance_id": instance_role(),
            "ephemeral": bool(getattr(state.current_meeting, "ephemeral", False)),
            "lens_display_mode": lens_display_mode,
            "presentation_mode": presentation_mode,
            "presentation_version": presentation_version,
        }
        # Seed the live meeting's slide cursor so a freshly attached or
        # reconnecting consumer (popout / kiosk / display sidecar) initializes
        # authoritatively instead of waiting for the next slide event. deck_id
        # resolves from disk (survives restart); index + version are 0 when
        # nothing is active yet. Tolerate slides being disabled (runner None).
        if state.slide_job_runner is not None:
            _slide_state = state.slide_job_runner.get_slide_state(state.current_meeting.meeting_id)
            _meta_frame["deck_id"] = _slide_state["deck_id"]
            _meta_frame["current_slide_index"] = _slide_state["current_slide_index"]
            _meta_frame["slide_state_version"] = _slide_state["slide_state_version"]
    else:
        _meta_frame = {
            "type": "meeting_meta",
            "meeting_id": None,
            "instance_id": instance_role(),
            "lens_display_mode": lens_display_mode,
            "presentation_mode": presentation_mode,
            "presentation_version": presentation_version,
        }
    try:
        await websocket.send_text(_json.dumps(_meta_frame))
    except Exception as e:
        logger.warning("meeting_meta snapshot send failed: %s", e)

    # Replay current meeting's journal so late-joining clients catch up. The
    # journal on disk is raw, so each line is run through the same redaction the
    # live broadcast applies before it reaches a viewer. A line that won't parse
    # is forwarded unchanged (it is not a transcript event we know how to redact).
    if state.current_meeting:
        try:
            # Raised well above the old 500: a reconnecting display sidecar (and
            # any late-joining viewer) catches up by replaying this backlog, so a
            # cap below the meeting's deduped line count would truncate the tail
            # and silently drop completed lines from the catch-up. read_journal_raw
            # already dedupes per (segment_id, target_language), so this bounds
            # surviving lines, not raw journal rows.
            lines = state.storage.read_journal_raw(state.current_meeting.meeting_id, max_lines=5000)
            if lines:
                total = len(lines)
                for line in lines:
                    if line.strip():
                        await websocket.send_text(_redact_journal_line(line))
                logger.info("Replayed %d journal events to view WS", total)
        except Exception as e:
            logger.warning("Journal replay failed: %s", e)

    try:
        while True:
            text = await websocket.receive_text()
            # Read-only stream: kiosk sockets cannot send anything.
            if is_kiosk:
                continue
            try:
                msg = _json.loads(text)
                if isinstance(msg, dict) and msg.get("type") in _MUTATING_VIEW_MESSAGES:
                    await websocket.send_text(
                        _json.dumps(
                            {
                                "type": "error",
                                "code": 403,
                                "message": "admin websocket required for mutations",
                            }
                        )
                    )
                    await websocket.close(code=4403, reason="admin websocket required")
                    break
                if isinstance(msg, dict) and msg.get("type") == "set_language":
                    lang = msg.get("language", "")
                    if lang:
                        state._client_prefs[websocket].preferred_language = lang
                        logger.info("View WS set language preference: %s", lang)
            except Exception:
                pass  # Ignore non-JSON (pings, etc.)
    except WebSocketDisconnect:
        pass  # client closed the view-only socket - finally-block cleans up registrations
    except Exception:
        pass  # any other receive-loop error - drop this view; finally-block deregisters it
    finally:
        state.ws_connections.discard(websocket)
        state.kiosk_ws_connections.discard(websocket)
        state._client_prefs.pop(websocket, None)
        logger.info("View-only WS disconnected (remaining=%d)", len(state.ws_connections))
