from __future__ import annotations

import json
from types import SimpleNamespace

from fastapi import FastAPI
from starlette.testclient import TestClient

from meeting_scribe.runtime import state
from meeting_scribe.server_support.sessions import ClientSession
from meeting_scribe.terminal.auth import COOKIE_NAME, CookieSigner
from meeting_scribe.ws import admin as admin_ws_mod
from meeting_scribe.ws.view_broadcast import router as view_router


def _admin_cookie_header(monkeypatch) -> dict[str, str]:
    """Install a real admin cookie signer in state and return a Cookie header
    that carries a valid ``scribe_admin`` cookie for the view-WS handshake."""
    signer = CookieSigner(secret=b"a" * 32)
    monkeypatch.setattr(state, "_terminal_cookie_signer", signer, raising=False)
    return {"cookie": f"{COOKIE_NAME}={signer.issue()}"}


def test_view_ws_rejects_mutation_messages(monkeypatch) -> None:
    monkeypatch.setattr(state, "current_meeting", None, raising=False)
    app = FastAPI()
    app.include_router(view_router)
    with (
        TestClient(app, base_url="http://test") as client,
        client.websocket_connect("/api/ws/view", headers=_admin_cookie_header(monkeypatch)) as ws,
    ):
        # The server sends a meeting_meta snapshot on connect (idle here); the
        # lens sidecar reads it. Consume it before the mutation exchange.
        meta = json.loads(ws.receive_text())
        assert meta["type"] == "meeting_meta"
        ws.send_text(json.dumps({"type": "set_interpretation", "enabled": True}))
        body = json.loads(ws.receive_text())
        assert body["code"] == 403


def test_admin_ws_mute_web_does_not_mute_bt(monkeypatch) -> None:
    async def allow(_ws):
        return True

    monkeypatch.setattr(admin_ws_mod, "require_admin_ws", allow)
    app = FastAPI()
    app.include_router(admin_ws_mod.router)

    web = object()
    bt = object()
    state._audio_out_clients.update({web, bt})
    state._audio_out_prefs[web] = ClientSession(transport="web_browser")
    state._audio_out_prefs[bt] = ClientSession(transport="bt_headset")
    try:
        with (
            TestClient(app, base_url="http://test") as client,
            client.websocket_connect("/api/ws/admin") as ws,
        ):
            ws.send_text(json.dumps({"type": "mute_web"}))
            body = json.loads(ws.receive_text())
            assert body["type"] == "interpretation_ack"
        assert state._audio_out_prefs[web].delivery_mode == "drop"
        assert state._audio_out_prefs[bt].delivery_mode == "simultaneous"
    finally:
        state._audio_out_clients.discard(web)
        state._audio_out_clients.discard(bt)
        state._audio_out_prefs.pop(web, None)
        state._audio_out_prefs.pop(bt, None)


def test_admin_set_language_pair_filters_buffer(monkeypatch) -> None:
    class FakeQueue:
        def __init__(self) -> None:
            self.languages = None

        def set_languages(self, languages):
            self.languages = languages

    class FakeAsr(FakeQueue):
        pass

    class FakeBuffer:
        def __init__(self) -> None:
            self.pair = None

        async def filter_for_language_pair(self, pair):
            self.pair = pair
            return 0

    written = []
    old_meeting = state.current_meeting
    old_storage = state.storage
    old_queue = state.translation_queue
    old_asr = state.asr_backend
    old_buffer = state.interpretation_buffer
    state.current_meeting = SimpleNamespace(meeting_id="m1", language_pair=["en", "ja"])
    state.storage = SimpleNamespace(_write_meta=lambda meta: written.append(meta.language_pair))
    state.translation_queue = FakeQueue()
    state.asr_backend = FakeAsr()
    state.interpretation_buffer = FakeBuffer()
    try:
        import asyncio

        result = asyncio.run(admin_ws_mod._set_language_pair(["en", "zh"]))
        assert result["ok"] is True
        assert written == [["en", "zh"]]
        assert state.translation_queue.languages == ["en", "zh"]
        assert state.asr_backend.languages == ["en", "zh"]
        assert state.interpretation_buffer.pair == ["en", "zh"]
    finally:
        state.current_meeting = old_meeting
        state.storage = old_storage
        state.translation_queue = old_queue
        state.asr_backend = old_asr
        state.interpretation_buffer = old_buffer


def test_admin_set_language_pair_broadcasts_meeting_meta_changed(monkeypatch) -> None:
    """Live admin pair edits emit ``meeting_meta_changed`` to view
    clients so popout / kiosk can re-render header chrome without a
    /api/status poll. Replacing the 5s poll path (PR 4 Commit B) is
    gated on this broadcast landing.
    """
    captured: list[dict] = []

    async def _capture(payload: dict) -> None:
        captured.append(payload)

    monkeypatch.setattr(admin_ws_mod, "_broadcast_json", _capture)

    class _Stub:
        def set_languages(self, _languages):
            return None

    class _NoopBuffer:
        async def filter_for_language_pair(self, _pair):
            return 0

    old_meeting = state.current_meeting
    old_storage = state.storage
    old_queue = state.translation_queue
    old_asr = state.asr_backend
    old_buffer = state.interpretation_buffer
    state.current_meeting = SimpleNamespace(meeting_id="meta-test", language_pair=["en", "ja"])
    state.storage = SimpleNamespace(_write_meta=lambda meta: None)
    state.translation_queue = _Stub()
    state.asr_backend = _Stub()
    state.interpretation_buffer = _NoopBuffer()
    try:
        import asyncio

        result = asyncio.run(admin_ws_mod._set_language_pair(["de", "fr"]))
        assert result["ok"] is True
        meta_events = [p for p in captured if p.get("type") == "meeting_meta_changed"]
        assert len(meta_events) == 1, (
            f"expected exactly one meeting_meta_changed broadcast, got {captured!r}"
        )
        ev = meta_events[0]
        assert ev["meeting_id"] == "meta-test"
        assert ev["language_pair"] == ["de", "fr"]
    finally:
        state.current_meeting = old_meeting
        state.storage = old_storage
        state.translation_queue = old_queue
        state.asr_backend = old_asr
        state.interpretation_buffer = old_buffer
