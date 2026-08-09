"""Aligner tests: the time-window alignment must be segmentation-invariant.

Synthetic data only. The core contract: a window's hypothesis is the same
whether the candidate split or merged the underlying audio, so segmentation
variants can be scored fairly against fixed time-window references.
"""

from __future__ import annotations

from benchmarks.eval_suite import metrics_ref as r


def _seg(start, end, text, tr=None):
    ev = {"start_ms": start, "end_ms": end, "text": text}
    if tr is not None:
        ev["translation"] = {"status": "done", "text": tr, "target_language": "ja"}
    return ev


def test_split_and_merge_map_to_same_window():
    window = [{"start_ms": 0, "end_ms": 10000}]
    # Candidate A: one merged segment covering the window.
    merged = [_seg(0, 10000, "they are way behind where they need to be")]
    # Candidate B: the same content split across four short chunks.
    split = [
        _seg(0, 2500, "they are way"),
        _seg(2500, 5000, "behind where"),
        _seg(5000, 7500, "they need"),
        _seg(7500, 10000, "to be"),
    ]
    h_merged = r.align_to_windows(merged, window)[0]["hypothesis"]
    h_split = r.align_to_windows(split, window)[0]["hypothesis"]
    assert h_merged == h_split == "they are way behind where they need to be"


def test_overlap_boundary_inclusion():
    # A segment that only touches the edge (end == window start) does not overlap.
    window = [{"start_ms": 5000, "end_ms": 10000}]
    evs = [
        _seg(0, 5000, "before"),  # touches edge, excluded
        _seg(4000, 6000, "spans into"),  # overlaps, included
        _seg(9000, 12000, "spans out"),  # overlaps, included
        _seg(10000, 11000, "after"),  # touches edge, excluded
    ]
    h = r.align_to_windows(evs, window)[0]["hypothesis"]
    assert h == "spans into spans out"


def test_translation_field_alignment():
    window = [{"start_ms": 0, "end_ms": 6000}]
    evs = [
        _seg(0, 3000, "Hello.", tr="こんにちは。"),
        _seg(3000, 6000, "Thanks.", tr="ありがとう。"),
    ]
    out = r.align_to_windows(evs, window, field="translation_text")[0]
    assert out["hypothesis"] == "こんにちは。 ありがとう。"
    assert out["n_segments"] == 2


def test_empty_window_yields_empty_hypothesis():
    window = [{"start_ms": 50000, "end_ms": 60000}]
    evs = [_seg(0, 3000, "nowhere near the window")]
    out = r.align_to_windows(evs, window)[0]
    assert out["hypothesis"] == ""
    assert out["n_segments"] == 0


def test_scorers_degrade_without_libs(monkeypatch):
    # When a scoring lib is unavailable, return available=False, never raise.
    monkeypatch.setattr(r, "_maybe_import", lambda name: None)
    assert r.score_bleu(["a"], ["b"])["available"] is False
    assert r.score_wer_cer(["a"], ["b"])["available"] is False
    assert r.score_comet(["s"], ["a"], ["b"])["available"] is False
