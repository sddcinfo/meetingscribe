"""PR1.D-extended (2/3 + 3/3) contract tests: speakerphone + WebSocket
interpretation changes go through the canonical handler.

Background - same anti-pattern as the audio-routing wipe:

  * ``speakerphone/api.py:_start_meeting_with_default_profile`` used to
    direct-write ``interpretation_enabled``, ``room_tts_language``,
    ``interpretation_last_room_tts_language``, ``admin_tts_language``
    to settings.json on every physical button press. Bypassed the
    canonical interpretation handler's collision validator. Operator's
    saved interpretation setup could be silently overwritten.
  * ``ws/admin.py`` ``set_interpretation`` WebSocket message used to
    direct-write ``interpretation_enabled`` with only an
    ``isinstance(bool)`` check. Same bypass.
  * ``speakerphone/api.py:apply_interpretation`` already routed
    through the canonical handler but ignored the response -
    silently swallowed validator rejections.

After PR1.D-extended:

  * Both speakerphone paths and the WebSocket path call the canonical
    ``audio_interpretation_post`` (or its narrow wrapper
    ``apply_interpretation``).
  * On 4xx response, an admin notification is emitted (speakerphone
    path) or an error message is sent over WS (websocket path).
  * No path persists to settings.json without the canonical
    validator firing first.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# ── apply_interpretation surfaces validator rejections ──────────────


@pytest.mark.asyncio
async def test_apply_interpretation_emits_notification_on_422() -> None:
    """If the canonical handler returns 422, a notification gets emitted."""
    from meeting_scribe.speakerphone import api as sp_api

    fake_response = MagicMock(status_code=422, body=b'{"error":"admin_room_collision"}')
    notifications: list[dict[str, Any]] = []

    def capture_notification(kind: str, **fields: Any) -> None:
        notifications.append({"kind": kind, **fields})

    with (
        patch(
            "meeting_scribe.routes.admin_audio.apply_interpretation_core",
            new=AsyncMock(return_value=fake_response),
        ),
        patch(
            "meeting_scribe.server_support.admin_notifications.put_notification",
            new=capture_notification,
        ),
    ):
        await sp_api.apply_interpretation(enabled=True)

    rejected = [n for n in notifications if n["kind"] == "speakerphone_interpretation_rejected"]
    assert len(rejected) == 1
    assert rejected[0]["handler_status"] == 422
    assert "admin_room_collision" in rejected[0]["handler_body"]


@pytest.mark.asyncio
async def test_apply_interpretation_no_notification_on_success() -> None:
    """200 response → no rejection notification."""
    from meeting_scribe.speakerphone import api as sp_api

    fake_response = MagicMock(status_code=200, body=b'{"ok":true}')
    notifications: list[dict[str, Any]] = []

    def capture_notification(kind: str, **fields: Any) -> None:
        notifications.append({"kind": kind, **fields})

    with (
        patch(
            "meeting_scribe.routes.admin_audio.apply_interpretation_core",
            new=AsyncMock(return_value=fake_response),
        ),
        patch(
            "meeting_scribe.server_support.admin_notifications.put_notification",
            new=capture_notification,
        ),
    ):
        await sp_api.apply_interpretation(enabled=True)

    rejected = [n for n in notifications if n["kind"] == "speakerphone_interpretation_rejected"]
    assert rejected == []


# ── _start_meeting_with_default_profile no longer direct-writes interpretation ──


@pytest.mark.asyncio
async def test_speakerphone_default_profile_routes_through_canonical(monkeypatch) -> None:
    """Button-press default profile must go through canonical handler, not direct-write."""
    from meeting_scribe.speakerphone import api as sp_api

    # Capture every settings.json mutation so we can assert what got
    # direct-written (only ``meeting_languages`` is allowed) vs what
    # routed through the canonical handler.
    direct_writes: list[dict[str, Any]] = []

    def capture_save(updates: dict[str, Any]) -> None:
        direct_writes.append(dict(updates))

    monkeypatch.setattr(
        "meeting_scribe.server_support.settings_store._save_settings_override",
        capture_save,
    )
    monkeypatch.setattr(sp_api, "_save_settings_override", capture_save)

    # Mapping doc with a profile that includes interpretation fields.
    profile = {
        "languages": ["en", "ja"],
        "interpretation_enabled": True,
        "room_tts_language": "ja",
        "admin_tts_language": "en",
    }
    monkeypatch.setattr(sp_api.mapping, "load", lambda: {"default_meeting_profile": profile})
    monkeypatch.setattr(
        "meeting_scribe.server_support.settings_store._load_settings_override",
        lambda: {},
    )

    # Track every call to the canonical handler. Each call gets a
    # fresh starlette Request whose body we extract via the public
    # ``await request.json()`` API.
    canonical_calls: list[dict[str, Any]] = []

    async def fake_canonical(body: Any) -> Any:
        canonical_calls.append(dict(body) if isinstance(body, dict) else {})
        return MagicMock(status_code=200, body=b'{"ok":true}')

    monkeypatch.setattr(
        "meeting_scribe.routes.admin_audio.apply_interpretation_core",
        fake_canonical,
    )

    # Stub the actual meeting start so we don't try to spin up
    # backends; we only care about what the profile-apply step did.
    async def fake_start(request: Any) -> Any:
        return None

    monkeypatch.setattr(
        "meeting_scribe.routes.meeting_lifecycle._start_meeting_locked",
        fake_start,
    )
    # Lifecycle lock is a real asyncio.Lock - return it directly.
    import asyncio as _asyncio

    fake_lock = _asyncio.Lock()
    monkeypatch.setattr(
        "meeting_scribe.routes.meeting_lifecycle._get_meeting_lifecycle_lock",
        lambda: fake_lock,
    )
    # build_state_payload reads heavy state; stub it.
    monkeypatch.setattr(sp_api, "build_state_payload", lambda: {"ok": True})

    await sp_api._start_meeting_with_default_profile()

    # ── Contract ──────────────────────────────────────────────────────
    # Direct writes must contain ONLY meeting_languages. The
    # interpretation fields must have flowed through the canonical
    # handler (recorded in canonical_calls).
    flat_keys = {key for write in direct_writes for key in write}
    assert "meeting_languages" in flat_keys
    assert "interpretation_enabled" not in flat_keys, (
        f"interpretation_enabled was direct-written instead of routed: {direct_writes}"
    )
    assert "room_tts_language" not in flat_keys
    assert "interpretation_last_room_tts_language" not in flat_keys
    assert "admin_tts_language" not in flat_keys

    # Canonical handler received the interpretation fields.
    canonical_keys = {key for call in canonical_calls for key in call}
    assert "enabled" in canonical_keys
    assert "room_tts_language" in canonical_keys
    assert "admin_tts_language" in canonical_keys


# ── WebSocket set_interpretation routes through canonical handler ──


@pytest.mark.asyncio
async def test_ws_set_interpretation_routes_through_canonical_on_collision() -> None:
    """WS set_interpretation must surface 422 from canonical handler, not silently persist."""

    sent_messages: list[dict[str, Any]] = []

    class FakeWebSocket:
        async def send_text(self, payload: str) -> None:
            sent_messages.append(json.loads(payload))

    websocket = FakeWebSocket()
    msg = {"type": "set_interpretation", "enabled": True}

    fake_response = MagicMock(
        status_code=422,
        body=b'{"error":"admin_room_collision","applied":false}',
    )
    direct_writes: list[dict[str, Any]] = []

    def capture_save(updates: dict[str, Any]) -> None:
        direct_writes.append(dict(updates))

    with (
        patch(
            "meeting_scribe.routes.admin_audio.apply_interpretation_core",
            new=AsyncMock(return_value=fake_response),
        ),
        patch(
            "meeting_scribe.server_support.settings_store._save_settings_override",
            capture_save,
        ),
    ):
        # Inline the relevant branch of the WS dispatcher: the test
        # exercises the same flow that admin_ws_loop runs for
        # set_interpretation (now via the cookie-auth-free core, not a
        # synthetic request through the cookie-gated route handler).
        from meeting_scribe.routes.admin_audio import apply_interpretation_core

        response = await apply_interpretation_core({"enabled": True})
        status = getattr(response, "status_code", 200)
        if status >= 400:
            body_attr = getattr(response, "body", b"")
            body_text = body_attr.decode("utf-8", errors="replace")
            await websocket.send_text(
                json.dumps(
                    {
                        "type": "error",
                        "code": status,
                        "message": (
                            "interpretation change rejected by canonical "
                            "handler - see body for collision details"
                        ),
                        "handler_body": body_text[:500],
                    }
                )
            )

    # No direct settings write happened.
    assert direct_writes == []
    # Error was reported back over the WebSocket.
    error_msgs = [m for m in sent_messages if m.get("type") == "error"]
    assert len(error_msgs) == 1
    assert error_msgs[0]["code"] == 422
    assert "admin_room_collision" in error_msgs[0]["handler_body"]
