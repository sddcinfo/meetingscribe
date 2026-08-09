"""Stage 2 tests: durable, isolated post-stop ASR back-fill + startup resume.

Locks down the guarantee that a meeting stopped (or the app restarted) WHILE
ASR is still unavailable never keeps a silent transcript gap:

- STOP while ASR stays down PAST the bounded stop wait, then ASR recovers: the
  durable obligation survives ``state.current_meeting`` being cleared and the
  stopped meeting is back-filled with no hole, exactly-once, ordered.
- ISOLATION / OVERLAP: a live meeting B running while meeting A's obligation is
  discharged receives NONE of A's recovered events (the isolated meeting-bound
  sink), and an already-successful range is never re-transcribed.
- APP-RESTART mid-obligation: dropping in-memory state and re-running the startup
  resume completes A's back-fill exactly-once (deterministic segment_id keys +
  the journal-present guard prevent dupes).
- SUCCESS-GATED eviction: a retriable/timed-out range is RETAINED + retried,
  never evicted before its ASR response is confirmed.

Fakes only: ``httpx.MockTransport`` for the ASR endpoint (via the supervisor's
``_make_asr_client`` seam) and a temp meeting dir with a small ``recording.pcm``.
No live GPU. Mirrors the fixtures in test_asr_recovery_replay.py,
test_replay_until_caught_up.py, and test_translation_replay_supervisor.py.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

import meeting_scribe.routes.meeting_lifecycle  # noqa: F401  (breaks the lifecycle<->stop import cycle)
from meeting_scribe.config import ServerConfig
from meeting_scribe.models import MeetingMeta
from meeting_scribe.routes import meeting_stop_asr_gap
from meeting_scribe.runtime import asr_backfill
from meeting_scribe.runtime import asr_backfill_supervisor as sup
from meeting_scribe.runtime import state as runtime_state
from meeting_scribe.runtime.metrics import Metrics
from meeting_scribe.storage import MeetingStorage
from meeting_scribe.util.atomic_io import read_jsonl

# recording.pcm is s16le mono @ 16 kHz, so 2 bytes per sample.
_BYTES_PER_SAMPLE = 2


@pytest.fixture
def wired(tmp_path, monkeypatch):
    """Runtime state wired at a temp meetings tree, with the ASR store reset."""
    asr_backfill._reset_for_tests()
    cfg = ServerConfig()
    monkeypatch.setattr(cfg, "meetings_dir", tmp_path, raising=False)
    monkeypatch.setattr(cfg, "asr_vllm_url", "http://asr.test", raising=False)
    monkeypatch.setattr(cfg, "asr_model", "Qwen/Qwen3-ASR-1.7B", raising=False)
    storage = MeetingStorage(cfg)
    storage._meetings_dir = tmp_path
    monkeypatch.setattr(runtime_state, "config", cfg)
    monkeypatch.setattr(runtime_state, "storage", storage)
    monkeypatch.setattr(runtime_state, "metrics", Metrics())
    monkeypatch.setattr(runtime_state, "current_meeting", None, raising=False)
    monkeypatch.setattr(runtime_state, "asr_backend", None, raising=False)
    yield tmp_path
    asr_backfill._reset_for_tests()


class _StubBackend:
    """Minimal ASR-backend surface the stop-gap helper reads: the unresolved
    byte-ranges, a NORMAL recovery state (so the bounded wait does not sleep),
    the meeting language pair, and a reset that clears live state."""

    def __init__(self, ranges, pair):
        self._ranges = list(ranges)
        self._recovery_state = "NORMAL"
        self._language_pair = set(pair)
        self.reset_calls = 0

    def unresolved_failed_ranges(self):
        return list(self._ranges)

    def reset_for_new_meeting(self):
        self.reset_calls += 1
        self._ranges = []
        self._recovery_state = "NORMAL"


def _make_meeting(root: Path, mid: str, *, pcm_bytes: int = 4096) -> Path:
    """Create a stopped-meeting dir with a small non-silent recording.pcm."""
    mdir = root / mid
    (mdir / "audio").mkdir(parents=True, exist_ok=True)
    (mdir / "audio" / "recording.pcm").write_bytes(b"\x11\x22" * (pcm_bytes // 2))
    return mdir


def _ok_response(text: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={"choices": [{"message": {"content": f"language English<asr_text>{text}"}}]},
    )


def _install_asr(monkeypatch, handler) -> dict:
    """Route the supervisor's ASR client through a MockTransport handler.

    Returns a ``calls`` dict whose ``n`` counts how many transcribe POSTs the
    handler served, so a test can assert an already-done range is not re-POSTed.
    """
    calls = {"n": 0}

    def _counting(request: httpx.Request) -> httpx.Response:
        idx = calls["n"]
        calls["n"] += 1
        return handler(request, idx)

    def _factory(base_url: str) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(_counting), base_url="http://asr.test"
        )

    monkeypatch.setattr(sup, "_make_asr_client", _factory)
    return calls


def _deduped_backfill_segments(storage, mid: str) -> list[str]:
    """Segment ids of back-filled entries in journal read order, after dedup."""
    import json as _json

    out: list[str] = []
    for line in storage.read_journal_raw(mid):
        obj = _json.loads(line)
        seg = obj.get("segment_id") or ""
        if seg.startswith("asr-backfill-") and obj.get("is_final"):
            out.append(seg)
    return out


@pytest.mark.asyncio
async def test_stop_while_down_then_recover_backfills_exactly_once(wired, monkeypatch):
    """STOP with ASR still down past the bounded wait, then recover: obligation
    survives current_meeting clear, meeting is back-filled once and ordered."""
    mid = "mtg-a"
    _make_meeting(wired, mid)
    ranges = [(0, 2048), (2048, 4096)]

    backend = _StubBackend(ranges, {"en", "ja"})
    monkeypatch.setattr(runtime_state, "asr_backend", backend)
    monkeypatch.setattr(
        runtime_state,
        "current_meeting",
        MeetingMeta(meeting_id=mid, language_pair=["en", "ja"]),
    )
    # Bypass the bounded catch-up wait: recovery already gave up (NORMAL) but the
    # ranges are still unresolved, i.e. ASR stayed down past the stop budget.
    monkeypatch.setattr(meeting_stop_asr_gap, "_ASR_STOP_RECOVERY_BUDGET_S", 0.0)

    await meeting_stop_asr_gap._honor_unresolved_asr_gaps_on_stop(mid)

    # The obligation is durable + registered, and live state was reset.
    obligation = wired / mid / asr_backfill.BACKFILL_FILENAME
    assert obligation.exists()
    assert [(r["start"], r["end"]) for r in read_jsonl(obligation)] == ranges
    assert asr_backfill.outstanding_meeting_ids() == [mid]
    assert asr_backfill.obligations_event().is_set()
    assert backend.reset_calls == 1

    # Stop clears current_meeting; the obligation must survive that.
    monkeypatch.setattr(runtime_state, "current_meeting", None)

    calls = _install_asr(monkeypatch, lambda req, i: _ok_response(f"line {i}"))
    await sup._backfill_meeting(mid)

    assert calls["n"] == 2  # both ranges re-transcribed
    storage = runtime_state.storage
    segs = _deduped_backfill_segments(storage, mid)
    assert segs == ["asr-backfill-0-2048", "asr-backfill-2048-4096"]  # ordered, exactly-once
    assert not obligation.exists()  # discharged + deleted

    # Re-running is a no-op: the obligation is gone, nothing is re-POSTed.
    await sup._backfill_meeting(mid)
    assert calls["n"] == 2
    assert _deduped_backfill_segments(storage, mid) == segs


@pytest.mark.asyncio
async def test_isolation_live_meeting_b_untouched(wired, monkeypatch):
    """Meeting B is live while A's obligation discharges: only A is written."""
    a, b = "mtg-a", "mtg-b"
    _make_meeting(wired, a)
    b_dir = wired / b
    (b_dir / "audio").mkdir(parents=True, exist_ok=True)
    b_journal = b_dir / "journal.jsonl"
    b_journal.write_text("")

    await asr_backfill.enqueue_obligation(
        meeting_id=a,
        pcm_path=str(wired / a / "audio" / "recording.pcm"),
        language_pair=["en", "ja"],
        ranges=[(0, 2048), (2048, 4096)],
    )
    # A NEWLY started meeting owns the live singleton; the sink must ignore it.
    monkeypatch.setattr(
        runtime_state, "current_meeting", MeetingMeta(meeting_id=b, language_pair=["en", "ja"])
    )

    calls = _install_asr(monkeypatch, lambda req, i: _ok_response(f"a-{i}"))
    await sup._backfill_meeting(a)

    storage = runtime_state.storage
    assert _deduped_backfill_segments(storage, a) == [
        "asr-backfill-0-2048",
        "asr-backfill-2048-4096",
    ]
    assert b_journal.read_text() == ""  # B is never touched
    assert calls["n"] == 2
    assert not (wired / a / asr_backfill.BACKFILL_FILENAME).exists()

    # Already-successful ranges are not duplicated on a second pass.
    await sup._backfill_meeting(a)
    assert calls["n"] == 2
    assert b_journal.read_text() == ""


@pytest.mark.asyncio
async def test_app_restart_mid_obligation_completes_exactly_once(wired, monkeypatch):
    """A crash between journal-append and obligation-commit, then a restart that
    re-runs the startup resume, back-fills exactly-once (deterministic keys)."""
    mid = "mtg-a"
    _make_meeting(wired, mid)
    await asr_backfill.enqueue_obligation(
        meeting_id=mid,
        pcm_path=str(wired / mid / "audio" / "recording.pcm"),
        language_pair=["en", "ja"],
        ranges=[(0, 2048), (2048, 4096)],
    )

    calls = _install_asr(monkeypatch, lambda req, i: _ok_response(f"line {i}"))

    # Simulate a crash AFTER the journal writes but BEFORE the obligation commit.
    _orig_commit = asr_backfill.commit

    async def _boom(*_a, **_k):
        raise RuntimeError("crash before commit")

    monkeypatch.setattr(asr_backfill, "commit", _boom)
    with pytest.raises(RuntimeError):
        await sup._backfill_meeting(mid)

    storage = runtime_state.storage
    assert calls["n"] == 2  # both transcribed before the crash
    assert _deduped_backfill_segments(storage, mid) == [
        "asr-backfill-0-2048",
        "asr-backfill-2048-4096",
    ]
    obligation = wired / mid / asr_backfill.BACKFILL_FILENAME
    assert obligation.exists()  # never discharged

    # Restart: drop in-memory state, restore commit, re-run the startup resume.
    asr_backfill._reset_for_tests()
    monkeypatch.setattr(asr_backfill, "commit", _orig_commit)
    calls = _install_asr(monkeypatch, lambda req, i: _ok_response(f"line {i}"))

    found = asr_backfill.scan_disk_for_obligations(wired)
    assert found == [mid]
    await sup._backfill_meeting(mid)

    assert calls["n"] == 0  # journal-present guard skips both already-done ranges
    assert _deduped_backfill_segments(storage, mid) == [
        "asr-backfill-0-2048",
        "asr-backfill-2048-4096",
    ]
    assert not obligation.exists()  # now discharged
    assert not asr_backfill.has_outstanding()


@pytest.mark.asyncio
async def test_retriable_range_retained_then_retried(wired, monkeypatch):
    """A retriable failure keeps the range for a later cycle (success-gated
    eviction); it is discharged only after ASR confirms a real response."""
    mid = "mtg-a"
    _make_meeting(wired, mid)
    await asr_backfill.enqueue_obligation(
        meeting_id=mid,
        pcm_path=str(wired / mid / "audio" / "recording.pcm"),
        language_pair=["en", "ja"],
        ranges=[(0, 2048)],
    )

    def _handler(request: httpx.Request, idx: int) -> httpx.Response:
        if idx == 0:
            return httpx.Response(503, json={"error": "engine overloaded"})
        return _ok_response("recovered text")

    calls = _install_asr(monkeypatch, _handler)

    # Pass 1: the 503 is retriable, so the range is RETAINED, not evicted.
    await sup._backfill_meeting(mid)
    obligation = wired / mid / asr_backfill.BACKFILL_FILENAME
    assert obligation.exists()
    recs = read_jsonl(obligation)
    assert len(recs) == 1
    assert recs[0]["attempt_count"] == 1
    assert asr_backfill.outstanding_meeting_ids() == [mid]
    storage = runtime_state.storage
    assert _deduped_backfill_segments(storage, mid) == []  # no partial write

    # Pass 2: ASR now answers, the range is transcribed + the obligation cleared.
    await sup._backfill_meeting(mid)
    assert calls["n"] == 2
    assert not obligation.exists()
    assert _deduped_backfill_segments(storage, mid) == ["asr-backfill-0-2048"]
    assert not asr_backfill.has_outstanding()
