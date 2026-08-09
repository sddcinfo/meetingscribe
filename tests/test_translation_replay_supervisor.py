"""Live replay of FAILED translations: the recovery-side supervisor.

Drives ``translation_replay_supervisor`` directly (per-meeting replay,
dead-lettering, privacy mode, restart durability, shared idempotency with the
finalize-time replay, and the wedge escalation) with mocked backends + storage.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from meeting_scribe.config import ServerConfig
from meeting_scribe.models import MeetingMeta, TranscriptEvent
from meeting_scribe.runtime import state as runtime_state
from meeting_scribe.runtime import translation_replay_supervisor as sup
from meeting_scribe.runtime.metrics import Metrics
from meeting_scribe.storage import MeetingStorage
from meeting_scribe.translation import failed_backlog
from meeting_scribe.util.atomic_io import atomic_append_jsonl, read_jsonl


@pytest.fixture
def wired(tmp_path, monkeypatch):
    failed_backlog._reset_for_tests()
    sup._reset_for_tests()
    cfg = ServerConfig()
    monkeypatch.setattr(cfg, "meetings_dir", tmp_path, raising=False)
    storage = MeetingStorage(cfg)
    storage._meetings_dir = tmp_path
    monkeypatch.setattr(runtime_state, "config", cfg)
    monkeypatch.setattr(runtime_state, "storage", storage)
    monkeypatch.setattr(runtime_state, "metrics", Metrics())
    monkeypatch.setattr(runtime_state, "furigana_backend", None)
    monkeypatch.setattr(runtime_state, "translation_queue", None)
    monkeypatch.setattr(runtime_state, "translate_backend", None)
    monkeypatch.setattr(runtime_state, "current_meeting", None)
    # Never actually generate a summary or hit the broadcast fan-out.
    monkeypatch.setattr(sup, "_regenerate_finalize_artifacts", AsyncMock())
    monkeypatch.setattr(sup, "_broadcast", AsyncMock())
    yield tmp_path
    failed_backlog._reset_for_tests()
    sup._reset_for_tests()


def _write_failed(mdir, seg, *, target="ja", source_text="meeting", source_lang="en", attempt=0):
    mdir.mkdir(parents=True, exist_ok=True)
    atomic_append_jsonl(
        mdir / "failed_translations.jsonl",
        {
            "meeting_id": mdir.name,
            "segment_id": seg,
            "target_lang": target,
            "source_text": source_text,
            "source_lang": source_lang,
            "is_baseline": True,
            "kind": "backend_error",
            "failed_at": 0.0,
            "attempt_count": attempt,
        },
    )


def _write_journal_done(mdir, seg, *, target="ja", text="既訳"):
    mdir.mkdir(parents=True, exist_ok=True)
    with (mdir / "journal.jsonl").open("a", encoding="utf-8") as f:
        f.write(
            json.dumps(
                {
                    "segment_id": seg,
                    "is_final": True,
                    "language": "en",
                    "text": "meeting",
                    "translation": {
                        "text": text,
                        "source_language": "en",
                        "target_language": target,
                    },
                }
            )
            + "\n"
        )


def _backend(*, return_value=None, side_effect=None):
    b = MagicMock()
    b.translate = AsyncMock(return_value=return_value, side_effect=side_effect)
    return b


@pytest.mark.asyncio
async def test_recovery_replays_once(wired, monkeypatch):
    mid, mdir = "mtg-a", wired / "mtg-a"
    _write_failed(mdir, "todo-1")
    backend = _backend(return_value="会議")
    monkeypatch.setattr(runtime_state, "translate_backend", backend)

    await sup._replay_meeting_failures(mid)

    assert backend.translate.call_count == 1
    assert runtime_state.metrics.translations_replayed == 1
    assert not (mdir / "failed_translations.jsonl").exists()  # drained + deleted
    done = [e for e in read_jsonl(mdir / "journal.jsonl") if e.get("segment_id") == "todo-1"]
    assert len(done) == 1
    assert done[0]["translation"]["text"] == "会議"
    assert done[0]["translation"]["status"] == "done"


@pytest.mark.asyncio
async def test_already_journaled_skips_backend(wired, monkeypatch):
    mid, mdir = "mtg-skip", wired / "mtg-skip"
    _write_journal_done(mdir, "todo-1")
    _write_failed(mdir, "todo-1")
    backend = _backend(return_value="会議")
    monkeypatch.setattr(runtime_state, "translate_backend", backend)

    await sup._replay_meeting_failures(mid)

    assert backend.translate.call_count == 0  # journal already had it
    assert not (mdir / "failed_translations.jsonl").exists()  # record dropped


@pytest.mark.asyncio
async def test_broadcast_only_when_meeting_live(wired, monkeypatch):
    mid, mdir = "mtg-live", wired / "mtg-live"
    _write_failed(mdir, "todo-1")
    monkeypatch.setattr(runtime_state, "translate_backend", _backend(return_value="会議"))
    monkeypatch.setattr(runtime_state, "current_meeting", MeetingMeta(meeting_id=mid))

    await sup._replay_meeting_failures(mid)

    assert sup._broadcast.await_count == 1
    broadcast_event = sup._broadcast.await_args.args[0]
    assert broadcast_event.translation.status.value == "done"
    # Live meeting regenerates its own artifacts at finalize, not here.
    assert sup._regenerate_finalize_artifacts.await_count == 0


@pytest.mark.asyncio
async def test_meeting_ended_appends_no_broadcast_regen_once(wired, monkeypatch):
    mid, mdir = "mtg-ended", wired / "mtg-ended"
    _write_failed(mdir, "todo-1")
    monkeypatch.setattr(runtime_state, "translate_backend", _backend(return_value="会議"))

    await sup._replay_meeting_failures(mid)

    assert sup._broadcast.await_count == 0  # meeting is not live
    assert sup._regenerate_finalize_artifacts.await_count == 1
    assert any(e.get("segment_id") == "todo-1" for e in read_jsonl(mdir / "journal.jsonl"))


@pytest.mark.asyncio
async def test_attempt_ceiling_dead_letters(wired, monkeypatch):
    mid, mdir = "mtg-dead", wired / "mtg-dead"
    _write_failed(mdir, "doomed-1", attempt=4)
    failed_backlog.scan_disk_for_outstanding(wired)
    assert mid in failed_backlog.outstanding_meeting_ids()
    monkeypatch.setattr(
        runtime_state, "translate_backend", _backend(side_effect=httpx.ConnectError("down"))
    )

    await sup._replay_meeting_failures(mid)

    dead = read_jsonl(mdir / "failed_translations.dead.jsonl")
    assert len(dead) == 1
    assert dead[0]["attempt_count"] == 5
    assert not (mdir / "failed_translations.jsonl").exists()
    assert mid not in failed_backlog.outstanding_meeting_ids()  # registry cleared
    assert runtime_state.metrics.translations_replay_exhausted == 1


@pytest.mark.asyncio
async def test_wrong_script_output_increments_and_retains(wired, monkeypatch):
    mid, mdir = "mtg-ws", wired / "mtg-ws"
    _write_failed(mdir, "todo-1", target="ja")
    backend = _backend(return_value="hello")  # latin output for a ja target
    monkeypatch.setattr(runtime_state, "translate_backend", backend)

    await sup._replay_meeting_failures(mid)

    assert backend.translate.call_count == 1
    assert runtime_state.metrics.translations_replayed == 0
    recs = read_jsonl(mdir / "failed_translations.jsonl")
    assert len(recs) == 1
    assert recs[0]["attempt_count"] == 1  # retained for a later cycle


@pytest.mark.asyncio
async def test_duplicate_records_last_wins_one_call(wired, monkeypatch):
    mid, mdir = "mtg-dup", wired / "mtg-dup"
    _write_failed(mdir, "todo-1", source_text="v1")
    _write_failed(mdir, "todo-1", source_text="v2")  # newer revision
    backend = _backend(return_value="会議")
    monkeypatch.setattr(runtime_state, "translate_backend", backend)

    await sup._replay_meeting_failures(mid)

    assert backend.translate.call_count == 1
    assert backend.translate.call_args.args[0] == "v2"


@pytest.mark.asyncio
async def test_privacy_mode_replays_in_memory(wired, monkeypatch):
    from meeting_scribe.runtime import ephemeral

    mid = "mtg-priv"
    ephemeral.mark_ephemeral(mid)
    try:
        ev = TranscriptEvent(segment_id="todo-1", text="テスト", language="ja", is_final=True)
        await failed_backlog.record_retryable_failure(
            meeting_id=mid, event=ev, target_lang="en", kind="backend_error", is_baseline=True
        )
        monkeypatch.setattr(runtime_state, "current_meeting", MeetingMeta(meeting_id=mid))
        monkeypatch.setattr(runtime_state, "translate_backend", _backend(return_value="test"))

        await sup._replay_meeting_failures(mid)

        # Replay landed in the in-memory ephemeral buffer + broadcast, never disk.
        assert sup._broadcast.await_count == 1
        events = ephemeral.get_ephemeral_events(mid)
        assert any(e.get("segment_id") == "todo-1" and e.get("translation") for e in events)
        assert not (ephemeral.scratch_root() / mid / "failed_translations.jsonl").exists()
        assert not (ephemeral.scratch_root() / mid / "journal.jsonl").exists()
        assert not (wired / mid).exists()
    finally:
        ephemeral.wipe_meeting(mid)


@pytest.mark.asyncio
async def test_restart_durability_startup_scan_replays(wired, monkeypatch):
    mid, mdir = "mtg-restart", wired / "mtg-restart"
    _write_failed(mdir, "todo-1")
    backend = _backend(return_value="会議")
    monkeypatch.setattr(runtime_state, "translate_backend", backend)
    # The failed file exists but NO event was fired: the loop's startup disk
    # scan must arm the event and replay it.
    monkeypatch.setattr(sup, "_wait_until_translate_healthy", AsyncMock(return_value=True))
    monkeypatch.setattr(sup, "POST_RECOVERY_GRACE_S", 0.0)

    task = asyncio.create_task(sup.translation_replay_loop())
    for _ in range(300):
        if not (mdir / "failed_translations.jsonl").exists():
            break
        await asyncio.sleep(0.01)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    assert backend.translate.call_count == 1
    assert any(e.get("segment_id") == "todo-1" for e in read_jsonl(mdir / "journal.jsonl"))


@pytest.mark.asyncio
async def test_shared_idempotency_with_finalize_replay(wired, monkeypatch):
    from meeting_scribe.runtime import translation_recovery as tr

    mid, mdir = "mtg-shared", wired / "mtg-shared"
    mdir.mkdir(parents=True, exist_ok=True)
    (mdir / "journal.jsonl").write_text("")
    # Same (segment, target) staged in BOTH the failed file and the pending file.
    _write_failed(mdir, "seg-1", target="en", source_text="テスト", source_lang="ja")
    atomic_append_jsonl(
        mdir / "pending_translations.jsonl",
        {
            "meeting_id": mid,
            "segment_id": "seg-1",
            "target_lang": "en",
            "source_text": "テスト",
            "source_lang": "ja",
            "is_baseline": True,
            "queued_at": 0,
            "attempt_count": 0,
        },
    )

    calls = {"n": 0}

    async def _slow(text, **kwargs):
        calls["n"] += 1
        await asyncio.sleep(0.15)
        return "test"

    backend = MagicMock()
    backend.translate = AsyncMock(side_effect=_slow)
    queue = MagicMock()
    queue._backend = backend
    queue._active_meeting_id = None
    monkeypatch.setattr(runtime_state, "translation_queue", queue)
    monkeypatch.setattr(runtime_state, "translate_backend", backend)
    monkeypatch.setattr(tr, "_regenerate_finalize_artifacts", AsyncMock())

    await asyncio.gather(
        sup._replay_meeting_failures(mid),
        tr._replay_one_meeting(mdir),
    )

    # The shared per-key claim + in-lock journal re-check make it exactly once.
    assert calls["n"] == 1
    done = [
        e
        for e in read_jsonl(mdir / "journal.jsonl")
        if e.get("segment_id") == "seg-1" and e.get("translation")
    ]
    assert len(done) == 1


@pytest.mark.asyncio
async def test_mid_replay_arrival_survives_commit(wired, monkeypatch):
    """A failure recorded DURING a replay cycle must not be clobbered by the
    end-of-cycle commit: consumed keys are dropped, the mid-cycle arrival stays
    outstanding, and the next cycle replays it."""
    mid, mdir = "mtg-race", wired / "mtg-race"
    _write_failed(mdir, "seg-old")
    failed_backlog.scan_disk_for_outstanding(wired)

    async def _slow_then_record(text, **kwargs):
        # While seg-old's replay is in flight, a live worker records a NEW
        # failure for a different (seg, target).
        ev = TranscriptEvent(segment_id="seg-new", text="fresh", language="en", is_final=True)
        await failed_backlog.record_retryable_failure(
            meeting_id=mid, event=ev, target_lang="ja", kind="backend_error", is_baseline=True
        )
        return "会議"

    backend = MagicMock()
    backend.translate = AsyncMock(side_effect=_slow_then_record)
    monkeypatch.setattr(runtime_state, "translate_backend", backend)

    await sup._replay_meeting_failures(mid)

    # Consumed key gone, mid-cycle arrival kept, meeting still outstanding.
    recs = read_jsonl(mdir / "failed_translations.jsonl")
    assert [(r["segment_id"], r["target_lang"]) for r in recs] == [("seg-new", "ja")]
    assert mid in failed_backlog.outstanding_meeting_ids()

    # A second cycle replays the arrival and fully drains the store.
    backend.translate = AsyncMock(return_value="会議")
    await sup._replay_meeting_failures(mid)

    assert not (mdir / "failed_translations.jsonl").exists()
    assert mid not in failed_backlog.outstanding_meeting_ids()
    journal_segs = {
        e.get("segment_id") for e in read_jsonl(mdir / "journal.jsonl") if e.get("translation")
    }
    assert journal_segs == {"seg-old", "seg-new"}


@pytest.mark.asyncio
async def test_wedge_restart_once_then_cooldown(wired, monkeypatch):
    sup._reset_for_tests()
    restart = MagicMock()
    monkeypatch.setattr(sup, "_kubectl_rollout_restart", restart)
    monkeypatch.delenv("SCRIBE_DEV_NO_BACKEND_RECOVERY", raising=False)

    assert await sup._wedge_restart_autosre() is True
    assert restart.call_count == 1
    # A second attempt inside the cooldown window is suppressed.
    assert await sup._wedge_restart_autosre() is False
    assert restart.call_count == 1


@pytest.mark.asyncio
async def test_wedge_restart_suppressed_on_dev(wired, monkeypatch):
    sup._reset_for_tests()
    restart = MagicMock()
    monkeypatch.setattr(sup, "_kubectl_rollout_restart", restart)
    monkeypatch.setenv("SCRIBE_DEV_NO_BACKEND_RECOVERY", "1")

    assert await sup._wedge_restart_autosre() is False
    assert restart.call_count == 0
