"""ViewClient: DONE-filter before dedupe, dedupe key, newest-only catch-up."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from itertools import pairwise

from pb_helpers import view_event

from sovereignsight_hub.view_client import ViewClient


async def make_source(items: list) -> AsyncIterator[str]:
    """Yield str items; a float item is an idle gap (await sleep, no yield)."""
    for it in items:
        if isinstance(it, (int, float)):
            await asyncio.sleep(it)
            continue
        yield it


async def test_catchup_collapses_backlog_then_lives():
    emitted = []
    vc = ViewClient(emit=emitted.append, catchup_idle_s=0.05)
    items = [
        view_event("s1", 0, True, "a", "done", "A"),  # backlog completed
        view_event("s2", 0, True, "b", "done", "B"),  # backlog completed (newest)
        0.15,  # idle gap -> flush newest (s2), go live
        view_event("s3", 0, False, "c", "in_progress", None),  # filtered (not final)
        view_event("s4", 0, True, "d", "done", "D"),  # live emit
        view_event("s4", 0, True, "d", "done", "D"),  # exact dup -> deduped
    ]
    await vc.consume(make_source(items))
    assert [line.segment_id for line in emitted] == ["s2", "s4"]
    assert emitted[0].translation == "B"
    assert vc.filtered_out == 1
    assert vc.deduped == 1
    assert vc.emitted == 2


async def test_catchup_flushes_on_source_end_without_gap():
    emitted = []
    vc = ViewClient(emit=emitted.append, catchup_idle_s=1.0)
    items = [
        view_event("s1", 0, True, "a", "done", "A"),
        view_event("s2", 0, True, "b", "done", "B"),
    ]
    await vc.consume(make_source(items))
    assert [line.segment_id for line in emitted] == ["s2"]


async def _busy_source(transcript: str, noise: str, count: int, gap_s: float) -> AsyncIterator[str]:
    """A transcript then continuous noise with no idle gap (mimics live speech)."""
    yield transcript
    for _ in range(count):
        await asyncio.sleep(gap_s)
        yield noise


async def test_catchup_cap_flushes_under_continuous_stream():
    """A busy stream (mic_level/speaker_pulse during speech) never leaves an idle
    gap, so the wall-clock catch-up cap must still flush the backlog and go live,
    otherwise the lens is starved for the whole meeting."""
    emitted: list = []
    # Idle gap set huge so it can NEVER fire: only the max_catchup_s cap can flip
    # the reader to live under this continuous stream.
    vc = ViewClient(emit=emitted.append, catchup_idle_s=1.0, max_catchup_s=0.1, first_connect=True)
    transcript = view_event("s1", 0, True, "hi", "done", "やあ")
    noise = json.dumps({"type": "mic_level", "level": 3})
    await vc.consume(_busy_source(transcript, noise, count=20, gap_s=0.015))
    assert [line.segment_id for line in emitted] == ["s1"]
    assert vc.emitted == 1
    assert vc.filtered_out >= 1  # noise arriving live, after the cap flipped


async def test_done_filter_drops_non_final_pending_and_monolingual():
    emitted = []
    vc = ViewClient(emit=emitted.append, catchup_idle_s=0.05)
    monolingual = json.dumps(
        {"segment_id": "m1", "revision": 0, "is_final": True, "text": "x", "translation": None}
    )
    pending = view_event("p1", 0, True, "y", "pending", None)
    not_final = view_event("n1", 0, False, "z", "done", "Z")
    items = [
        0.15,  # gap first: no backlog, go straight to live
        monolingual,
        pending,
        not_final,
        view_event("ok", 0, True, "hello", "done", "こんにちは"),
    ]
    await vc.consume(make_source(items))
    assert [line.segment_id for line in emitted] == ["ok"]
    assert vc.filtered_out == 3


async def test_revision_bump_is_not_a_duplicate():
    emitted = []
    vc = ViewClient(emit=emitted.append, catchup_idle_s=0.05)
    items = [
        0.15,
        view_event("s1", 0, True, "hi", "done", "A"),
        view_event("s1", 1, True, "hi there", "done", "B"),  # higher revision -> new line
    ]
    await vc.consume(make_source(items))
    assert [(line.segment_id, line.revision) for line in emitted] == [("s1", 0), ("s1", 1)]
    assert vc.deduped == 0


async def test_pings_and_junk_are_ignored():
    emitted = []
    vc = ViewClient(emit=emitted.append, catchup_idle_s=0.05)
    items = [0.15, "ping", "{not json", view_event("s1", 0, True, "hi", "done", "A")]
    await vc.consume(make_source(items))
    assert len(emitted) == 1


async def test_display_line_carries_seq():
    """The per-meeting seq is carried into DisplayLine; absent -> None."""
    emitted = []
    vc = ViewClient(emit=emitted.append, catchup_idle_s=0.05)
    items = [
        0.15,  # go straight to live
        view_event("s1", 0, True, "hi", "done", "A", seq=7),
        view_event("s2", 0, True, "yo", "done", "B"),  # legacy line, no seq
    ]
    await vc.consume(make_source(items))
    by_seg = {line.segment_id: line for line in emitted}
    assert by_seg["s1"].seq == 7
    assert by_seg["s2"].seq is None


async def test_seq_survives_reconnect_and_lets_consumer_detect_a_gap():
    """Across a reconnect the live seq keeps climbing, so a consumer that tracks
    the last-seen seq detects a dropped line (a gap) from the DisplayLines alone.
    We only carry seq here; this proves it is sufficient to account for gaps."""
    emitted = []
    vc = ViewClient(emit=emitted.append, catchup_idle_s=0.05)

    # First connection: seq 1, 2 arrive live.
    await vc.consume(
        make_source(
            [
                0.15,
                view_event("s1", 0, True, "a", "done", "A", seq=1),
                view_event("s2", 0, True, "b", "done", "B", seq=2),
            ]
        )
    )
    # Reconnect: seq 3 was dropped on the wire; 4, 5 arrive. A fresh ViewClient
    # models a reconnected sidecar (its own dedupe history is empty).
    vc2 = ViewClient(emit=emitted.append, catchup_idle_s=0.05)
    await vc2.consume(
        make_source(
            [
                0.15,
                view_event("s4", 0, True, "d", "done", "D", seq=4),
                view_event("s5", 0, True, "e", "done", "E", seq=5),
            ]
        )
    )

    seqs = [line.seq for line in emitted]
    assert seqs == [1, 2, 4, 5]
    gaps = [b - a - 1 for a, b in pairwise(seqs) if b - a > 1]
    assert gaps == [1]  # exactly one line (seq 3) missing across the reconnect


def _seq_backlog(*seqs: int) -> list:
    """A journal-replay backlog: one completed line per seq, then an idle gap."""
    items: list = [view_event(f"s{n}", 0, True, f"line {n}", "done", f"T{n}", seq=n) for n in seqs]
    items.append(0.15)  # idle gap -> flush catch-up
    return items


async def test_reconnect_forwards_backlog_tail_not_just_newest():
    """On a reconnect the replay tail after the last-shown line is all forwarded,
    not collapsed to the single newest line (that collapse dropped completed lines
    on every WS flap)."""
    emitted = []
    vc = ViewClient(
        emit=emitted.append, catchup_idle_s=0.05, first_connect=False, last_emitted_seq=2
    )
    await vc.consume(make_source(_seq_backlog(1, 2, 3, 4, 5)))
    assert [line.seq for line in emitted] == [3, 4, 5]
    assert vc.forwarded == 3


async def test_first_connect_still_collapses_backlog_to_newest():
    """First connect keeps the newest-only collapse: no history at bring-up."""
    emitted = []
    vc = ViewClient(emit=emitted.append, catchup_idle_s=0.05, first_connect=True)
    await vc.consume(make_source(_seq_backlog(1, 2, 3, 4, 5)))
    assert [line.seq for line in emitted] == [5]
    assert vc.forwarded == 0


async def test_reconnect_without_seq_floor_falls_back_to_newest():
    """A reconnect with nothing shown yet (no seq floor) collapses rather than
    replay the whole journal."""
    emitted = []
    vc = ViewClient(
        emit=emitted.append, catchup_idle_s=0.05, first_connect=False, last_emitted_seq=None
    )
    await vc.consume(make_source(_seq_backlog(1, 2, 3)))
    assert [line.seq for line in emitted] == [3]
    assert vc.forwarded == 0
