"""Pull-models robustness: a gated 403 becomes a clean, actionable error (never a
raw traceback that segfaults under Python 3.14), a partial pull is caught by the
offline-resolution check at the source, and verify-models reports per-model.
"""

from __future__ import annotations

import huggingface_hub
import pytest
from click.testing import CliRunner
from huggingface_hub.errors import GatedRepoError

from meeting_scribe.cli import cli
from meeting_scribe.infra import containers


class TestVerifyOfflineResolves:
    def test_ok_when_snapshot_resolves(self, monkeypatch) -> None:
        monkeypatch.setattr(huggingface_hub, "snapshot_download", lambda **kw: "/hub/snap")
        ok, detail = containers.verify_offline_resolves("Qwen/X", "/data/huggingface/hub")
        assert ok and detail == "complete"

    def test_not_ok_when_missing(self, monkeypatch) -> None:
        def _boom(**kw):
            raise FileNotFoundError("no local snapshot")

        monkeypatch.setattr(huggingface_hub, "snapshot_download", _boom)
        ok, detail = containers.verify_offline_resolves("Qwen/X", "/data/huggingface/hub")
        assert not ok and "FileNotFoundError" in detail


class TestPullModelsLocalErrorHandling:
    def test_gated_becomes_actionable_modelpullerror(self, monkeypatch, tmp_path) -> None:
        def _gated(**kw):
            # Build a bare GatedRepoError instance (its __init__ wants an httpx
            # response we don't have); identity is what the except clause matches.
            raise GatedRepoError.__new__(GatedRepoError)

        monkeypatch.setattr(huggingface_hub, "snapshot_download", _gated)
        with pytest.raises(containers.ModelPullError) as ei:
            containers._pull_models_local(["pyannote/x"], str(tmp_path), "hf_tok")
        assert ei.value.kind == "gated"
        assert "huggingface.co/pyannote/x" in ei.value.hint
        assert "--no-include-diarization" in ei.value.hint

    def test_incomplete_pull_caught_at_source(self, monkeypatch, tmp_path) -> None:
        # Download "succeeds" but the offline resolution check fails -> incomplete.
        monkeypatch.setattr(huggingface_hub, "snapshot_download", lambda **kw: "/snap")
        monkeypatch.setattr(
            containers, "verify_offline_resolves", lambda m, h: (False, "LocalEntryNotFoundError")
        )
        with pytest.raises(containers.ModelPullError) as ei:
            containers._pull_models_local(["Qwen/X"], str(tmp_path), None)
        assert ei.value.kind == "incomplete"

    def test_clean_pull_verifies_and_returns(self, monkeypatch, tmp_path) -> None:
        monkeypatch.setattr(huggingface_hub, "snapshot_download", lambda **kw: "/snap")
        monkeypatch.setattr(containers, "verify_offline_resolves", lambda m, h: (True, "complete"))
        containers._pull_models_local(["Qwen/X"], str(tmp_path), None)  # must not raise


class TestVerifyModelsCommand:
    def test_reports_missing_and_exits_nonzero(self, monkeypatch) -> None:
        monkeypatch.setattr(
            "meeting_scribe.infra.containers.verify_offline_resolves",
            lambda m, h: (m != "bad/model", "missing" if m == "bad/model" else "complete"),
        )
        res = CliRunner().invoke(cli, ["gb10", "verify-models", "good/model", "bad/model"])
        assert res.exit_code == 1
        assert "MISSING" in res.output

    def test_all_present_exits_zero(self, monkeypatch) -> None:
        monkeypatch.setattr(
            "meeting_scribe.infra.containers.verify_offline_resolves",
            lambda m, h: (True, "complete"),
        )
        res = CliRunner().invoke(cli, ["gb10", "verify-models", "--json", "good/model"])
        assert res.exit_code == 0
        assert '"ok": true' in res.output
