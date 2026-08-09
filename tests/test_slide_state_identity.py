"""Meeting-keyed slide state: identity, per-meeting version, and bootstrap.

Deck id + cursor + deck metadata + a monotonic ``slide_state_version`` are one
per-meeting unit, so a past-meeting deck review can never move, re-bound, or
re-version the LIVE meeting's slide state. These tests pin:

* reviewing a past meeting's deck leaves the live meeting's cursor/bounds/version
  untouched, and advancing the live meeting validates against the LIVE deck;
* ``slide_change`` / ``slide_deck_changed`` carry meeting_id + deck_id +
  slide_state_version (+ current_slide_index on deck-changed, reset to 0);
* the version strictly increases on each deck/cursor mutation and is per-meeting;
* the ``meeting_meta`` bootstrap snapshot seeds the live meeting's deck + index +
  version, tolerating no live meeting and slides-disabled cleanly;
* restart recovery: the on-disk deck pointer survives, the in-memory cursor is 0.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from fastapi import FastAPI
from starlette.testclient import TestClient

from meeting_scribe.routes import slides as slides_module
from meeting_scribe.runtime import state
from meeting_scribe.slides.job import SlideJobRunner
from meeting_scribe.terminal.auth import COOKIE_NAME, CookieSigner
from meeting_scribe.ws.view_broadcast import router as view_router


async def _noop_translate(*_a, **_k):
    return None


async def _noop_broadcast(_payload):
    return None


def _activate_live(runner: SlideJobRunner, meeting_id: str, deck_id: str, total: int) -> int:
    """Mimic the pipeline's activation: write the on-disk pointer and seed the
    meeting's in-memory state (+ bump version). Returns the new version."""
    runner._write_active_deck_id(meeting_id, deck_id)
    return runner._activate_state(meeting_id, deck_id, {"total_slides": total})


# ── Isolation: past-meeting review never touches the live meeting ──────────────


async def test_past_deck_review_isolated_from_live(tmp_path) -> None:
    events: list[dict] = []

    async def cap(payload: dict) -> None:
        events.append(payload)

    runner = SlideJobRunner(tmp_path, _noop_translate, cap)

    assert _activate_live(runner, "mtg-live", "deck-live", 5) == 1
    ok, ver = runner.advance_slide("mtg-live", 3)
    assert (ok, ver) == (True, 2)

    # Review a PAST meeting's (smaller) deck through the real activation path.
    await runner._activate_existing_deck("mtg-past", "deck-past", {"total_slides": 2})

    # Live meeting's deck / cursor / bounds / version are all unchanged.
    live = runner.get_slide_state("mtg-live")
    assert live == {"deck_id": "deck-live", "current_slide_index": 3, "slide_state_version": 2}
    assert runner.total_slides_for("mtg-live") == 5

    # Advancing the LIVE meeting validates against the LIVE deck (5), not the
    # past deck (2): index 4 is valid, and would be rejected if bounds leaked.
    ok, ver = runner.advance_slide("mtg-live", 4)
    assert (ok, ver) == (True, 3)

    # The past meeting keeps its own smaller bounds.
    assert runner.total_slides_for("mtg-past") == 2
    assert runner.advance_slide("mtg-past", 3) == (False, 1)


# ── Event identity: slide_change + slide_deck_changed ─────────────────────────


def test_set_current_slide_broadcasts_live_identity(tmp_path, monkeypatch) -> None:
    runner = SlideJobRunner(tmp_path, _noop_translate, _noop_broadcast)
    _activate_live(runner, "mtg-live", "deck-live", 5)
    # A concurrent past-deck review must not clobber the live bounds/cursor.
    runner._write_active_deck_id("mtg-past", "deck-past")
    runner._activate_state("mtg-past", "deck-past", {"total_slides": 2})

    captured: list[dict] = []

    async def cap(payload: dict) -> None:
        captured.append(payload)

    monkeypatch.setattr(slides_module, "_broadcast_json", cap)
    monkeypatch.setattr(slides_module, "_require_admin_or_raise", lambda _r: None)
    monkeypatch.setattr(state, "slide_job_runner", runner, raising=False)

    app = FastAPI()
    app.include_router(slides_module.router)
    with TestClient(app) as client:
        resp = client.put("/api/meetings/mtg-live/slides/current", json={"index": 4})

    assert resp.status_code == 200
    assert len(captured) == 1
    ev = captured[0]
    assert ev["type"] == "slide_change"
    assert ev["meeting_id"] == "mtg-live"
    assert ev["deck_id"] == "deck-live"
    assert ev["slide_index"] == 4
    # v1 (activate) + v2 (this advance). Past-deck activation did not bump it.
    assert ev["slide_state_version"] == 2


def test_set_current_slide_rejects_out_of_range(tmp_path, monkeypatch) -> None:
    runner = SlideJobRunner(tmp_path, _noop_translate, _noop_broadcast)
    _activate_live(runner, "mtg-live", "deck-live", 5)

    captured: list[dict] = []

    async def cap(payload: dict) -> None:
        captured.append(payload)

    monkeypatch.setattr(slides_module, "_broadcast_json", cap)
    monkeypatch.setattr(slides_module, "_require_admin_or_raise", lambda _r: None)
    monkeypatch.setattr(state, "slide_job_runner", runner, raising=False)

    app = FastAPI()
    app.include_router(slides_module.router)
    with TestClient(app) as client:
        resp = client.put("/api/meetings/mtg-live/slides/current", json={"index": 5})

    assert resp.status_code == 422
    assert captured == []  # a rejected cursor move broadcasts nothing


async def test_deck_changed_carries_identity_and_reset_cursor(tmp_path) -> None:
    events: list[dict] = []

    async def cap(payload: dict) -> None:
        events.append(payload)

    runner = SlideJobRunner(tmp_path, _noop_translate, cap)
    await runner._activate_existing_deck("mtg-live", "deck-live", {"total_slides": 7})

    changed = [e for e in events if e["type"] == "slide_deck_changed"]
    assert changed
    ev = changed[0]
    assert ev["meeting_id"] == "mtg-live"
    assert ev["deck_id"] == "deck-live"
    assert ev["current_slide_index"] == 0  # deck activation resets the cursor
    assert ev["slide_state_version"] == 1
    assert ev["total_slides"] == 7


# ── Version: strictly increasing + per-meeting ────────────────────────────────


def test_version_strictly_increases_per_meeting(tmp_path) -> None:
    runner = SlideJobRunner(tmp_path, _noop_translate, _noop_broadcast)

    assert _activate_live(runner, "mtg-a", "deck-a", 4) == 1
    assert runner.advance_slide("mtg-a", 1)[1] == 2
    assert runner.advance_slide("mtg-a", 2)[1] == 3

    # A second meeting has its OWN counter starting at 1.
    assert _activate_live(runner, "mtg-b", "deck-b", 4) == 1
    assert runner.advance_slide("mtg-b", 1)[1] == 2

    # Meeting A is untouched by meeting B's mutations.
    assert runner.get_slide_state("mtg-a")["slide_state_version"] == 3
    assert runner.get_slide_state("mtg-b")["slide_state_version"] == 2


# ── Bootstrap: the per-connection meeting_meta snapshot ────────────────────────


def _view_meta_frame(monkeypatch, *, live_meeting, runner) -> dict:
    """Connect an admin view WS and return the meeting_meta snapshot frame."""
    signer = CookieSigner(secret=b"a" * 32)
    monkeypatch.setattr(state, "_terminal_cookie_signer", signer, raising=False)
    monkeypatch.setattr(state, "_kiosk_cookie_signer", None, raising=False)
    monkeypatch.setattr(state, "current_meeting", live_meeting, raising=False)
    monkeypatch.setattr(state, "slide_job_runner", runner, raising=False)
    monkeypatch.setattr(
        state,
        "storage",
        SimpleNamespace(read_journal_raw=lambda _mid, max_lines=5000: []),
        raising=False,
    )
    app = FastAPI()
    app.include_router(view_router)
    header = {"cookie": f"{COOKIE_NAME}={signer.issue()}"}
    with (
        TestClient(app, base_url="http://test") as client,
        client.websocket_connect("/api/ws/view", headers=header) as ws,
    ):
        return json.loads(ws.receive_text())


def test_snapshot_seeds_live_slide_state(tmp_path, monkeypatch) -> None:
    runner = SlideJobRunner(tmp_path, _noop_translate, _noop_broadcast)
    _activate_live(runner, "mtg-live", "deck-live", 6)
    runner.advance_slide("mtg-live", 2)

    meeting = SimpleNamespace(meeting_id="mtg-live", language_pair=["ja", "en"])
    meta = _view_meta_frame(monkeypatch, live_meeting=meeting, runner=runner)

    assert meta["type"] == "meeting_meta"
    assert meta["meeting_id"] == "mtg-live"
    assert meta["deck_id"] == "deck-live"
    assert meta["current_slide_index"] == 2
    assert meta["slide_state_version"] == 2


def test_snapshot_tolerates_no_live_meeting(monkeypatch) -> None:
    meta = _view_meta_frame(monkeypatch, live_meeting=None, runner=None)
    assert meta["meeting_id"] is None
    assert "slide_state_version" not in meta
    assert "deck_id" not in meta


def test_snapshot_tolerates_slides_disabled(monkeypatch) -> None:
    meeting = SimpleNamespace(meeting_id="mtg-live", language_pair=["ja", "en"])
    meta = _view_meta_frame(monkeypatch, live_meeting=meeting, runner=None)
    assert meta["meeting_id"] == "mtg-live"
    assert "slide_state_version" not in meta
    assert "deck_id" not in meta


# ── Restart recovery: disk pointer survives, in-memory cursor resets ──────────


def test_restart_recovery_reads_deck_from_disk(tmp_path) -> None:
    runner = SlideJobRunner(tmp_path, _noop_translate, _noop_broadcast)
    _activate_live(runner, "mtg-live", "deck-live", 6)
    runner.advance_slide("mtg-live", 4)

    # Simulate a server restart: in-memory state is gone, the on-disk
    # active_deck_id file remains.
    runner._meeting_states.clear()

    snap = runner.get_slide_state("mtg-live")
    assert snap["deck_id"] == "deck-live"  # survived on disk
    assert snap["current_slide_index"] == 0  # cursor was in-memory only
    assert snap["slide_state_version"] == 0
