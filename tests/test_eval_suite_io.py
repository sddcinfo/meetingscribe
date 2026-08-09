"""Tests for the eval-suite artifact writer guard + matrix parse.

The guard is the runtime enforcement that no transcript/translation text is ever
written inside the repo worktree. Synthetic data only.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from benchmarks.eval_suite import artifact_io as io


def test_refuses_sensitive_under_repo():
    target = io.repo_root() / "benchmarks" / "results" / "eval_suite" / "x.json"
    with pytest.raises(io.SensitiveWriteRefused):
        io.write_json(target, {"examples": [{"text": "verbatim transcript line"}]})


def test_allows_textfree_aggregate_under_repo(tmp_path, monkeypatch):
    # A numbers-only object is fine even under the repo.
    target = io.repo_root() / "benchmarks" / "results" / "eval_suite" / "agg.json"
    try:
        io.write_json(target, {"fragment": {"rate": 0.12, "count": 3}})
        assert target.exists()
    finally:
        if target.exists():
            target.unlink()


def test_offrepo_sensitive_is_allowed(tmp_path):
    target = tmp_path / "raw.json"  # tmp_path is off-repo
    io.write_json(target, {"examples": [{"text": "verbatim"}], "source_en": "hi"})
    assert target.exists()


def test_contains_sensitive_detects_nested():
    assert io.contains_sensitive({"a": {"b": [{"reference_ja": "x"}]}}) == "reference_ja"
    assert io.contains_sensitive({"rate": 0.1, "count": 2}) is None
    # empty sensitive values do not trip the guard
    assert io.contains_sensitive({"text": ""}) is None


def test_matrix_yaml_parses_and_has_all_variants():
    matrix = yaml.safe_load((Path(io.__file__).parent / "matrix.yaml").read_text())
    assert "baseline" in matrix
    ids = {v["id"] for v in matrix["variants"]}
    for expected in (
        "v1_vad_segmentation",
        "v2_context_mt",
        "v3a_global_lang",
        "v3b_perspeaker_lang",
        "v4a_speaker_artifacts",
        "v4b_speaker_summary",
        "v5_meeting_start",
        "v6_interpreter_mode",
    ):
        assert expected in ids
    # every variant must declare an exec_path and a stage
    for v in matrix["variants"]:
        assert v["exec_path"] in (
            "live-replay",
            "reprocess",
            "summary-only",
            "speaker-artifact",
            "translate-only",
        )
        assert v["stage"] in ("asr", "translate", "summary")
