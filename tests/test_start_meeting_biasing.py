"""Phase 1 of the JA↔EN translation-quality plan:
POST /api/meeting/start accepts optional ``glossary`` + ``attendees``
in the body so a caller (notably the L-mode replay verb) can prime
the per-meeting biasing sidecars at meeting-create time. These tests
pin the persistence semantics without touching the live audio/health
path - see test_start_meeting_audio_config.py for the audio-config
side of the same handler.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest


@pytest.fixture(autouse=True)
def stub_health(monkeypatch):
    """The biasing branch lives after the health gate but well before
    the audio_writer / asr_backend setup - stub health + preflight so
    we exercise the persistence code without spinning up backends."""
    from meeting_scribe.routes import meeting_lifecycle
    from meeting_scribe.server_support import backend_health

    async def fake_health(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {"asr": {"ready": True}, "translate": {"ready": True}}

    async def fake_preflight() -> None:
        return None

    monkeypatch.setattr(backend_health, "_deep_backend_health", fake_health)
    monkeypatch.setattr(meeting_lifecycle, "_meeting_start_preflight", fake_preflight)


@pytest.fixture(autouse=True)
def privacy_off(monkeypatch):
    """These tests pin the DURABLE glossary/attendee sidecar-persistence
    path. Privacy Mode now defaults ON (ephemeral → nothing persisted), so
    force it off here. The ephemeral path is covered in
    test_privacy_mode_enforcement.py."""
    from meeting_scribe.server_support import settings_store

    monkeypatch.setattr(settings_store, "_effective_privacy_mode", lambda: False)


@pytest.fixture
def storage_at(tmp_path, monkeypatch):
    """Real MeetingStorage rooted in tmp_path, pushed into runtime.state
    so the start handler's `state.storage.write_meeting_glossary(...)`
    calls land on disk."""
    from meeting_scribe.config import ServerConfig
    from meeting_scribe.runtime import state
    from meeting_scribe.storage import MeetingStorage

    cfg = ServerConfig()
    s = MeetingStorage(cfg)
    s._meetings_dir = tmp_path / "meetings"
    s._meetings_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(state, "storage", s, raising=False)
    return s, tmp_path


@pytest.fixture(autouse=True)
def restore_state():
    from meeting_scribe.runtime import state

    saved = state.current_meeting
    yield
    state.current_meeting = saved


async def _call_start(body: dict[str, Any]) -> Any:
    """Invoke _start_meeting_locked directly with a stubbed request."""
    from meeting_scribe.routes import meeting_lifecycle

    class _Request:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        async def json(self) -> dict[str, Any]:
            return self._payload

    return await meeting_lifecycle._start_meeting_locked(_Request(body))


def _last_created_meeting_id(meetings_dir: Path) -> str:
    """Find the meeting_id the handler created - the only dir under
    meetings/ post-call."""
    candidates = [p for p in meetings_dir.iterdir() if p.is_dir()]
    assert len(candidates) >= 1, "handler did not create a meeting"
    return candidates[0].name


class TestStartBodyGlossary:
    def test_glossary_in_body_persists_sidecar(self, storage_at):
        storage, _tmp_path = storage_at

        async def runner() -> Any:
            try:
                return await _call_start(
                    {
                        "language_pair": ["en", "ja"],
                        "glossary": {"RFI": "RFI", "Dell": "Dell"},
                    }
                )
            except Exception:
                # The handler trips later (no asr_backend / audio_writer
                # in the test rig) - we only care that the biasing
                # branch ran first.
                return None

        asyncio.run(runner())

        meeting_id = _last_created_meeting_id(storage._meetings_dir)
        assert storage.read_meeting_glossary(meeting_id) == {
            "RFI": "RFI",
            "Dell": "Dell",
        }
        # Canonical on-disk shape.
        on_disk = json.loads((storage._meetings_dir / meeting_id / "glossary.json").read_text())
        assert on_disk == {"terms": {"RFI": "RFI", "Dell": "Dell"}}

    def test_no_glossary_in_body_leaves_sidecar_absent(self, storage_at):
        storage, _tmp_path = storage_at

        async def runner() -> Any:
            try:
                return await _call_start({"language_pair": ["en", "ja"]})
            except Exception:
                return None

        asyncio.run(runner())

        meeting_id = _last_created_meeting_id(storage._meetings_dir)
        assert not (storage._meetings_dir / meeting_id / "glossary.json").exists()

    def test_non_dict_glossary_is_ignored(self, storage_at):
        """A typo'd body (glossary: list-of-strings) must not crash
        the handler and must not silently coerce - just skip the
        branch so the meeting can still start."""
        storage, _tmp_path = storage_at

        async def runner() -> Any:
            try:
                return await _call_start(
                    {
                        "language_pair": ["en", "ja"],
                        "glossary": ["RFI", "Dell"],  # wrong shape
                    }
                )
            except Exception:
                return None

        asyncio.run(runner())

        meeting_id = _last_created_meeting_id(storage._meetings_dir)
        assert not (storage._meetings_dir / meeting_id / "glossary.json").exists()


class TestStartBodyAttendees:
    def test_attendees_in_body_persists_sidecar(self, storage_at):
        storage, _tmp_path = storage_at

        async def runner() -> Any:
            try:
                return await _call_start(
                    {
                        "language_pair": ["en", "ja"],
                        "attendees": ["Tanaka", "Nakajima"],
                    }
                )
            except Exception:
                return None

        asyncio.run(runner())

        meeting_id = _last_created_meeting_id(storage._meetings_dir)
        assert storage.read_meeting_attendees(meeting_id) == [
            "Tanaka",
            "Nakajima",
        ]

    def test_non_list_attendees_is_ignored(self, storage_at):
        storage, _tmp_path = storage_at

        async def runner() -> Any:
            try:
                return await _call_start(
                    {
                        "language_pair": ["en", "ja"],
                        "attendees": "Tanaka,Nakajima",  # wrong shape
                    }
                )
            except Exception:
                return None

        asyncio.run(runner())

        meeting_id = _last_created_meeting_id(storage._meetings_dir)
        assert not (storage._meetings_dir / meeting_id / "attendees.json").exists()


class TestStartBodyBoth:
    def test_glossary_and_attendees_both_persist_atomically(self, storage_at):
        storage, _tmp_path = storage_at

        async def runner() -> Any:
            try:
                return await _call_start(
                    {
                        "language_pair": ["en", "ja"],
                        "glossary": {"RFI": "RFI"},
                        "attendees": ["Tanaka"],
                    }
                )
            except Exception:
                return None

        asyncio.run(runner())

        meeting_id = _last_created_meeting_id(storage._meetings_dir)
        assert storage.read_meeting_glossary(meeting_id) == {"RFI": "RFI"}
        assert storage.read_meeting_attendees(meeting_id) == ["Tanaka"]
        # No leftover .tmp files - atomic writes completed cleanly.
        for name in ("glossary.json.tmp", "attendees.json.tmp"):
            assert not (storage._meetings_dir / meeting_id / name).exists()
