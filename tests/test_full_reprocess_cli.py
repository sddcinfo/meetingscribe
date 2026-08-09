"""CLI surface for ``meeting-scribe full-reprocess`` - Phase 0.2a.

Pins the new determinism flags (``--asr-temperature``,
``--translate-temperature``, ``--seed``) so a future refactor can't
silently drop them and invalidate the JA↔EN translation-quality plan's
A/B baselines.

Doesn't exercise the full reprocess pipeline (that needs a live vLLM
stack); just confirms flag wiring + propagation into
``reprocess_meeting()``'s call args.
"""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


def test_full_reprocess_help_lists_determinism_flags(runner) -> None:
    """All three plumbed flags must appear in --help so operators
    running A/B experiments can discover them."""
    from meeting_scribe.cli import cli

    result = runner.invoke(cli, ["full-reprocess", "--help"])
    assert result.exit_code == 0, result.output
    assert "--asr-temperature" in result.output
    assert "--translate-temperature" in result.output
    assert "--seed" in result.output


def test_full_reprocess_forwards_seed_and_temperatures(runner, tmp_path, monkeypatch) -> None:
    """End-to-end: passing ``--seed 42 --asr-temperature 0.0
    --translate-temperature 0.05`` lands those exact values in the
    ``reprocess_meeting`` call. We intercept the function call to
    avoid spinning up vLLM / diarize / etc."""
    from meeting_scribe.cli import cli

    # Build a minimal meeting dir that survives the early existence checks.
    meeting_id = "abc-determinism"
    mdir = tmp_path / "meetings" / meeting_id
    (mdir / "audio").mkdir(parents=True)
    # 1 second of silent PCM so duration_s computes without error.
    (mdir / "audio" / "recording.pcm").write_bytes(b"\x00\x00" * 16000)
    (mdir / "meta.json").write_text(
        json.dumps(
            {
                "meeting_id": meeting_id,
                "state": "complete",
                "language_pair": ["en", "ja"],
            }
        )
    )

    monkeypatch.setenv("SCRIBE_MEETINGS_DIR", str(tmp_path / "meetings"))

    captured_kwargs: dict = {}

    async def fake_reprocess_meeting(_meeting_dir, _storage, **kwargs):
        captured_kwargs.update(kwargs)
        return {
            "segments": 0,
            "translated": 0,
            "speakers": 0,
            "has_summary": False,
        }

    monkeypatch.setattr(
        "meeting_scribe.reprocess.reprocess_meeting",
        fake_reprocess_meeting,
    )

    result = runner.invoke(
        cli,
        [
            "full-reprocess",
            "-m",
            meeting_id,
            "--asr-temperature",
            "0.0",
            "--translate-temperature",
            "0.05",
            "--seed",
            "42",
        ],
    )
    assert result.exit_code == 0, result.output

    assert captured_kwargs["asr_temperature"] == 0.0
    assert captured_kwargs["translate_temperature"] == 0.05
    assert captured_kwargs["seed"] == 42


def test_full_reprocess_default_determinism_args_preserve_prior_behaviour(
    runner, tmp_path, monkeypatch
) -> None:
    """No-flag invocations must keep the prior defaults
    (asr_temperature=0.01, translate_temperature=0.1, seed=None) so old
    benchmarks remain comparable."""
    from meeting_scribe.cli import cli

    meeting_id = "abc-defaults"
    mdir = tmp_path / "meetings" / meeting_id
    (mdir / "audio").mkdir(parents=True)
    (mdir / "audio" / "recording.pcm").write_bytes(b"\x00\x00" * 16000)
    (mdir / "meta.json").write_text(
        json.dumps(
            {
                "meeting_id": meeting_id,
                "state": "complete",
                "language_pair": ["en", "ja"],
            }
        )
    )

    monkeypatch.setenv("SCRIBE_MEETINGS_DIR", str(tmp_path / "meetings"))

    captured_kwargs: dict = {}

    async def fake_reprocess_meeting(_meeting_dir, _storage, **kwargs):
        captured_kwargs.update(kwargs)
        return {
            "segments": 0,
            "translated": 0,
            "speakers": 0,
            "has_summary": False,
        }

    monkeypatch.setattr(
        "meeting_scribe.reprocess.reprocess_meeting",
        fake_reprocess_meeting,
    )

    result = runner.invoke(cli, ["full-reprocess", "-m", meeting_id])
    assert result.exit_code == 0, result.output

    assert captured_kwargs["asr_temperature"] == 0.01
    assert captured_kwargs["translate_temperature"] == 0.1
    assert captured_kwargs["seed"] is None
