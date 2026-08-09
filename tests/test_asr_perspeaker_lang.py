"""v3b: per-speaker sticky language. The backend keys its language-hint history
by the diarized speaker active in a buffer's time range (when a speaker timeline
is injected and SCRIBE_LANG_STICKY_PERSPEAKER=1), instead of one meeting-global
rolling window. Pure unit tests: no network, no GPU.
"""

from __future__ import annotations

import json
from collections import deque

from benchmarks.eval_suite.live_replay import _build_speaker_timeline

from meeting_scribe.backends.asr_vllm import VllmASRBackend


def test_perspeaker_hint_uses_speaker_history(monkeypatch):
    monkeypatch.setenv("SCRIBE_LANG_STICKY_PERSPEAKER", "1")
    b = VllmASRBackend(buffer_seconds=3.5)
    assert b._sticky_perspeaker is True
    # timeline: before 1000ms -> speaker 7, at/after -> speaker 9
    b.set_speaker_timeline(lambda s, e: 7 if s < 1000 else 9)
    # global history is all-English; speaker 9 has spoken Japanese
    b._recent_segment_languages.extend(["en"] * 8)
    b._per_speaker_languages[9] = deque(["ja", "ja", "ja"], maxlen=8)
    # a buffer in speaker 9's range sees 9's own JA history, not the global EN
    assert b._language_hint_history(1200, 1800) == ["ja", "ja", "ja"]
    # the crux of v3b: a buffer for a speaker with no history yet returns an
    # EMPTY history (so pick_language_hint stays in warmup and does NOT carry
    # the previous speaker's English pin across the speaker change)
    assert b._language_hint_history(200, 800) == []


def test_perspeaker_off_falls_back_to_global(monkeypatch):
    monkeypatch.delenv("SCRIBE_LANG_STICKY_PERSPEAKER", raising=False)
    b = VllmASRBackend(buffer_seconds=3.5)
    assert b._sticky_perspeaker is False
    b._recent_segment_languages.extend(["en", "ja"])
    b.set_speaker_timeline(lambda s, e: 9)  # injected but ignored while off
    assert b._language_hint_history(0, 1000) == ["en", "ja"]


def test_perspeaker_no_speaker_resolved_falls_back_to_global(monkeypatch):
    monkeypatch.setenv("SCRIBE_LANG_STICKY_PERSPEAKER", "1")
    b = VllmASRBackend(buffer_seconds=3.5)
    b._recent_segment_languages.extend(["en", "en"])
    b.set_speaker_timeline(lambda s, e: None)  # timeline cannot place this buffer
    assert b._language_hint_history(0, 1000) == ["en", "en"]


def test_build_speaker_timeline_picks_max_overlap(tmp_path):
    md = tmp_path / "m"
    md.mkdir()
    evs = [
        {"is_final": True, "start_ms": 0, "end_ms": 1000, "speakers": [{"_raw_cluster_id": 7}]},
        {"is_final": True, "start_ms": 1000, "end_ms": 3000, "speakers": [{"_raw_cluster_id": 9}]},
    ]
    (md / "journal.jsonl").write_text("\n".join(json.dumps(e) for e in evs))
    look = _build_speaker_timeline(md)
    assert look(100, 900) == 7
    assert look(1500, 2500) == 9
    assert look(900, 2900) == 9  # overlaps both, more time in speaker 9
    assert look(50_000, 51_000) is None  # past the end of the timeline
