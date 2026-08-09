"""Unit tests for the eval-suite reference-free metrics.

All fixtures here are SYNTHETIC. No real meeting content is used or committed.
"""

from __future__ import annotations

import json
from pathlib import Path

from benchmarks.eval_suite import metrics_noref as m


def _ev(sid, start, end, lang, text, *, cluster=1, tr_text=None, tr_lang=None, final=True, rev=1):
    ev = {
        "segment_id": sid,
        "revision": rev,
        "is_final": final,
        "start_ms": start,
        "end_ms": end,
        "language": lang,
        "text": text,
        "speakers": [{"cluster_id": cluster, "_raw_cluster_id": cluster}],
    }
    if tr_text is not None:
        ev["translation"] = {"status": "done", "text": tr_text, "target_language": tr_lang}
    return ev


def test_script_label():
    assert m._script_label("Hello world") == "en"
    assert m._script_label("こんにちは皆さん") == "ja"
    assert m._script_label("12345 ...") == "other"


def test_load_final_events_dedup(tmp_path: Path):
    jp = tmp_path / "journal.jsonl"
    lines = [
        _ev("a", 0, 1000, "en", "first rev", rev=1),
        _ev("a", 0, 1000, "en", "second rev wins", rev=2),
        _ev("b", 2000, 3000, "ja", "次のセグメント", rev=1),
        _ev("c", 1000, 2000, "en", "", rev=1),  # empty text dropped
        _ev("d", 5000, 6000, "en", "not final", final=False),  # non-final dropped
    ]
    jp.write_text("\n".join(json.dumps(x) for x in lines))
    evs = m.load_final_events(jp)
    ids = [e["segment_id"] for e in evs]
    assert ids == ["a", "b"]  # sorted by start, deduped, filtered
    assert evs[0]["text"] == "second rev wins"


def test_language_misdetect_rate():
    evs = [
        _ev("1", 0, 1, "en", "This is clean English."),
        _ev("2", 1, 2, "ja", "これは日本語です。"),
        _ev("3", 2, 3, "ja", "This is English tagged as Japanese."),  # misdetect
        _ev("4", 3, 4, "en", "Tanaka-san to Oda-san no hanashi wa."),  # romaji JA
    ]
    res = m.language_misdetect_rate(evs)
    assert res["count"] == 2
    assert res["total"] == 4
    assert abs(res["rate"] - 0.5) < 1e-9


def test_hallucination_rate_repeats_and_embedded_en():
    evs = [
        _ev("1", 0, 1, "ja", "日本語のお話です。"),
        _ev("2", 1, 2, "ja", "続いて日本語です。"),
        _ev("3", 2, 3, "ja", "さらに日本語の文。"),
        _ev("4", 3, 4, "ja", "もっと日本語が続く。"),
        _ev("5", 4, 5, "en", "I'm doing. I'm doing. I'm doing."),  # embedded EN in JA run + repeat
        _ev("6", 5, 6, "ja", "また日本語に戻ります。"),
    ]
    res = m.hallucination_rate(evs)
    assert res["count"] >= 1
    assert any("I'm doing" in e for e in res["examples"])


def test_fragment_rate():
    evs = [
        _ev("1", 0, 1, "en", "This is a full sentence with length."),
        _ev("2", 1, 2, "ja", "短い"),  # short fragment
        _ev("3", 2, 3, "ja", "これはとても長い文章になっていて断片ではない。"),
        _ev("4", 3, 4, "ja", "成長はこのまま継続していくが"),  # trailing particle が
    ]
    res = m.fragment_rate(evs)
    assert res["count"] == 2


def test_sign_inversion_proxy():
    evs = [
        # source has no negation, translation introduces negation -> flip
        _ev("1", 0, 1, "en", "They are way ahead.", tr_text="彼らは遅れていません。", tr_lang="ja"),
        # consistent: both positive
        _ev("2", 1, 2, "en", "Growth will continue.", tr_text="成長は続きます。", tr_lang="ja"),
        # consistent: both negated
        _ev("3", 2, 3, "en", "We cannot wait.", tr_text="待つことはできません。", tr_lang="ja"),
    ]
    res = m.sign_inversion_proxy(evs)
    assert res["checked"] == 3
    assert res["count"] == 1


def test_duration_stats_flags_fixed_ceiling():
    # All segments pinned at ~3509ms -> frac_at_ceiling ~1.0 (the v1 baseline shape)
    fixed = [_ev(str(i), i * 3509, (i + 1) * 3509, "en", "chunk text here") for i in range(10)]
    res = m.duration_stats(fixed)
    assert res["frac_at_ceiling"] == 1.0
    assert res["stdev_ms"] == 0
    # Variable durations (a VAD segmenter) -> low frac_at_ceiling, nonzero stdev
    var = [_ev(str(i), 0, d, "en", "x") for i, d in enumerate([1200, 4800, 2300, 6100, 900])]
    res2 = m.duration_stats(var)
    assert res2["frac_at_ceiling"] < 0.5
    assert res2["stdev_ms"] > 0


def test_all_noref_metrics_smoke(tmp_path: Path):
    jp = tmp_path / "journal.jsonl"
    evs = [
        _ev("1", 0, 3509, "en", "Hello everyone.", tr_text="皆さんこんにちは。", tr_lang="ja"),
        _ev("2", 3509, 7018, "ja", "ありがとうございます。", tr_text="Thank you.", tr_lang="en"),
    ]
    jp.write_text("\n".join(json.dumps(x) for x in evs))
    res = m.all_noref_metrics(jp)
    assert res["n_final"] == 2
    for key in ("language_misdetect", "hallucination", "fragment", "sign_inversion", "duration"):
        assert key in res


# --- v5: pre-start content -------------------------------------------------

_SETUP_SUMMARY = {
    "executive_summary": "The town hall reviewed Q1 performance and Q2 strategy.",
    "decisions": [
        "Use full screen mode for the translation overlay instead of a floating window.",
        "Accelerate the CSG market share target to 25 percent.",
    ],
    "topics": [
        {"title": "AV setup and overlay positioning", "timestamp_min": 2.0},
        {"title": "Q1 performance review", "timestamp_min": 35.0},
    ],
}


def test_pre_start_content_topics_before_is_informational_not_gated():
    # Boundary at 27.5 min: the 2.0-min setup topic is pre-start (informational),
    # but with no markers the gated count is 0 - topics_before is NOT summed in
    # (the model's timestamp_min is unreliable across arms).
    res = m.summary_pre_start_content(_SETUP_SUMMARY, meeting_start_ms=1_650_000)
    assert res["topics_before"] == 1
    assert res["marker_hits"] == 0
    assert res["count"] == 0


def test_pre_start_content_gates_on_marker_hits():
    res = m.summary_pre_start_content(
        _SETUP_SUMMARY,
        meeting_start_ms=1_650_000,
        markers=["full screen mode", "floating window", "lidar drone demo"],
    )
    # "full screen mode" and "floating window" appear in the decision text.
    assert res["marker_hits"] == 2
    assert res["count"] == 2  # gated count is marker_hits only
    assert res["topics_before"] == 1  # still reported for context


def test_pre_start_content_clean_summary_scores_zero():
    clean = {"topics": [{"title": "Q1 review", "timestamp_min": 35.0}], "decisions": []}
    res = m.summary_pre_start_content(
        clean, meeting_start_ms=1_650_000, markers=["full screen mode"]
    )
    assert res["count"] == 0


# --- v6: interpreter double-counting ---------------------------------------


def test_interpreter_double_counted_detects_restated_quotes():
    summary = {
        "key_quotes": [
            {"text": "We achieved record growth in the Japan market this quarter overall."},
            # restated/duplicated version: high token overlap with the first
            {"text": "We achieved record growth in the Japan market this quarter, overall."},
            {"text": "Supply chain execution remains our single biggest operational risk."},
        ],
    }
    res = m.summary_interpreter_double_counted(summary)
    assert res["count"] == 1
    assert res["examples"] and "key_quotes" in res["examples"][0]


def test_interpreter_double_counted_distinct_content_scores_zero():
    summary = {
        "decisions": [
            "Send personal thank-you letters to partner executives this week.",
            "Reinforce the unified global operating model across all regional teams.",
        ],
    }
    assert m.summary_interpreter_double_counted(summary)["count"] == 0
