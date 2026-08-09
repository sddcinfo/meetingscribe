"""Tests for the deep meeting-analysis core."""

from __future__ import annotations

import json

from meeting_scribe.analysis import analyze_meeting, render_markdown


def _write_journal(meeting_dir, rows):
    (meeting_dir / "journal.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8"
    )


def _seg(sid, start, end, lang, text, speaker=None, tr=None, **extra):
    row = {
        "segment_id": sid,
        "revision": 0,
        "is_final": True,
        "start_ms": start,
        "end_ms": end,
        "language": lang,
        "text": text,
        "speakers": [speaker] if speaker else [],
        "translation": tr,
    }
    row.update(extra)
    return row


def test_overview_and_homophone_and_redaction(tmp_path):
    rows = [
        _seg("a", 0, 4000, "en", "PowerStore is a new class of modern storage."),
        _seg(
            "b",
            4000,
            8000,
            "ja",
            "これをあの性的に最初にやっ。",
            tr={
                "status": "done",
                "text": "Let's do the sexual one first.",
                "target_language": "en",
            },
        ),
    ]
    _write_journal(tmp_path, rows)
    report = analyze_meeting(tmp_path)

    assert report["overview"]["segments"] == 2
    assert report["overview"]["language_counts"] == {"en": 1, "ja": 1}
    # the 性的 homophone is surfaced with its likely intended reading
    homs = report["findings"]["homophone_risks"]
    assert homs and homs[0]["likely_intended"] == "静的"
    # both the source 性的 and the translated "sexual" are counted as redactions
    assert report["findings"]["redactions_total"] >= 2

    md = render_markdown(report)
    assert "Meeting analysis" in md
    # the rendered report must not leak the banned source/translated terms
    assert "sexual" not in md
    # but the homophone finding (an ASR-quality signal) is shown deliberately
    assert "静的" in md


def test_speaker_rollup_and_interpreter_detection(tmp_path):
    rows = []
    # 12 short, strictly-alternating EN<->JA turns inside one 5-min window
    spk_en = {"cluster_id": 1, "seq_index": 1, "display_name": "Presenter"}
    spk_ja = {"cluster_id": 2, "seq_index": 2, "display_name": "Interpreter"}
    # Presenter speaks EN; interpreter renders in JA, then renders the JA
    # speaker's turns back into EN, so the interpreter uses BOTH languages.
    for i in range(12):
        lang = "en" if i % 2 == 0 else "ja"
        who = spk_en if lang == "en" else spk_ja
        rows.append(_seg(f"s{i}", i * 4000, i * 4000 + 3500, lang, f"turn {i}", speaker=who))
    for j in range(4):
        rows.append(
            _seg(
                f"e{j}",
                50000 + j * 4000,
                50000 + j * 4000 + 3500,
                "en",
                f"render {j}",
                speaker=spk_ja,
            )
        )
    _write_journal(tmp_path, rows)
    (tmp_path / "detected_speakers.json").write_text(
        json.dumps(
            [
                {"display_name": "Presenter", "seq_index": 1, "cluster_id": 1},
                {"display_name": "Interpreter", "seq_index": 2, "cluster_id": 2},
            ]
        ),
        encoding="utf-8",
    )
    report = analyze_meeting(tmp_path)

    assert report["diarized"] is True
    assert len(report["speakers"]) == 2
    assert report["interpreter_sections"], "expected a consecutive-interpretation window"
    assert report["interpreter_speaker"] == "Interpreter"


def test_not_diarized_is_graceful(tmp_path):
    _write_journal(tmp_path, [_seg("a", 0, 4000, "en", "hello")])
    report = analyze_meeting(tmp_path)
    assert report["diarized"] is False
    assert "no diarization data" in render_markdown(report).lower()
