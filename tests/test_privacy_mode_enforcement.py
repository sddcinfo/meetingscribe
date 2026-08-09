"""Privacy Mode (ephemeral meetings) enforcement.

Asserts the categorical guarantee at the boundary where it lives:

* the shared ephemeral resolver (mark/redirect/wipe),
* the storage layer (ephemeral meetings land in scratch, never the durable
  tree; raw audio + the transcript journal are never written anywhere),
* the default-ON setting, and
* the outcome-aware button-press record the kiosk toast renders from.

These exercise every meeting-tree writer through one chokepoint, so the
proof doesn't depend on having enumerated every call site.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from meeting_scribe.models import MeetingMeta
from meeting_scribe.storage import MeetingStorage, NoOpAudioWriter

_REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def _scratch(tmp_path, monkeypatch):
    """Point the system temp dir (and thus the ephemeral scratch root) at
    an isolated tmp tree, and ensure the registry starts/ends clean."""
    from meeting_scribe.runtime import ephemeral

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    ephemeral.wipe_all_scratch()
    yield ephemeral
    ephemeral.wipe_all_scratch()


@pytest.fixture
def storage(tmp_path):
    from meeting_scribe.config import ServerConfig

    meetings_dir = tmp_path / "meetings"
    meetings_dir.mkdir()
    s = MeetingStorage(ServerConfig())
    s._meetings_dir = meetings_dir
    return s


def _event(seg_id: str = "s0", text: str = "hello"):
    from meeting_scribe.models import SpeakerAttribution, TranscriptEvent

    return TranscriptEvent(
        segment_id=seg_id,
        text=text,
        language="en",
        is_final=True,
        start_ms=0,
        end_ms=1000,
        speakers=[SpeakerAttribution(cluster_id=1, source="test")],
    )


# ── Resolver ────────────────────────────────────────────────────────────


def test_meeting_root_redirects_only_for_ephemeral(_scratch):
    durable = Path("/var/lib/meetings")
    assert _scratch.meeting_root("m1", durable) == durable / "m1"
    _scratch.mark_ephemeral("m1")
    assert _scratch.meeting_root("m1", durable) == _scratch.scratch_root() / "m1"
    assert _scratch.is_ephemeral("m1") is True
    _scratch.unmark_ephemeral("m1")
    assert _scratch.meeting_root("m1", durable) == durable / "m1"


@pytest.mark.parametrize(
    "bad_id",
    ["..", ".", "../etc", "a/../b", "a/b", "/etc/passwd", "x\\y", "x\x00y", ""],
)
def test_meeting_root_rejects_traversal_ids(_scratch, bad_id):
    """meeting_root is the single chokepoint for meeting-tree path resolution;
    Starlette decodes %2F in a route param AFTER matching, so a crafted id must
    never join out of the tree. It rejects anything that is not one benign
    segment (the slide file routes turn the rejection into a 404)."""
    durable = Path("/var/lib/meetings")
    with pytest.raises(ValueError):
        _scratch.meeting_root(bad_id, durable)


def test_safe_meeting_dir_rejects_dot_and_traversal(tmp_path, monkeypatch):
    """The critical pre-existing hole: `_safe_meeting_dir(".")` resolved to the
    meetings ROOT, so DELETE /api/meetings/. could have wiped every meeting. It
    must return None for ".", "..", NUL, empty, and any separator (never the
    root, never a 500), while a normal id still resolves under the root."""
    from meeting_scribe.runtime import state
    from meeting_scribe.server_support import safe_paths

    class _Stub:
        _meetings_dir = tmp_path / "meetings"

    monkeypatch.setattr(state, "storage", _Stub(), raising=False)
    root = (tmp_path / "meetings").resolve()
    for bad in (".", "..", "", "a/b", "/etc/passwd", "x\x00y", "a\\b"):
        assert safe_paths._safe_meeting_dir(bad) is None, bad
    ok = safe_paths._safe_meeting_dir("meeting-123")
    assert ok is not None and ok.parent == root


def test_slide_getters_404_on_traversal_id(tmp_path, monkeypatch):
    """The slide file routes funnel every path lookup through
    get_meeting_deck_id; a traversal id must yield None (-> 404), never a path
    escape or a 500, including an id whose join would resolve onto a real
    symlink target outside the meetings tree."""
    from meeting_scribe.slides.job import SlideJobRunner

    async def _noop_translate(*_a, **_k):
        return None

    async def _noop_broadcast(*_a, **_k):
        return None

    runner = SlideJobRunner(
        meetings_dir=tmp_path / "meetings",
        translate_fn=_noop_translate,
        broadcast_fn=_noop_broadcast,
    )
    # A symlink escape: even if an attacker plants one, the id is rejected before
    # any path is built, so the getters never follow it.
    (tmp_path / "secret").mkdir()
    for bad in ("..", "a/../../secret", "/etc", "x/y"):
        assert runner.get_meeting_deck_id(bad) is None
        assert runner.get_original_pdf_path(bad) is None
        assert runner.get_source_pptx_path(bad) is None
        assert runner.get_translated_pdf_path(bad) is None
        assert runner.get_slide_image_path(bad, 0) is None


def test_wipe_meeting_removes_scratch_and_unmarks(_scratch):
    _scratch.mark_ephemeral("m2")
    d = _scratch.scratch_root() / "m2"
    d.mkdir(parents=True)
    (d / "leak.txt").write_text("secret")
    _scratch.wipe_meeting("m2")
    assert not d.exists()
    assert _scratch.is_ephemeral("m2") is False


# ── Storage enforcement ───────────────────────────────────────────────────


def test_durable_meeting_writes_to_durable_tree(_scratch, storage):
    meta = storage.create_meeting(MeetingMeta())
    mid = meta.meeting_id
    assert (storage._meetings_dir / mid / "meta.json").exists()
    storage.append_event(mid, _event())
    assert (storage._meetings_dir / mid / "journal.jsonl").exists()
    assert storage.read_journal_raw(mid)  # non-empty


def test_ephemeral_meeting_leaves_durable_tree_empty(_scratch, storage):
    meta = MeetingMeta()
    mid = meta.meeting_id
    _scratch.mark_ephemeral(mid)
    storage.create_meeting(meta)

    # Dir lands in scratch, NOT the durable tree.
    assert not (storage._meetings_dir / mid).exists()
    assert list(storage._meetings_dir.iterdir()) == []  # absent from listing
    assert (_scratch.scratch_root() / mid).exists()


def test_ephemeral_audio_and_journal_never_written_anywhere(_scratch, storage):
    meta = MeetingMeta()
    mid = meta.meeting_id
    _scratch.mark_ephemeral(mid)
    storage.create_meeting(meta)

    # Audio writer is a drop-all no-op.
    assert isinstance(storage.open_audio_writer(mid), NoOpAudioWriter)

    # Journal append is a no-op - no journal.jsonl in scratch OR durable.
    storage.append_event(mid, _event("s1", "private words"))
    storage.flush_journal(mid)
    assert not (storage._meetings_dir / mid / "journal.jsonl").exists()
    assert not (_scratch.scratch_root() / mid / "journal.jsonl").exists()
    assert storage.read_journal_raw(mid) == []


def test_wipe_clears_ephemeral_scratch(_scratch, storage):
    meta = MeetingMeta()
    mid = meta.meeting_id
    _scratch.mark_ephemeral(mid)
    storage.create_meeting(meta)
    assert (_scratch.scratch_root() / mid).exists()
    _scratch.wipe_meeting(mid)
    assert not (_scratch.scratch_root() / mid).exists()
    # And nothing leaked into the durable tree at any point.
    assert list(storage._meetings_dir.iterdir()) == []


# ── Default-ON setting ────────────────────────────────────────────────────


def test_privacy_mode_defaults_on(monkeypatch, tmp_path):
    from meeting_scribe.server_support import settings_store

    # No persisted override → default must be ON.
    monkeypatch.setattr(settings_store, "_load_settings_override", lambda: {})
    assert settings_store._effective_privacy_mode() is True
    # Explicit opt-out is honored.
    monkeypatch.setattr(settings_store, "_load_settings_override", lambda: {"privacy_mode": False})
    assert settings_store._effective_privacy_mode() is False


# ── Outcome-aware press record (drives the kiosk toast) ───────────────────


def test_record_press_carries_action_outcome():
    from meeting_scribe.speakerphone import api as sp_api

    sp_api.record_press("413c:8223", "teams", "short", action="meeting_record_toggle", status="ok")
    payload = sp_api.build_state_payload()
    lp = payload["last_press"]
    assert lp["action"] == "meeting_record_toggle"
    assert lp["status"] == "ok"

    sp_api.record_press(
        "413c:8223",
        "phone",
        "long",
        action="interpretation_toggle",
        status="rejected",
        reason="audio-route conflict",
    )
    lp = sp_api.build_state_payload()["last_press"]
    assert lp["status"] == "rejected"
    assert lp["reason"] == "audio-route conflict"


# ── Static guard: no meeting-tree path bypasses the resolver ──────────────


def test_no_meeting_root_bypass_in_src():
    result = subprocess.run(
        [sys.executable, "scripts/check_ephemeral_resolver.py"],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
