"""Retryable-failure persistence: the live queue records FAILED translations.

Covers the record side of the "live replay of FAILED translations" feature:
``_translate_one`` must persist a durable, retryable record (with the right
``kind``) BEFORE it emits the FAILED result, and must persist NOTHING for
permanent (source-language-mismatch), cancelled, stale-epoch, or unbound cases.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from meeting_scribe.backends.translate_vllm import SourceLanguageMismatch
from meeting_scribe.config import ServerConfig
from meeting_scribe.models import TranscriptEvent, TranslationStatus
from meeting_scribe.runtime import state as runtime_state
from meeting_scribe.storage import MeetingStorage
from meeting_scribe.translation import failed_backlog
from meeting_scribe.translation.queue import TranslationQueue
from meeting_scribe.translation.queue_helpers import _WorkItem
from meeting_scribe.util.atomic_io import read_jsonl

_MID = "mtg-fail"


def _mk_event(seg: str = "seg-1", text: str = "hello", lang: str = "en") -> TranscriptEvent:
    return TranscriptEvent(
        segment_id=seg, text=text, language=lang, is_final=True, start_ms=0, end_ms=1000
    )


class _RaisingBackend:
    """Translate backend that always raises the same exception."""

    def __init__(self, exc: BaseException) -> None:
        self._exc = exc

    async def translate(self, text, source_language, target_language, **kwargs):
        raise self._exc


@pytest.fixture
def wired(tmp_path, monkeypatch):
    """Wire state.config/state.storage at tmp_path and reset the backlog module."""
    failed_backlog._reset_for_tests()
    cfg = ServerConfig()
    monkeypatch.setattr(cfg, "meetings_dir", tmp_path, raising=False)
    storage = MeetingStorage(cfg)
    storage._meetings_dir = tmp_path
    monkeypatch.setattr(runtime_state, "config", cfg)
    monkeypatch.setattr(runtime_state, "storage", storage)
    yield tmp_path
    failed_backlog._reset_for_tests()


def _bound_queue(on_result, meeting_id: str = _MID) -> TranslationQueue:
    q = TranslationQueue(on_result=on_result, languages=("en", "ja"))
    q.bind_meeting(meeting_id, history_maxlen=0)
    return q


def _item(
    queue: TranslationQueue, event: TranscriptEvent, *, epoch: int | None = None
) -> _WorkItem:
    return _WorkItem(
        event=event,
        segment_id=event.segment_id,
        revision_id=0,
        baseline_targets=frozenset({"ja"}),
        meeting_id=queue._active_meeting_id or "",
        bind_epoch=queue._bind_epoch if epoch is None else epoch,
    )


@pytest.mark.asyncio
async def test_backend_error_records_retryable(wired):
    results = []

    async def on_result(ev):
        results.append(ev)

    queue = _bound_queue(on_result)
    queue._backend = _RaisingBackend(httpx.ConnectError("backend down"))
    await queue._translate_one(_item(queue, _mk_event()), "ja", 0)

    failed = [
        r for r in results if r.translation and r.translation.status == TranslationStatus.FAILED
    ]
    assert len(failed) == 1  # FAILED still broadcast

    recs = read_jsonl(wired / _MID / "failed_translations.jsonl")
    assert len(recs) == 1
    assert recs[0]["kind"] == "backend_error"
    assert recs[0]["attempt_count"] == 0
    assert recs[0]["target_lang"] == "ja"
    assert recs[0]["source_text"] == "hello"
    # The A4 quiesce backlog is a separate lifecycle and must be untouched.
    assert not (wired / _MID / "pending_translations.jsonl").exists()


@pytest.mark.asyncio
async def test_timeout_records_kind_timeout(wired):
    results = []

    async def on_result(ev):
        results.append(ev)

    queue = _bound_queue(on_result)
    queue._backend = _RaisingBackend(TimeoutError("slow"))
    await queue._translate_one(_item(queue, _mk_event()), "ja", 0)

    recs = read_jsonl(wired / _MID / "failed_translations.jsonl")
    assert len(recs) == 1
    assert recs[0]["kind"] == "timeout"


@pytest.mark.asyncio
async def test_source_mismatch_records_nothing(wired):
    results = []

    async def on_result(ev):
        results.append(ev)

    queue = _bound_queue(on_result)
    queue._backend = _RaisingBackend(
        SourceLanguageMismatch("romaji_as_en:run=5", declared="en", text="sushi desu")
    )
    await queue._translate_one(_item(queue, _mk_event()), "ja", 0)

    failed = [
        r for r in results if r.translation and r.translation.status == TranslationStatus.FAILED
    ]
    assert len(failed) == 1
    assert failed[0].translation.reason.startswith("source_language_mismatch:")
    # Permanent failure: never persisted, never replayed.
    assert not (wired / _MID / "failed_translations.jsonl").exists()
    assert not failed_backlog.has_outstanding()


@pytest.mark.asyncio
async def test_record_written_before_on_result_fires(wired):
    seen = {}

    async def on_result(ev):
        if ev.translation and ev.translation.status == TranslationStatus.FAILED:
            seen["records"] = len(read_jsonl(wired / _MID / "failed_translations.jsonl"))

    queue = _bound_queue(on_result)
    queue._backend = _RaisingBackend(httpx.ConnectError("down"))
    await queue._translate_one(_item(queue, _mk_event()), "ja", 0)

    # The record was durable on disk by the time the FAILED callback ran.
    assert seen.get("records") == 1


@pytest.mark.asyncio
async def test_no_bound_meeting_records_nothing(wired):
    queue = _bound_queue(None)
    queue.bind_meeting(None)  # unbind
    queue._backend = _RaisingBackend(httpx.ConnectError("down"))
    await queue._translate_one(_item(queue, _mk_event()), "ja", 0)
    assert not failed_backlog.has_outstanding()


@pytest.mark.asyncio
async def test_stale_epoch_item_records_nothing(wired):
    calls = {"n": 0}

    class _SpyBackend:
        async def translate(self, *a, **k):
            calls["n"] += 1
            raise httpx.ConnectError("down")

    queue = _bound_queue(None)
    queue._backend = _SpyBackend()
    # Stale epoch: pre-flight check drops the item before any backend call.
    stale = _item(queue, _mk_event(), epoch=queue._bind_epoch - 3)
    await queue._translate_one(stale, "ja", 0)
    assert calls["n"] == 0
    assert not failed_backlog.has_outstanding()


@pytest.mark.asyncio
async def test_cancelled_item_records_nothing(wired):
    queue = _bound_queue(None)
    queue._backend = _RaisingBackend(asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await queue._translate_one(_item(queue, _mk_event()), "ja", 0)
    assert not failed_backlog.has_outstanding()


@pytest.mark.asyncio
async def test_concurrent_failures_land_losslessly(wired):
    async def on_result(ev):
        return None

    queue = _bound_queue(on_result)
    queue._backend = _RaisingBackend(httpx.ConnectError("down"))

    await asyncio.gather(
        *[queue._translate_one(_item(queue, _mk_event(seg=f"seg-{i}")), "ja", 0) for i in range(20)]
    )

    recs = read_jsonl(wired / _MID / "failed_translations.jsonl")
    assert len(recs) == 20
    assert sorted(r["segment_id"] for r in recs) == sorted(f"seg-{i}" for i in range(20))
