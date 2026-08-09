"""Tests for the public ``meeting-scribe k3s`` lifecycle group.

These exercise the Click wiring + orchestration logic with all subprocess /
cluster interactions mocked - no live k3s required.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import click
from click.testing import CliRunner

from meeting_scribe import cluster_ips
from meeting_scribe.cli import cli
from meeting_scribe.k3s import _core, git_sync

# --------------------------------------------------------------------------
# group registration + surface
# --------------------------------------------------------------------------


class TestK3sGroup:
    def test_registered(self) -> None:
        assert "k3s" in cli.commands
        sub = cli.commands["k3s"].commands
        for verb in ("install", "images-load", "deploy", "enable", "status"):
            assert verb in sub, f"missing k3s subcommand: {verb}"

    def test_deploy_help_lists_stacks(self) -> None:
        result = CliRunner().invoke(cli, ["k3s", "deploy", "--help"])
        assert result.exit_code == 0
        assert (
            "meeting-scribe" in result.output
            and "autosre" in result.output
            and "all" in result.output
        )


# --------------------------------------------------------------------------
# deploy stack selection
# --------------------------------------------------------------------------


class TestDeploy:
    def test_stack_all_gates_shared_then_scribe(self) -> None:
        with (
            patch("meeting_scribe.cli.k3s._activate_shared_mode") as shared,
            patch("meeting_scribe.cli.k3s._deploy_meeting_scribe") as ms,
        ):
            result = CliRunner().invoke(cli, ["k3s", "deploy", "--stack", "all"])
        assert result.exit_code == 0, result.output
        shared.assert_called_once()  # GPU gated to shared first
        ms.assert_called_once()

    def test_stack_meeting_scribe_gates_shared(self) -> None:
        with (
            patch("meeting_scribe.cli.k3s._activate_shared_mode") as shared,
            patch("meeting_scribe.cli.k3s._deploy_meeting_scribe"),
        ):
            result = CliRunner().invoke(cli, ["k3s", "deploy", "--stack", "meeting-scribe"])
        assert result.exit_code == 0, result.output
        shared.assert_called_once()

    def test_stack_autosre_shared_default(self) -> None:
        with (
            patch("meeting_scribe.cli.k3s._deploy_autosre") as au,
            patch("meeting_scribe.cli.k3s._record_gpu_profile") as rec,
            patch("meeting_scribe.cli.k3s._activate_dedicated_mode") as ded,
        ):
            result = CliRunner().invoke(cli, ["k3s", "deploy", "--stack", "autosre"])
        assert result.exit_code == 0, result.output
        au.assert_called_once_with(_core.DEFAULT_DEPLOY_WAIT_TIMEOUT, profile="shared")
        ded.assert_not_called()
        rec.assert_called_once()

    def test_stack_autosre_dedicated_gates_autoswe(self) -> None:
        with (
            patch("meeting_scribe.cli.k3s._activate_dedicated_mode") as ded,
            patch("meeting_scribe.cli.k3s._deploy_autosre") as au,
        ):
            result = CliRunner().invoke(
                cli, ["k3s", "deploy", "--stack", "autosre", "--profile", "dedicated"]
            )
        assert result.exit_code == 0, result.output
        ded.assert_called_once()
        au.assert_not_called()  # dedicated path goes through _activate_dedicated_mode

    def test_meeting_scribe_missing_chart_errors(self, tmp_path: Path) -> None:
        with (
            patch("meeting_scribe.cli.k3s._activate_shared_mode"),
            patch("meeting_scribe.cli.k3s._core._helm_chart_path", return_value=tmp_path / "nope"),
        ):
            result = CliRunner().invoke(cli, ["k3s", "deploy", "--stack", "meeting-scribe"])
        assert result.exit_code != 0
        assert "Helm chart not found" in result.output

    def test_enable_diarization_requires_token(self, tmp_path: Path) -> None:
        chart = tmp_path / "helm" / "meeting-scribe"
        chart.mkdir(parents=True)
        with (
            patch("meeting_scribe.cli.k3s._activate_shared_mode"),
            patch("meeting_scribe.cli.k3s._core._helm_chart_path", return_value=chart),
            patch.dict("os.environ", {}, clear=False),
        ):
            import os

            os.environ.pop("HF_TOKEN", None)
            result = CliRunner().invoke(
                cli, ["k3s", "deploy", "--stack", "meeting-scribe", "--enable-diarization"]
            )
        assert result.exit_code != 0
        assert "HF_TOKEN" in result.output


class TestGpuProfileGate:
    def test_activate_shared_redeploys_when_dedicated(self) -> None:
        from meeting_scribe.cli import k3s as k3smod

        with (
            patch("meeting_scribe.cli.k3s._stop_autoswe"),
            patch("meeting_scribe.cli.k3s._live_autosre_gpu_util", return_value="0.80"),
            patch("meeting_scribe.cli.k3s._deploy_autosre") as au,
            patch("meeting_scribe.cli.k3s._record_gpu_profile") as rec,
        ):
            k3smod._activate_shared_mode(300)
        au.assert_called_once_with(300, profile="shared")
        rec.assert_called_once_with("shared", "meeting-scribe")

    def test_activate_shared_skips_redeploy_when_already_shared(self) -> None:
        from meeting_scribe.cli import k3s as k3smod

        with (
            patch("meeting_scribe.cli.k3s._stop_autoswe"),
            patch(
                "meeting_scribe.cli.k3s._live_autosre_gpu_util",
                return_value=k3smod._SHARED_GPU_UTIL,
            ),
            patch("meeting_scribe.cli.k3s._deploy_autosre") as au,
            patch("meeting_scribe.cli.k3s._record_gpu_profile"),
        ):
            k3smod._activate_shared_mode(300)
        au.assert_not_called()  # already shared → no 35B reload

    def test_activate_dedicated_scales_scribe_down(self) -> None:
        from meeting_scribe.cli import k3s as k3smod

        with (
            patch("meeting_scribe.cli.k3s._scale_scribe_down") as scale,
            patch("meeting_scribe.cli.k3s._deploy_autosre") as au,
            patch("meeting_scribe.cli.k3s._record_gpu_profile") as rec,
            patch("meeting_scribe.cli.k3s._start_autoswe") as start,
        ):
            k3smod._activate_dedicated_mode(300)
        scale.assert_called_once()
        au.assert_called_once_with(300, profile="dedicated")
        rec.assert_called_once_with("dedicated", "autoswe")
        start.assert_called_once()  # dedicated hands the freed GPU to the orchestrator


# --------------------------------------------------------------------------
# image-discovery render args (resolve_deploy_inputs)
# --------------------------------------------------------------------------


class TestResolveDeployInputs:
    def test_autosre_discovery_disables_preempt(self) -> None:
        """Image DISCOVERY must render the autosre chart with preempt OFF: that
        template hard-fails without its --set-file patch (supplied only on the
        real deploy path), and it carries no images, so disabling it keeps the
        discovered image set intact while letting `helm template` succeed.
        Regression for the customer-box `images-pull` failure (2026-06-12)."""
        from meeting_scribe.cli.k3s import resolve_deploy_inputs

        inputs = resolve_deploy_inputs("autosre")
        joined = " ".join(inputs.render_args)
        assert "vllm.preempt.enabled=false" in joined

    def test_meeting_scribe_discovery_has_no_preempt_arg(self) -> None:
        from meeting_scribe.cli.k3s import resolve_deploy_inputs

        inputs = resolve_deploy_inputs("meeting-scribe")
        assert "preempt" not in " ".join(inputs.render_args)


# --------------------------------------------------------------------------
# autosre deploy: operator uid + preempt --set-file
# --------------------------------------------------------------------------


class TestDeployAutosre:
    def test_uid_and_preempt_set_file(self, tmp_path: Path) -> None:
        chart = tmp_path / "helm" / "autosre"
        chart.mkdir(parents=True)
        # The preempt source lives under <repo>/autosre/backends/.
        preempt = tmp_path / "autosre" / "backends" / "vllm_priority_preempt.py"
        preempt.parent.mkdir(parents=True)
        preempt.write_text("# patch")

        captured: dict = {}

        def fake_helm(**kwargs):
            captured.update(kwargs)
            return True, "ok"

        with (
            patch("meeting_scribe.cli.k3s._core._autosre_helm_chart_path", return_value=chart),
            patch("meeting_scribe.cli.k3s._core._helm_install_chart", side_effect=fake_helm),
            # pinned-ClusterIP guard shells out to `kubectl get svc -A`; mock it so
            # this orchestration test never depends on a live k3s API (it flaked
            # under connection-refused when the runner's cluster was contended).
            patch("meeting_scribe.cli.k3s._core._ensure_pinned_clusterips"),
            patch("meeting_scribe.cli.k3s._predeploy.wait_for_rollout"),
            patch("meeting_scribe.cli.k3s._predeploy.assert_gpu_driver_baseline"),
            patch("os.getuid", return_value=1002),
            patch.dict("os.environ", {}, clear=False),
        ):
            import os

            os.environ.pop("SDDC_OPERATOR_UID", None)
            result = CliRunner().invoke(cli, ["k3s", "deploy", "--stack", "autosre"])
        assert result.exit_code == 0, result.output
        extra = captured["extra_args"]
        assert "proxy.runAsUser=1002" in extra
        assert "dropbox.fsGroup=1002" in extra
        assert f"vllm.preempt.patchPy={preempt}" in extra

    def test_missing_preempt_warns_but_deploys(self, tmp_path: Path) -> None:
        chart = tmp_path / "helm" / "autosre"
        chart.mkdir(parents=True)  # no autosre/backends/ → preempt absent
        with (
            patch("meeting_scribe.cli.k3s._core._autosre_helm_chart_path", return_value=chart),
            patch("meeting_scribe.cli.k3s._core._helm_install_chart", return_value=(True, "ok")),
            # see the sibling test: mock the live-kubectl ClusterIP guard for hermeticity.
            patch("meeting_scribe.cli.k3s._core._ensure_pinned_clusterips"),
            patch("meeting_scribe.cli.k3s._predeploy.wait_for_rollout"),
            patch("meeting_scribe.cli.k3s._predeploy.assert_gpu_driver_baseline"),
            patch("os.getuid", return_value=1000),
        ):
            result = CliRunner().invoke(cli, ["k3s", "deploy", "--stack", "autosre"])
        assert result.exit_code == 0, result.output
        assert "preempt patch not found" in result.output


# --------------------------------------------------------------------------
# enable: health gate aborts before any unit regen / restart
# --------------------------------------------------------------------------


class TestEnable:
    def test_unhealthy_endpoint_aborts(self) -> None:
        with (
            patch("meeting_scribe.cli.k3s._core._helm_pyannote_enabled", return_value=False),
            patch(
                "meeting_scribe.cli.k3s._core._health_check_endpoint",
                return_value=(False, "ConnectError"),
            ),
            patch("meeting_scribe.cli.k3s._core._reinstall_meeting_scribe_unit") as regen,
            patch("meeting_scribe.cli.k3s._core._systemd_restart_unit") as restart,
        ):
            result = CliRunner().invoke(cli, ["k3s", "enable"])
        assert result.exit_code != 0
        assert "not healthy" in result.output
        regen.assert_not_called()  # nothing regenerated when a backend is down
        restart.assert_not_called()  # and the service is never restarted

    def test_healthy_endpoints_regen_and_restart(self) -> None:
        # TTS resident (replicas > 0) so it IS health-gated alongside asr + pyannote.
        with (
            patch("meeting_scribe.cli.k3s._core._helm_pyannote_enabled", return_value=True),
            patch("meeting_scribe.cli.k3s._core._deploy_replicas", return_value=1),
            patch(
                "meeting_scribe.cli.k3s._core._health_check_endpoint",
                return_value=(True, "HTTP 200"),
            ) as health,
            patch("meeting_scribe.cli.k3s._core._reinstall_meeting_scribe_unit") as regen,
            patch(
                "meeting_scribe.cli.k3s._core._systemd_restart_unit",
                return_value=(True, ""),
            ) as restart,
        ):
            result = CliRunner().invoke(cli, ["k3s", "enable"])
        assert result.exit_code == 0, result.output
        # Probes the pinned constants: asr + tts (resident) + pyannote (enabled).
        probed = {call.args[0] for call in health.call_args_list}
        assert probed == {
            cluster_ips.K3S_ASR_URL,
            cluster_ips.K3S_TTS_URL,
            cluster_ips.K3S_DIARIZE_URL,
        }
        regen.assert_called_once()
        restart.assert_called_once()

    def test_idle_scaled_tts_skips_health_gate(self) -> None:
        # TTS idle-scaled (replicas 0, on-demand): the cutover must NOT gate on it.
        with (
            patch("meeting_scribe.cli.k3s._core._helm_pyannote_enabled", return_value=False),
            patch("meeting_scribe.cli.k3s._core._deploy_replicas", return_value=0),
            patch(
                "meeting_scribe.cli.k3s._core._health_check_endpoint",
                return_value=(True, "HTTP 200"),
            ) as health,
            patch("meeting_scribe.cli.k3s._core._reinstall_meeting_scribe_unit"),
            patch(
                "meeting_scribe.cli.k3s._core._systemd_restart_unit",
                return_value=(True, ""),
            ),
        ):
            result = CliRunner().invoke(cli, ["k3s", "enable"])
        assert result.exit_code == 0, result.output
        probed = {call.args[0] for call in health.call_args_list}
        assert probed == {cluster_ips.K3S_ASR_URL}
        assert cluster_ips.K3S_TTS_URL not in probed


# --------------------------------------------------------------------------
# images-load delegation
# --------------------------------------------------------------------------


class TestImagesLoad:
    def test_missing_console_errors(self) -> None:
        with patch("meeting_scribe.cli.k3s.shutil.which", return_value=None):
            result = CliRunner().invoke(cli, ["k3s", "images-load", "--stack", "meeting-scribe"])
        assert result.exit_code != 0
        assert "console not found" in result.output

    def test_rebuilds_then_loads_by_default(self) -> None:
        calls: list[list[str]] = []

        def rec(argv, **_k):
            calls.append(list(argv))
            return MagicMock(returncode=0)

        with (
            patch("meeting_scribe.cli.k3s.shutil.which", return_value="/usr/bin/x"),
            patch("meeting_scribe.cli.k3s.subprocess.run", side_effect=rec),
        ):
            result = CliRunner().invoke(
                cli, ["k3s", "images-load", "--stack", "autosre", "--tag", "9.9.9"]
            )
        assert result.exit_code == 0, result.output
        # default = true rebuild: build BEFORE load (the resolved console path).
        assert ["/usr/bin/x", "images", "build", "--tag", "9.9.9"] in calls
        assert ["/usr/bin/x", "images", "load", "--tag", "9.9.9"] in calls
        build_i = calls.index(["/usr/bin/x", "images", "build", "--tag", "9.9.9"])
        load_i = calls.index(["/usr/bin/x", "images", "load", "--tag", "9.9.9"])
        assert build_i < load_i

    def test_no_build_loads_only(self) -> None:
        calls: list[list[str]] = []

        def rec(argv, **_k):
            calls.append(list(argv))
            return MagicMock(returncode=0)

        with (
            patch("meeting_scribe.cli.k3s.shutil.which", return_value="/usr/bin/x"),
            patch("meeting_scribe.cli.k3s.subprocess.run", side_effect=rec),
        ):
            result = CliRunner().invoke(
                cli, ["k3s", "images-load", "--stack", "autosre", "--no-build"]
            )
        assert result.exit_code == 0, result.output
        assert not any("build" in c for c in calls)
        assert ["/usr/bin/x", "images", "load"] in calls


# --------------------------------------------------------------------------
# core helpers
# --------------------------------------------------------------------------


class TestCoreHelpers:
    def test_autosre_root_discovers_sibling(self, tmp_path: Path, monkeypatch) -> None:
        # Pin the code-repo root into the tmp tree so the first candidate
        # (``repo_root()/autosre``) does not resolve to a real
        # ``/data/repos/autosre`` on the host running the test.
        monkeypatch.setenv("MEETING_SCRIBE_REPO_ROOT", str(tmp_path))
        ms = tmp_path / "meetingscribe"
        ms.mkdir()
        sib = tmp_path / "auto-sre" / "helm" / "autosre"
        sib.mkdir(parents=True)
        with patch("meeting_scribe.k3s._core._meeting_scribe_root", return_value=ms):
            assert _core._autosre_root() == tmp_path / "auto-sre"

    def test_autosre_root_prefers_repo_root_clone(self, tmp_path: Path, monkeypatch) -> None:
        # The canonical code-repo clone (``repo_root()/autosre``) must win over a
        # stale ``~/autosre`` from a pre-/data/repos install - that ordering bug
        # made the deploy pick a stale chart on a fresh provision.
        repos = tmp_path / "data_repos"
        monkeypatch.setenv("MEETING_SCRIBE_REPO_ROOT", str(repos))
        (repos / "autosre" / "helm" / "autosre").mkdir(parents=True)
        ms = repos / "meetingscribe"
        ms.mkdir(parents=True)
        # A stale home clone also exists, but must lose to the repo-root clone.
        stale_home = tmp_path / "home"
        (stale_home / "autosre" / "helm" / "autosre").mkdir(parents=True)
        with (
            patch("meeting_scribe.k3s._core._meeting_scribe_root", return_value=ms),
            patch("meeting_scribe.k3s._core.Path.home", return_value=stale_home),
        ):
            assert _core._autosre_root() == repos / "autosre"

    def test_ensure_helm_noop_when_present(self) -> None:
        with patch("meeting_scribe.k3s._core.shutil.which", return_value="/usr/local/bin/helm"):
            ok, detail = _core._ensure_helm()
        assert ok and "already installed" in detail

    def test_ensure_helm_uses_staged_binary(self, tmp_path: Path) -> None:
        staged = tmp_path / "helm"
        staged.write_text("#!/bin/sh\n")
        calls: list[list[str]] = []

        def rec(argv, **_k):
            calls.append(list(argv))
            return MagicMock(returncode=0, stderr="")

        with (
            patch("meeting_scribe.k3s._core.shutil.which", return_value=None),
            patch.dict("os.environ", {_core._HELM_STAGED_ENV: str(staged)}),
            patch("meeting_scribe.k3s._core.subprocess.run", side_effect=rec),
        ):
            ok, detail = _core._ensure_helm()
        assert ok, detail
        assert any("install" in c and str(staged) in c for c in calls)

    def test_sudo_if_needed_passthrough_when_readable(self, tmp_path: Path) -> None:
        kc = tmp_path / "k3s.yaml"
        kc.write_text("x")
        with patch("meeting_scribe.k3s._core._k3s_kubeconfig", return_value=kc):
            assert _core._sudo_if_needed(["kubectl", "get", "nodes"]) == ["kubectl", "get", "nodes"]


class TestDownloadK3sBinary:
    def test_passes_checksum_and_executable(self, tmp_path: Path) -> None:
        """The k3s fetch must verify against sha256sum-arm64.txt and chmod +x."""
        dest = tmp_path / "k3s-arm64"
        seen: dict = {}

        def fake(url, d, **kw):
            seen.update(kw)
            return True, "ok"

        with patch("meeting_scribe.k3s._core.resumable_download", side_effect=fake):
            success, _ = _core._download_k3s_binary(dest)
        assert success
        assert seen["sha_asset"] == "k3s-arm64"
        assert seen["executable"] is True
        assert seen["sha256_url"].endswith("sha256sum-arm64.txt")


# --------------------------------------------------------------------------
# git_sync
# --------------------------------------------------------------------------


class TestGitSync:
    def test_public_repo_url_known(self) -> None:
        assert git_sync.public_repo_url("meetingscribe").endswith("meetingscribe.git")
        assert git_sync.public_repo_url("autosre").endswith("autosre.git")

    def test_public_repo_url_unknown_raises(self) -> None:
        with pytest_raises_clickexception():
            git_sync.public_repo_url("nope")


def pytest_raises_clickexception():
    import pytest

    return pytest.raises(click.ClickException)
