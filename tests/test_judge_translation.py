"""Tests for scripts/eval/judge_translation.py - Phase 0.3 of the JA↔EN
translation-quality plan.

Covers the pure parts that don't need a live vLLM: segment extraction
from a journal, redaction for external egress, score aggregation,
Gate-T verdict logic, and the CLI's external-judge consent gate.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest


@pytest.fixture(scope="module")
def jt():
    """Import the standalone script as a module so we can drive its
    pure helpers + CLI directly. Registered in sys.modules so Python
    3.14's dataclass module-lookup machinery can resolve type hints
    on ``Segment``/``RedactionResult``."""
    script = Path(__file__).resolve().parent.parent / "scripts" / "eval" / "judge_translation.py"
    spec = importlib.util.spec_from_file_location("judge_translation", script)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["judge_translation"] = mod
    spec.loader.exec_module(mod)
    yield mod
    sys.modules.pop("judge_translation", None)


# ─── load_journal_segments ────────────────────────────────────────────


def test_load_journal_dedupes_to_latest_revision(jt, tmp_path):
    journal = tmp_path / "journal.jsonl"
    journal.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "segment_id": "s1",
                        "revision": 0,
                        "is_final": True,
                        "text": "draft",
                        "language": "ja",
                        "start_ms": 0,
                        "end_ms": 1000,
                        "translation": {"text": "drafty", "target_language": "en"},
                    }
                ),
                json.dumps(
                    {
                        "segment_id": "s1",
                        "revision": 5,
                        "is_final": True,
                        "text": "final ja text",
                        "language": "ja",
                        "start_ms": 0,
                        "end_ms": 1000,
                        "translation": {"text": "final en text", "target_language": "en"},
                    }
                ),
            ]
        )
    )
    segs = jt.load_journal_segments(journal)
    assert len(segs) == 1
    assert segs[0].source_text == "final ja text"
    assert segs[0].candidate_translation == "final en text"


def test_load_journal_skips_segments_without_translation(jt, tmp_path):
    journal = tmp_path / "j.jsonl"
    journal.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "segment_id": "ok",
                        "revision": 1,
                        "text": "x",
                        "language": "ja",
                        "start_ms": 0,
                        "end_ms": 1,
                        "translation": {"text": "y", "target_language": "en"},
                    }
                ),
                json.dumps(
                    {
                        "segment_id": "no-trans",
                        "revision": 1,
                        "text": "z",
                        "language": "ja",
                        "start_ms": 1,
                        "end_ms": 2,
                        "translation": None,
                    }
                ),
                json.dumps(
                    {
                        "segment_id": "empty-trans",
                        "revision": 1,
                        "text": "z",
                        "language": "ja",
                        "start_ms": 2,
                        "end_ms": 3,
                        "translation": {"text": "", "target_language": "en"},
                    }
                ),
            ]
        )
    )
    segs = jt.load_journal_segments(journal)
    assert [s.segment_id for s in segs] == ["ok"]


def test_load_journal_attaches_context_before_and_after(jt, tmp_path):
    journal = tmp_path / "j.jsonl"
    journal.write_text(
        "\n".join(
            json.dumps(
                {
                    "segment_id": f"s{i}",
                    "revision": 1,
                    "text": f"src-{i}",
                    "language": "ja",
                    "start_ms": i * 1000,
                    "end_ms": (i + 1) * 1000,
                    "translation": {"text": f"tgt-{i}", "target_language": "en"},
                }
            )
            for i in range(5)
        )
    )
    segs = jt.load_journal_segments(journal, context_radius=2)
    # Middle segment should have 2 before + 2 after.
    mid = segs[2]
    assert "src-0" in mid.context_before
    assert "src-1" in mid.context_before
    assert "src-3" in mid.context_after
    assert "src-4" in mid.context_after


# ─── redactor ─────────────────────────────────────────────────────────


def test_redactor_replaces_attendees_and_glossary_and_numbers(jt):
    redact_fn, table, table_sha = jt.build_redactor(
        attendees=["Tanaka", "Nakajima"],
        glossary_keys=["Dell", "RFI"],
    )
    seg = jt.Segment(
        segment_id="s",
        source_lang="ja",
        source_text="田中さんとNakajimaさんに、Dellの担当者がRFI 12345を出す。",
        target_lang="en",
        candidate_translation="Tanaka and Nakajima asked Dell about RFI 12345.",
    )
    red = redact_fn(seg)
    # Attendees → PERSON_*
    assert "PERSON_1" in red.redacted_candidate or "PERSON_2" in red.redacted_candidate
    # Glossary key → TERM_*
    assert "TERM_1" in red.redacted_candidate or "TERM_2" in red.redacted_candidate
    # 4+-digit number → NUM
    assert "NUM" in red.redacted_candidate
    assert "12345" not in red.redacted_candidate
    # The original surface form is gone
    assert "Tanaka" not in red.redacted_candidate
    assert "Dell" not in red.redacted_candidate
    # And the mapping table contains both
    assert "Tanaka" in table
    assert "Dell" in table
    assert (
        table_sha
        == jt.hashlib.sha256(
            json.dumps(table, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()
    )


def test_redactor_handles_empty_inputs(jt):
    redact_fn, table, _sha = jt.build_redactor(attendees=[], glossary_keys=[])
    seg = jt.Segment(
        segment_id="s",
        source_lang="en",
        source_text="meeting was uneventful",
        target_lang="ja",
        candidate_translation="会議は穏やかだった",
    )
    red = redact_fn(seg)
    # No surface forms to redact → text unchanged
    assert red.redacted_source == seg.source_text
    assert red.redacted_candidate == seg.candidate_translation
    assert table == {}


# ─── rubric parser ────────────────────────────────────────────────────


def test_parse_rubric_json_accepts_bare_object(jt):
    raw = '{"faithfulness": 7, "fluency": 8, "terminology": 5, "usability": 6, "notes": "ok"}'
    parsed = jt._parse_rubric_json(raw)
    assert parsed == {
        "faithfulness": 7,
        "fluency": 8,
        "terminology": 5,
        "usability": 6,
        "notes": "ok",
    }


def test_parse_rubric_json_strips_markdown_fence(jt):
    raw = (
        "```json\n"
        '{"faithfulness": 4, "fluency": 4, "terminology": 4, "usability": 4, "notes": "x"}\n'
        "```"
    )
    parsed = jt._parse_rubric_json(raw)
    assert parsed and parsed["faithfulness"] == 4


def test_parse_rubric_json_rejects_missing_axes(jt):
    raw = '{"faithfulness": 5, "fluency": 5}'
    assert jt._parse_rubric_json(raw) is None


def test_parse_rubric_json_rejects_unparseable(jt):
    assert jt._parse_rubric_json("nope, not json") is None


# ─── aggregator ───────────────────────────────────────────────────────


def test_aggregate_rubric_skips_nones_and_reports_coverage(jt):
    scores = [
        {"faithfulness": 8, "fluency": 7, "terminology": 9, "usability": 8, "notes": ""},
        None,
        {"faithfulness": 6, "fluency": 6, "terminology": 7, "usability": 6, "notes": ""},
    ]
    agg = jt.aggregate_rubric(scores)
    assert agg["coverage"] == 2
    assert agg["total"] == 3
    assert agg["axes"]["faithfulness"]["mean"] == pytest.approx(7.0)
    assert agg["axes"]["usability"]["n"] == 2
    assert 6.0 < agg["overall_mean"] < 8.0


# ─── Gate-T verdict ───────────────────────────────────────────────────


def _seed_scorecard(jt, root: Path, comet_mean: float, qwen_mean: float, n: int = 5) -> Path:
    """Write a minimal scorecard dir with the given mean targets so
    the gate logic can read it back."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "summary.json").write_text(
        json.dumps(
            {
                "meeting_id": "test",
                "tag": "synthetic",
                "segments": n,
                "cometkiwi": {"mean": comet_mean, "stdev": 0.0, "coverage": n, "total": n},
                "qwen_local": {
                    "axes": {
                        a: {"mean": qwen_mean, "stdev": 0.0, "n": n}
                        for a in ("faithfulness", "fluency", "terminology", "usability")
                    },
                    "overall_mean": qwen_mean,
                    "coverage": n,
                    "total": n,
                },
                "thresholds": jt.GATE_T_THRESHOLDS,
            }
        )
    )
    (root / "cometkiwi.jsonl").write_text(
        "\n".join(json.dumps({"segment_id": f"s{i}", "score": comet_mean}) for i in range(n))
    )
    (root / "qwen-local.jsonl").write_text(
        "\n".join(
            json.dumps(
                {
                    "segment_id": f"s{i}",
                    "scores": {
                        "faithfulness": qwen_mean,
                        "fluency": qwen_mean,
                        "terminology": qwen_mean,
                        "usability": qwen_mean,
                        "notes": "",
                    },
                }
            )
            for i in range(n)
        )
    )
    return root


def test_gate_t_passes_when_both_floors_met_and_no_regressions(jt, tmp_path):
    base = _seed_scorecard(jt, tmp_path / "base", comet_mean=0.50, qwen_mean=6.0)
    cand = _seed_scorecard(jt, tmp_path / "cand", comet_mean=0.55, qwen_mean=7.0)
    v = jt.gate_t_verdict(base, cand)
    assert v["verdict"] == "PASS"
    assert v["comet_kiwi_mean_delta"] == pytest.approx(0.05)
    assert v["rubric_mean_delta"] == pytest.approx(1.0)


def test_gate_t_fails_when_below_comet_floor(jt, tmp_path):
    base = _seed_scorecard(jt, tmp_path / "base", comet_mean=0.50, qwen_mean=6.0)
    cand = _seed_scorecard(jt, tmp_path / "cand", comet_mean=0.51, qwen_mean=7.0)
    v = jt.gate_t_verdict(base, cand)
    assert v["verdict"] == "FAIL"
    assert v["passes_comet_floor"] is False
    assert v["passes_qwen_floor"] is True


def test_gate_t_fails_when_below_rubric_floor(jt, tmp_path):
    base = _seed_scorecard(jt, tmp_path / "base", comet_mean=0.50, qwen_mean=6.0)
    cand = _seed_scorecard(jt, tmp_path / "cand", comet_mean=0.60, qwen_mean=6.2)
    v = jt.gate_t_verdict(base, cand)
    assert v["verdict"] == "FAIL"
    assert v["passes_comet_floor"] is True
    assert v["passes_qwen_floor"] is False


def test_gate_t_fails_on_per_segment_regression(jt, tmp_path):
    base = _seed_scorecard(jt, tmp_path / "base", comet_mean=0.50, qwen_mean=6.0)
    cand = _seed_scorecard(jt, tmp_path / "cand", comet_mean=0.60, qwen_mean=7.0)
    # Inject one segment that regressed > 0.10 COMET.
    cand_comet = (cand / "cometkiwi.jsonl").read_text().splitlines()
    cand_comet[0] = json.dumps({"segment_id": "s0", "score": 0.30})
    (cand / "cometkiwi.jsonl").write_text("\n".join(cand_comet))
    v = jt.gate_t_verdict(base, cand)
    assert v["verdict"] == "FAIL"
    assert len(v["comet_per_segment_regressions"]) == 1
    assert v["comet_per_segment_regressions"][0]["segment_id"] == "s0"


# ─── CLI: external-judge consent gate ─────────────────────────────────


def test_score_cli_external_without_consent_env_refuses(jt, tmp_path, monkeypatch):
    """--allow-external-judges without the consent env must fail
    before any external API is called."""
    journal = tmp_path / "j.jsonl"
    journal.write_text(
        json.dumps(
            {
                "segment_id": "s1",
                "revision": 1,
                "text": "x",
                "language": "ja",
                "start_ms": 0,
                "end_ms": 1,
                "translation": {"text": "y", "target_language": "en"},
            }
        )
    )
    monkeypatch.delenv("SCRIBE_EXTERNAL_JUDGING_CONSENT", raising=False)
    # Mock the local judges so we never touch the network.
    monkeypatch.setattr(jt, "score_comet_kiwi", lambda segs: [None] * len(segs))
    monkeypatch.setattr(jt, "score_qwen_local", lambda segs, translate_url=None: [None] * len(segs))

    import argparse

    ns = argparse.Namespace(
        journal=str(journal),
        meeting_id="abc-xyz",
        tag="exp",
        out_dir=str(tmp_path / "out"),
        translate_url="http://test",
        no_comet=True,
        no_qwen_local=True,
        allow_external_judges=True,
        no_opus=False,
        no_codex=False,
        glossary_file=None,
        attendees_file=None,
    )
    rc = jt.cmd_score(ns)
    assert rc == 1


def test_score_cli_external_with_wrong_consent_refuses(jt, tmp_path, monkeypatch):
    """Consent env value must match the --meeting-id exactly."""
    journal = tmp_path / "j.jsonl"
    journal.write_text(
        json.dumps(
            {
                "segment_id": "s1",
                "revision": 1,
                "text": "x",
                "language": "ja",
                "start_ms": 0,
                "end_ms": 1,
                "translation": {"text": "y", "target_language": "en"},
            }
        )
    )
    monkeypatch.setenv("SCRIBE_EXTERNAL_JUDGING_CONSENT", "some-other-meeting")
    monkeypatch.setattr(jt, "score_comet_kiwi", lambda segs: [None] * len(segs))
    monkeypatch.setattr(jt, "score_qwen_local", lambda segs, translate_url=None: [None] * len(segs))

    import argparse

    ns = argparse.Namespace(
        journal=str(journal),
        meeting_id="abc-xyz",
        tag="exp",
        out_dir=str(tmp_path / "out"),
        translate_url="http://test",
        no_comet=True,
        no_qwen_local=True,
        allow_external_judges=True,
        no_opus=False,
        no_codex=False,
        glossary_file=None,
        attendees_file=None,
    )
    rc = jt.cmd_score(ns)
    assert rc == 1


def test_freeze_baseline_emits_fixture_with_bottom_decile(jt, tmp_path):
    """`freeze-baseline` reads a scorecard dir + emits a compact
    fixture with rubric means + bottom-decile segments. Used by Phase
    0.5 to pin ee0498cc's reference, then by future waves as the
    A/B target."""
    scorecard = tmp_path / "card"
    scorecard.mkdir()
    (scorecard / "summary.json").write_text(
        json.dumps(
            {
                "tag": "baseline-production",
                "scored_at_utc": "2026-05-22T03:46:13Z",
                "journal_sha256": "deadbeef",
                "segments": 10,
                "judges_used": ["qwen-local"],
                "cometkiwi": {"mean": 0.0, "coverage": 0, "total": 10},
                "qwen_local": {
                    "axes": {
                        a: {"mean": 7.0, "stdev": 1.0, "n": 10}
                        for a in ("faithfulness", "fluency", "terminology", "usability")
                    },
                    "overall_mean": 7.0,
                    "coverage": 10,
                    "total": 10,
                },
            }
        )
    )
    # 10 segments with progressively worse mean scores so the bottom
    # decile lands on s0.
    (scorecard / "qwen-local.jsonl").write_text(
        "\n".join(
            json.dumps(
                {
                    "segment_id": f"s{i}",
                    "scores": {
                        "faithfulness": float(i),
                        "fluency": float(i),
                        "terminology": float(i),
                        "usability": float(i),
                        "notes": "",
                    },
                }
            )
            for i in range(10)
        )
    )

    import argparse

    out = tmp_path / "fixture.json"
    ns = argparse.Namespace(
        scorecard_dir=str(scorecard),
        meeting_id="m-test",
        snapshot="2026-05-22T03-04-22__baseline-production",
        out=str(out),
    )
    rc = jt.cmd_freeze_baseline(ns)
    assert rc == 0
    fixture = json.loads(out.read_text())
    assert fixture["meeting_id"] == "m-test"
    assert fixture["segments"] == 10
    assert fixture["rubric_means"]["overall"] == 7.0
    assert fixture["frozen_snapshot"] == "2026-05-22T03-04-22__baseline-production"
    assert fixture["cometkiwi_status"].startswith("skipped")
    # bottom decile of 10 segments = 1; should be s0 (mean=0).
    assert len(fixture["bottom_decile_segments"]) == 1
    assert fixture["bottom_decile_segments"][0]["segment_id"] == "s0"


def test_score_cli_runs_local_only_by_default(jt, tmp_path, monkeypatch):
    journal = tmp_path / "j.jsonl"
    journal.write_text(
        json.dumps(
            {
                "segment_id": "s1",
                "revision": 1,
                "text": "x",
                "language": "ja",
                "start_ms": 0,
                "end_ms": 1,
                "translation": {"text": "y", "target_language": "en"},
            }
        )
    )
    monkeypatch.setattr(jt, "score_comet_kiwi", lambda segs: [0.42] * len(segs))
    monkeypatch.setattr(
        jt,
        "score_qwen_local",
        lambda segs, translate_url=None: (
            [
                {
                    "faithfulness": 7,
                    "fluency": 7,
                    "terminology": 7,
                    "usability": 7,
                    "notes": "",
                }
            ]
            * len(segs)
        ),
    )

    import argparse

    out_dir = tmp_path / "out"
    ns = argparse.Namespace(
        journal=str(journal),
        meeting_id="abc-xyz",
        tag="baseline",
        out_dir=str(out_dir),
        translate_url="http://test",
        no_comet=False,
        no_qwen_local=False,
        allow_external_judges=False,
        no_opus=False,
        no_codex=False,
        glossary_file=None,
        attendees_file=None,
    )
    rc = jt.cmd_score(ns)
    assert rc == 0
    summary = json.loads((out_dir / "summary.json").read_text())
    assert "cometkiwi" in summary
    assert "qwen_local" in summary
    assert "opus" not in summary
    assert "codex" not in summary
    assert summary["judges_used"] == ["cometkiwi", "qwen-local"]
    assert summary["cometkiwi"]["mean"] == pytest.approx(0.42)


def test_redactor_short_person_cannot_corrupt_longer_org_term(jt):
    """Cross-group ordering: a short attendee name that is a substring of
    a longer glossary term must not fire first and mangle it. Old bug:
    persons were inserted before orgs regardless of length, so person
    "Ed" turned org "PowerEdge" into "PowerPERSON_1ge" and most of the
    supposedly-redacted term left the box unredacted."""
    redact_fn, _table, _sha = jt.build_redactor(
        attendees=["Ed"],
        glossary_keys=["PowerEdge"],
    )
    seg = jt.Segment(
        segment_id="s",
        source_lang="ja",
        source_text="EdさんがPowerEdgeの件を話した。",
        target_lang="en",
        candidate_translation="Ed talked about the PowerEdge servers.",
    )
    red = redact_fn(seg)
    assert "PowerEdge" not in red.redacted_candidate
    assert "Edge" not in red.redacted_candidate
    assert "TERM_1" in red.redacted_candidate
    assert "PERSON_1" in red.redacted_candidate
    # And the standalone person still redacts.
    assert not red.redacted_candidate.startswith("Ed ")


def test_redactor_name_in_both_groups_stays_person(jt):
    """A string listed as both attendee and glossary key keeps the
    PERSON label, matching the old dedup rule."""
    _fn, table, _sha = jt.build_redactor(attendees=["Dell"], glossary_keys=["Dell"])
    assert table["Dell"] == "PERSON_1"
