"""Authorization on the ``/api/ws/view`` transcript stream (Part A).

The HTTP auth middleware never runs for WebSocket scopes, so ``_authorize_view_ws``
is the only gate keeping an off-box AP client out of live meeting content. These
tests pin the authorized matrix (admin / guest / kiosk cookie, plus the on-box
loopback sidecar) and prove an unauthenticated off-box client is closed before any
journal replay.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, WebSocketDisconnect
from starlette.testclient import TestClient

from meeting_scribe.runtime import state
from meeting_scribe.terminal.auth import (
    COOKIE_NAME,
    KIOSK_COOKIE_NAME,
    AdminSecretStore,
    CookieSigner,
)
from meeting_scribe.ws.view_broadcast import _authorize_view_ws
from meeting_scribe.ws.view_broadcast import router as view_router


def _ws(cookies: dict | None = None, host: str | None = None) -> SimpleNamespace:
    """A stand-in WebSocket carrying just what ``_authorize_view_ws`` reads."""
    client = SimpleNamespace(host=host) if host is not None else None
    return SimpleNamespace(cookies=cookies or {}, client=client)


@pytest.fixture(autouse=True)
def _clear_signers(monkeypatch):
    """Start every test with no signers so each case installs only what it needs."""
    monkeypatch.setattr(state, "_terminal_cookie_signer", None, raising=False)
    monkeypatch.setattr(state, "_kiosk_cookie_signer", None, raising=False)


def test_authorize_rejects_offbox_no_cookie(appliance_profile) -> None:
    """An AP client (non-loopback) with no cookie is not authorized.

    Appliance posture: this "off-box client is untrusted" contract is the
    appliance's, where strangers join the box's own AP. On an auth-off host the
    view WebSocket is an OPEN read (documented in host-profiles.md), so a
    cookieless LAN client is authorized there by design; pinning the appliance
    keeps the test about the AP-stranger gate it names.
    """
    assert _authorize_view_ws(_ws(host="10.42.0.5")) == (False, False)


def test_authorize_permits_loopback_sidecar() -> None:
    """The on-box display sidecar dials from loopback with no cookie."""
    assert _authorize_view_ws(_ws(host="127.0.0.1")) == (True, False)
    assert _authorize_view_ws(_ws(host="::1")) == (True, False)


def test_authorize_permits_admin_cookie(monkeypatch) -> None:
    signer = CookieSigner(secret=b"a" * 32)
    monkeypatch.setattr(state, "_terminal_cookie_signer", signer, raising=False)
    ws = _ws(cookies={COOKIE_NAME: signer.issue()}, host="10.42.0.5")
    assert _authorize_view_ws(ws) == (True, False)


def test_authorize_permits_kiosk_cookie_and_flags_role(monkeypatch) -> None:
    from meeting_scribe.terminal.auth import _KIOSK_COOKIE_HMAC_INFO

    signer = CookieSigner(secret=b"k" * 32, hmac_info=_KIOSK_COOKIE_HMAC_INFO)
    monkeypatch.setattr(state, "_kiosk_cookie_signer", signer, raising=False)
    ws = _ws(cookies={KIOSK_COOKIE_NAME: signer.issue()}, host="10.42.0.5")
    assert _authorize_view_ws(ws) == (True, True)


def test_authorize_permits_guest_cookie(monkeypatch) -> None:
    from meeting_scribe.routes.guest_auth import GUEST_COOKIE, _sign_guest_cookie

    secret = b"guest-secret-padded-to-32-bytes!!"
    monkeypatch.setattr(
        state,
        "admin_secret_store",
        AdminSecretStore(path=Path("/nonexistent"), secret=secret),
        raising=False,
    )
    ws = _ws(cookies={GUEST_COOKIE: _sign_guest_cookie(secret)}, host="10.42.0.5")
    assert _authorize_view_ws(ws) == (True, False)


def test_view_ws_unauthenticated_rejected_before_replay(monkeypatch, appliance_profile) -> None:
    """A cookieless off-box handshake is closed 1008 and never triggers replay.

    Appliance posture for the same reason as
    ``test_authorize_rejects_offbox_no_cookie``: the view WS is an open read on
    an auth-off host, so the pre-replay rejection is an appliance-only contract.
    """
    reads: list[str] = []

    def _read_journal_raw(meeting_id, max_lines=500):
        reads.append(meeting_id)
        return [json.dumps({"segment_id": "s1", "text": "secret", "is_final": True})]

    monkeypatch.setattr(state, "current_meeting", SimpleNamespace(meeting_id="m1"), raising=False)
    monkeypatch.setattr(
        state, "storage", SimpleNamespace(read_journal_raw=_read_journal_raw), raising=False
    )

    app = FastAPI()
    app.include_router(view_router)
    client = TestClient(app, base_url="http://test")
    with (
        client,
        pytest.raises(WebSocketDisconnect) as exc,
        client.websocket_connect("/api/ws/view"),
    ):
        pass
    assert exc.value.code == 1008
    assert reads == []  # rejected before any journal read


def test_view_ws_admin_receives_replayed_events(monkeypatch) -> None:
    """An authenticated admin handshake accepts and receives the journal replay."""
    signer = CookieSigner(secret=b"a" * 32)
    monkeypatch.setattr(state, "_terminal_cookie_signer", signer, raising=False)
    monkeypatch.setattr(state, "current_meeting", SimpleNamespace(meeting_id="m1"), raising=False)
    monkeypatch.setattr(
        state,
        "storage",
        SimpleNamespace(
            read_journal_raw=lambda mid, max_lines=500: [
                json.dumps({"segment_id": "s1", "text": "hello", "is_final": True})
            ]
        ),
        raising=False,
    )

    app = FastAPI()
    app.include_router(view_router)
    header = {"cookie": f"{COOKIE_NAME}={signer.issue()}"}
    with (
        TestClient(app, base_url="http://test") as client,
        client.websocket_connect("/api/ws/view", headers=header) as ws,
    ):
        # The connect snapshot (meeting_meta) precedes the journal replay.
        meta = json.loads(ws.receive_text())
        assert meta["type"] == "meeting_meta"
        assert meta["meeting_id"] == "m1"
        replayed = json.loads(ws.receive_text())
        assert replayed["segment_id"] == "s1"
