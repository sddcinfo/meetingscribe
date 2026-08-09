"""Speaker notes are operator-only.

Notes are embedded in both the notes JSON (``/slides/notes``) and the source
``.pptx`` (``/slides/source.pptx``), so BOTH are admin-gated the same way the
sibling terminal-log route is. The rendered slide artifacts (original PDF, PNGs,
metadata) carry no notes and stay guest-viewable so an audience can still follow
the deck.

The gate only bites on a full-auth host, so these tests force
``SCRIBE_AUTH_REQUIRED=1`` and mint a real admin cookie; a signed-in guest
cookie is never an admin cookie, so it must be refused on the notes routes while
still reading the rendered ones.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from meeting_scribe import device_identity
from meeting_scribe.routes.guest_auth import GUEST_COOKIE, _sign_guest_cookie
from meeting_scribe.routes.slides import router as slides_router
from meeting_scribe.runtime import state
from meeting_scribe.slides.job import SlideJobRunner
from meeting_scribe.terminal.auth import COOKIE_NAME, AdminSecretStore, CookieSigner

_SECRET = b"notes-confidential-secret-32byte"


async def _noop_translate(*_a, **_k):
    return None


async def _noop_broadcast(_payload):
    return None


def _seed_deck(runner: SlideJobRunner, meeting_id: str, deck_id: str) -> None:
    """Lay a complete deck on disk: meta, source pptx (notes inside), notes
    JSON, a rendered PDF + PNG, and the active_deck_id pointer."""
    deck_dir = runner._deck_dir(meeting_id, deck_id)
    (deck_dir / "original").mkdir(parents=True, exist_ok=True)
    (deck_dir / "meta.json").write_text(
        json.dumps({"deck_id": deck_id, "total_slides": 3, "stage": "complete"})
    )
    (deck_dir / "source.pptx").write_bytes(b"PK\x03\x04 pptx with SECRET speaker notes")
    (deck_dir / "slide_notes.json").write_text(
        json.dumps({"notes": ["crib one", "", "crib three"], "deck_has_any_notes": True})
    )
    (deck_dir / "original" / "original.pdf").write_bytes(b"%PDF-1.4 rendered")
    (deck_dir / "original" / "slide_001.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    runner._write_active_deck_id(meeting_id, deck_id)


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Full-auth host + a slides router mounted over a real, seeded runner."""
    monkeypatch.setenv("SCRIBE_AUTH_REQUIRED", "1")
    device_identity.auth_required.cache_clear()

    signer = CookieSigner(secret=b"a" * 32)
    monkeypatch.setattr(state, "_terminal_cookie_signer", signer, raising=False)
    monkeypatch.setattr(
        state,
        "admin_secret_store",
        AdminSecretStore(path=Path("/nonexistent"), secret=_SECRET),
        raising=False,
    )

    runner = SlideJobRunner(tmp_path, _noop_translate, _noop_broadcast)
    _seed_deck(runner, "mtg-live", "deck-live")
    monkeypatch.setattr(state, "slide_job_runner", runner, raising=False)
    monkeypatch.setattr(state, "slides_enabled", True, raising=False)

    app = FastAPI()
    app.include_router(slides_router)

    yield app, signer
    device_identity.auth_required.cache_clear()


def _admin_client(app, signer) -> TestClient:
    c = TestClient(app, base_url="https://test")
    c.cookies.set(COOKIE_NAME, signer.issue())
    return c


def _guest_client(app) -> TestClient:
    c = TestClient(app, base_url="https://test")
    c.cookies.set(GUEST_COOKIE, _sign_guest_cookie(_SECRET))
    return c


def test_guest_denied_notes_and_source(env) -> None:
    app, _signer = env
    guest = _guest_client(app)
    assert guest.get("/api/meetings/mtg-live/slides/notes").status_code == 403
    assert guest.get("/api/meetings/mtg-live/slides/source.pptx").status_code == 403


def test_admin_allowed_notes_and_source(env) -> None:
    app, signer = env
    admin = _admin_client(app, signer)

    notes = admin.get("/api/meetings/mtg-live/slides/notes")
    assert notes.status_code == 200
    body = notes.json()
    assert body["notes"] == ["crib one", "", "crib three"]
    assert body["deck_has_any_notes"] is True
    # Identity + version travel with the notes so a consumer keys them correctly.
    assert body["meeting_id"] == "mtg-live"
    assert body["deck_id"] == "deck-live"
    assert body["slide_state_version"] == 0

    src = admin.get("/api/meetings/mtg-live/slides/source.pptx")
    assert src.status_code == 200
    assert "presentationml" in src.headers["content-type"]


def test_rendered_artifacts_stay_guest_viewable(env) -> None:
    """The audience can still follow the deck: rendered PDF, PNG, and metadata
    carry no notes, so they are NOT gated."""
    app, _signer = env
    guest = _guest_client(app)
    assert guest.get("/api/meetings/mtg-live/slides/original.pdf").status_code == 200
    assert guest.get("/api/meetings/mtg-live/slides/0/original").status_code == 200
    meta = guest.get("/api/meetings/mtg-live/slides")
    assert meta.status_code == 200
    assert meta.json()["deck_id"] == "deck-live"
