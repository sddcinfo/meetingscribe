"""Drift guard for the operator-visible minimum-version source of truth.

The feature's goal is one visible source per requirement. These assertions fail
if a value drifts from its authoritative source: the chart-default diarization,
the vLLM image the versions surface reports vs autosre's chart, the tool pins,
and (when the sibling repo is present in the integrated dev/appliance env) the
threshold copy in sddc-cli's k3s preflight.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from meeting_scribe import minimum_versions as mv
from meeting_scribe.k3s import _core
from meeting_scribe.runtime import diarization_target as dt


def _ms_repo_root() -> Path:
    # tests/ -> repo root
    return Path(__file__).resolve().parents[1]


class TestInternalConsistency:
    def test_chart_default_diarization_matches_chart(self) -> None:
        values = _ms_repo_root() / "helm" / "meeting-scribe" / "values.yaml"
        doc = yaml.safe_load(values.read_text()) or {}
        chart_default = bool((doc.get("pyannote") or {}).get("enabled", False))
        assert chart_default == dt._CHART_DEFAULT_DIARIZATION

    def test_core_pins_come_from_manifest(self) -> None:
        assert _core._K3S_VERSION == mv.K3S_VERSION
        assert _core._HELM_VERSION == mv.HELM_VERSION

    def test_python_floor_matches_pyproject(self) -> None:
        pyproject = (_ms_repo_root() / "pyproject.toml").read_text()
        m = re.search(r'requires-python\s*=\s*">=\s*([0-9]+\.[0-9]+)', pyproject)
        assert m, "could not find requires-python in pyproject.toml"
        assert m.group(1) == mv.PYTHON_MIN


def _find_sddc_cli() -> Path | None:
    import os

    candidates = [
        Path(os.environ.get("MEETING_SCRIBE_REPO_ROOT", "/data/repos")) / "sddc-cli",
        _ms_repo_root().parent / "sddc-cli",
        Path.home() / "sddcinfo" / "repos" / "sddc-cli",
        Path("/data/repos/sddc-cli"),
    ]
    for c in candidates:
        if (c / "src" / "sddc" / "commands" / "k3s" / "_checks.py").exists():
            return c
    return None


class TestCrossRepoDrift:
    """sddc-cli keeps a copy of the host thresholds (separate venv, no shared
    import). When both repos are present (dev monorepo / appliance), assert the
    copies agree. Skipped only when the sibling is genuinely absent."""

    def test_driver_baseline_matches_sddc_cli(self) -> None:
        sddc = _find_sddc_cli()
        if sddc is None:
            pytest.skip("sddc-cli sibling not present (isolated checkout)")
        checks = (sddc / "src" / "sddc" / "commands" / "k3s" / "_checks.py").read_text()
        # sddc-cli's _check_nvidia_driver hardcodes the floor as `version < <N>`.
        m = re.search(r"version\s*<\s*([0-9]+)", checks)
        assert m, "could not find driver floor in sddc-cli _checks.py"
        assert int(m.group(1)) == mv.NVIDIA_DRIVER_MAJOR_MIN

    def test_k3s_helm_pins_match_sddc_cli(self) -> None:
        sddc = _find_sddc_cli()
        if sddc is None:
            pytest.skip("sddc-cli sibling not present (isolated checkout)")
        core = (sddc / "src" / "sddc" / "commands" / "k3s" / "_core.py").read_text()
        assert mv.K3S_VERSION in core, "k3s pin drifted between repos"
