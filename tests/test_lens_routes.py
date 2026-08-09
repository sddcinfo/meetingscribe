"""Tests for the admin lens-preview routes.

Coverage:
  * admin gate (no cookie -> 403),
  * /current returns the newest manifest + health for the current meeting,
  * /frame/<id> streams the exact immutable frame with its detected mime,
  * an unknown/evicted id is 404,
  * a frame from a DIFFERENT meeting is refused (meeting-scope),
  * /current with no active meeting reports inactive.
"""

from __future__ import annotations

import hmac as _hmac
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from meeting_scribe.routes.lens import router as lens_router
from meeting_scribe.runtime import state
from meeting_scribe.terminal.auth import AdminSecretStore, CookieSigner
from sovereignsight_hub import lens_store

_TEST_CRED = "LensTestPwd"
_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


@pytest.fixture
def app(tmp_path, monkeypatch):
    secret_store = AdminSecretStore.load_or_create(tmp_path / "admin-secret")
    state_dir = tmp_path / "scribe-state"
    state_dir.mkdir(parents=True, exist_ok=True)
    expected = _hmac.new(secret_store.secret, _TEST_CRED.encode(), "sha256").hexdigest()
    (state_dir / "admin-password-hmac").write_text(expected)
    monkeypatch.setenv("SCRIBE_STATE_DIR", str(state_dir))
    # Point the lens store at a private runtime root the test writes into.
    runtime_root = tmp_path / "lens-runtime"
    monkeypatch.setenv("SCRIBE_LENS_RUNTIME_ROOT", str(runtime_root))
    cookie_signer = CookieSigner(secret_store.secret, max_age_seconds=60)
    monkeypatch.setattr(state, "_terminal_cookie_signer", cookie_signer)
    a = FastAPI()
    a.include_router(lens_router)
    return a, cookie_signer, runtime_root


def _client(app):
    a, signer, _ = app
    client = TestClient(a, base_url="https://test")
    client.cookies.set("scribe_admin", signer.issue())
    return client


def _publish(runtime_root, meeting_id) -> str:
    directory = lens_store.lens_dir(str(runtime_root), meeting_id)
    manifest = lens_store.publish_frame(
        directory,
        meeting_id=meeting_id,
        image=_PNG,
        verdict=lens_store.Verdict("ok", 0.91, "seq:3"),
    )
    lens_store.write_health(directory, {"last_delivered_ts": 123.0, "last_delivered_seq": 3})
    return manifest["frame_id"]


def test_current_requires_admin(app):
    a, _signer, _root = app
    with TestClient(a, base_url="https://test") as client:
        resp = client.get("/api/admin/lens/current")
    assert resp.status_code == 403


def test_current_and_frame_roundtrip(app, monkeypatch):
    _a, _signer, runtime_root = app
    monkeypatch.setattr(state, "current_meeting", SimpleNamespace(meeting_id="m1"))
    frame_id = _publish(runtime_root, "m1")

    with _client(app) as client:
        current = client.get("/api/admin/lens/current")
        assert current.status_code == 200
        body = current.json()
        assert body["active"] is True
        assert body["frame_id"] == frame_id
        assert body["meeting_id"] == "m1"
        assert body["verdict"]["verdict"] == "ok"
        assert body["health"]["last_delivered_seq"] == 3

        frame = client.get(f"/api/admin/lens/frame/{frame_id}")
        assert frame.status_code == 200
        assert frame.headers["content-type"] == "image/png"
        assert frame.content == _PNG


def test_frame_unknown_id_is_404(app, monkeypatch):
    _a, _signer, _root = app
    monkeypatch.setattr(state, "current_meeting", SimpleNamespace(meeting_id="m1"))
    with _client(app) as client:
        resp = client.get("/api/admin/lens/frame/deadbeefdeadbeef")
    assert resp.status_code == 404


def test_frame_from_other_meeting_refused(app, monkeypatch):
    # A frame published under a DIFFERENT meeting is never served for the current
    # one: the route resolves the current meeting's directory only.
    _a, _signer, runtime_root = app
    other_frame = _publish(runtime_root, "other")
    monkeypatch.setattr(state, "current_meeting", SimpleNamespace(meeting_id="m1"))
    with _client(app) as client:
        resp = client.get(f"/api/admin/lens/frame/{other_frame}")
    assert resp.status_code == 404


def test_current_inactive_when_no_meeting(app, monkeypatch):
    monkeypatch.setattr(state, "current_meeting", None)
    with _client(app) as client:
        resp = client.get("/api/admin/lens/current")
    assert resp.status_code == 200
    assert resp.json()["active"] is False
