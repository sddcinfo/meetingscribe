"""Phase 5: the HF-token gate (hf_probe.ensure_hf_token).

A token is REQUIRED only when diarization (gated pyannote models) is enabled; on
a non-interactive box with diarization on and no token it must fail EARLY with
the accept links, never deep inside the model pull. Open-weight-only installs
proceed without a token.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import click
import pytest

from meeting_scribe.cli import hf_probe

_GATED = ["pyannote/speaker-diarization-3.1", "pyannote/segmentation-3.0"]


def _report(*, ok=False, network=False):
    return SimpleNamespace(
        ok=ok,
        has_only_network_failures=network,
        render=lambda: "[report]",
    )


def test_required_and_missing_fails_early_with_links(monkeypatch):
    monkeypatch.delenv("HF_TOKEN", raising=False)
    with (
        patch.object(hf_probe, "all_model_ids", return_value=_GATED),
        patch.object(hf_probe, "_read_token_from_env_file", return_value=""),
        pytest.raises(click.ClickException, match="HF_TOKEN is required"),
    ):
        hf_probe.ensure_hf_token(enable_diarization=True, interactive=False)


def test_missing_token_ok_when_no_diarization(monkeypatch):
    monkeypatch.delenv("HF_TOKEN", raising=False)
    with (
        patch.object(hf_probe, "all_model_ids", return_value=_GATED),
        patch.object(hf_probe, "_read_token_from_env_file", return_value=""),
    ):
        hf_probe.ensure_hf_token(enable_diarization=False, interactive=False)  # no raise


def test_valid_token_persists(monkeypatch):
    monkeypatch.setenv("HF_TOKEN", "hf_good")
    persisted: list[str] = []
    with (
        patch.object(hf_probe, "all_model_ids", return_value=_GATED),
        patch.object(hf_probe, "validate_hf_access", return_value=_report(ok=True)),
        patch.object(hf_probe, "_persist_token_to_env", side_effect=persisted.append),
    ):
        hf_probe.ensure_hf_token(enable_diarization=True, interactive=False)
    assert persisted == ["hf_good"]


def test_bad_token_required_raises(monkeypatch):
    monkeypatch.setenv("HF_TOKEN", "hf_bad")
    with (
        patch.object(hf_probe, "all_model_ids", return_value=_GATED),
        patch.object(hf_probe, "validate_hf_access", return_value=_report(ok=False)),
        pytest.raises(click.ClickException, match="failed validation"),
    ):
        hf_probe.ensure_hf_token(enable_diarization=True, interactive=False)


def test_network_failure_saves_unverified(monkeypatch):
    monkeypatch.setenv("HF_TOKEN", "hf_maybe")
    persisted: list[str] = []
    with (
        patch.object(hf_probe, "all_model_ids", return_value=_GATED),
        patch.object(hf_probe, "validate_hf_access", return_value=_report(network=True)),
        patch.object(hf_probe, "_persist_token_to_env", side_effect=persisted.append),
    ):
        hf_probe.ensure_hf_token(enable_diarization=True, interactive=False)
    assert persisted == ["hf_maybe"]
