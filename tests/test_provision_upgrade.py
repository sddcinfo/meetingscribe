"""Tests for ``meeting-scribe provision`` + ``meeting-scribe upgrade`` (Phase 3).

Orchestration logic only - every subprocess / git / cluster call is mocked.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import click
import pytest
from click.testing import CliRunner

from meeting_scribe.cli import cli
from meeting_scribe.k3s import git_sync


def _ap_proc() -> MagicMock:
    """A CompletedProcess stand-in for the AP step's systemctl/ip probes."""
    return MagicMock(returncode=0, stdout="inet 10.42.0.1/24", stderr="")


# --------------------------------------------------------------------------
# provision
# --------------------------------------------------------------------------


class TestProvision:
    def test_registered(self) -> None:
        assert "provision" in cli.commands

    def test_missing_console_errors(self) -> None:
        with patch("meeting_scribe.cli.provision._console", return_value=None):
            result = CliRunner().invoke(cli, ["provision"])
        assert result.exit_code != 0
        assert "console not found" in result.output

    def test_online_order_autosre_start_before_ms_enable(self) -> None:
        calls: list[list[str]] = []
        with (
            patch("meeting_scribe.cli.provision._console", side_effect=lambda n: f"/bin/{n}"),
            patch("meeting_scribe.cli.provision._ensure_headless_user_bus"),
            patch("meeting_scribe.cli.provision._ensure_state_dir"),
            patch("meeting_scribe.cli.provision.configure_host"),
            # GPU driver baseline reads the live NVIDIA driver (hardware): mock it
            # so the orchestration-logic test runs on a CI runner with no GPU.
            patch("meeting_scribe.k3s._predeploy.assert_gpu_driver_baseline"),
            patch("meeting_scribe.cli.provision.subprocess.run", return_value=_ap_proc()),
            patch(
                "meeting_scribe.cli.provision._run",
                side_effect=lambda argv, **k: calls.append(argv),
            ),
        ):
            result = CliRunner().invoke(cli, ["provision", "--no-validate"])
        assert result.exit_code == 0, result.output
        flat = [" ".join(c) for c in calls]
        # install precedes deploy; autosre start precedes meeting-scribe enable
        # (start = the k3s-native successor to the retired `autosre k3s enable`).
        assert any("k3s install" in c for c in flat)
        au_start = next(i for i, c in enumerate(flat) if c == "/bin/autosre start")
        ms_enable = next(i for i, c in enumerate(flat) if c == "/bin/meeting-scribe k3s enable")
        assert au_start < ms_enable
        # the AP step installs the net daemon + raises the AP before validate.
        assert any("install-service-net" in c for c in flat)
        assert any(c == "/bin/meeting-scribe wifi up" for c in flat)
        # online path does NOT load images.
        assert not any("images-load" in c for c in flat)

    def test_installs_reboot_reconcile_units_before_service_start(self) -> None:
        """Provision wires the boot pod-reconcile units so a host reboot self-heals
        the k3s GPU backends. Regression guard for the .132 miss: the units existed
        only as a CLI command that nothing called, so fresh boxes had no reboot
        auto-heal. Must run in the unit-install step, before the host service starts."""
        calls: list[list[str]] = []
        with (
            patch("meeting_scribe.cli.provision._console", side_effect=lambda n: f"/bin/{n}"),
            patch("meeting_scribe.cli.provision._ensure_headless_user_bus"),
            patch("meeting_scribe.cli.provision._ensure_state_dir"),
            patch("meeting_scribe.cli.provision.configure_host"),
            patch("meeting_scribe.k3s._predeploy.assert_gpu_driver_baseline"),
            patch("meeting_scribe.cli.provision.subprocess.run", return_value=_ap_proc()),
            patch(
                "meeting_scribe.cli.provision._run",
                side_effect=lambda argv, **k: calls.append(argv),
            ),
        ):
            result = CliRunner().invoke(cli, ["provision", "--no-validate"])
        assert result.exit_code == 0, result.output
        flat = [" ".join(c) for c in calls]
        assert any("k3s install-reconcile-service" in c for c in flat), flat
        reconcile = next(i for i, c in enumerate(flat) if "install-reconcile-service" in c)
        k3s_install = next(i for i, c in enumerate(flat) if c == "/bin/meeting-scribe k3s install")
        ms_start = next(i for i, c in enumerate(flat) if c == "/bin/meeting-scribe start")
        # After the k3s install (needs the operator kubeconfig) and before start.
        assert k3s_install < reconcile < ms_start

    def test_offline_loads_images(self) -> None:
        calls: list[list[str]] = []
        with (
            patch("meeting_scribe.cli.provision._console", side_effect=lambda n: f"/bin/{n}"),
            patch("meeting_scribe.cli.provision._ensure_headless_user_bus"),
            patch("meeting_scribe.cli.provision._ensure_state_dir"),
            patch("meeting_scribe.cli.provision.configure_host"),
            # GPU driver baseline reads the live NVIDIA driver (hardware): mock it
            # so the orchestration-logic test runs on a CI runner with no GPU.
            patch("meeting_scribe.k3s._predeploy.assert_gpu_driver_baseline"),
            patch("meeting_scribe.cli.provision.subprocess.run", return_value=_ap_proc()),
            patch(
                "meeting_scribe.cli.provision._run",
                side_effect=lambda argv, **k: calls.append(argv),
            ),
        ):
            result = CliRunner().invoke(cli, ["provision", "--offline", "--no-validate"])
        assert result.exit_code == 0, result.output
        assert any("images-load" in " ".join(c) for c in calls)

    def test_online_prepull_runs_before_deploy_with_budget_timeout(self) -> None:
        from meeting_scribe.k3s._core import PREPULL_BUDGET_S

        run = MagicMock()
        with (
            patch("meeting_scribe.cli.provision._console", side_effect=lambda n: f"/bin/{n}"),
            patch("meeting_scribe.cli.provision._ensure_headless_user_bus"),
            patch("meeting_scribe.cli.provision._ensure_state_dir"),
            patch("meeting_scribe.cli.provision.configure_host"),
            # GPU driver baseline reads the live NVIDIA driver (hardware): mock it
            # so the orchestration-logic test runs on a CI runner with no GPU.
            patch("meeting_scribe.k3s._predeploy.assert_gpu_driver_baseline"),
            patch("meeting_scribe.cli.provision.subprocess.run", return_value=_ap_proc()),
            patch("meeting_scribe.cli.provision._run", run),
        ):
            result = CliRunner().invoke(cli, ["provision", "--no-validate"])
        assert result.exit_code == 0, result.output
        argvs = [c.args[0] for c in run.call_args_list]
        prepull = [c for c in run.call_args_list if "images-pull" in " ".join(c.args[0])]
        assert len(prepull) == 1, "online provision must pre-pull images exactly once"
        # The outer runner must outlive the strict pull budget (not inherit 1800s).
        assert prepull[0].kwargs.get("timeout") == PREPULL_BUDGET_S + 300
        # Pre-pull must precede the deploys.
        prepull_idx = next(i for i, a in enumerate(argvs) if "images-pull" in " ".join(a))
        deploy_idx = next(i for i, a in enumerate(argvs) if "deploy" in " ".join(a))
        assert prepull_idx < deploy_idx

    def test_headless_bus_synthesized(self) -> None:
        import os

        with (
            patch("os.getuid", return_value=1002),
            patch.dict("os.environ", {}, clear=False),
        ):
            os.environ.pop("XDG_RUNTIME_DIR", None)
            os.environ.pop("DBUS_SESSION_BUS_ADDRESS", None)
            from meeting_scribe.cli.provision import _ensure_headless_user_bus

            _ensure_headless_user_bus()
            assert os.environ["XDG_RUNTIME_DIR"] == "/run/user/1002"
            assert "1002/bus" in os.environ["DBUS_SESSION_BUS_ADDRESS"]


# --------------------------------------------------------------------------
# upgrade
# --------------------------------------------------------------------------


class TestUpgrade:
    def test_registered(self) -> None:
        assert "upgrade" in cli.commands

    def test_check_reports_ready(self, tmp_path: Path) -> None:
        repo = tmp_path / "meetingscribe"
        (repo / ".git").mkdir(parents=True)
        with (
            patch("meeting_scribe.cli.upgrade._repo_path", return_value=repo),
            patch("meeting_scribe.cli.upgrade.public_repo_url", return_value="https://x/y.git"),
            patch("meeting_scribe.cli.upgrade.origin_url", return_value="https://x/y.git"),
            patch("meeting_scribe.cli.upgrade.private_refs", return_value=[]),
            patch("meeting_scribe.cli.upgrade.is_dirty", return_value=False),
            patch("meeting_scribe.cli.upgrade.remote_has_main", return_value=(True, True, "")),
        ):
            result = CliRunner().invoke(cli, ["upgrade", "--check"])
        assert result.exit_code == 0, result.output
        assert "update path ready" in result.output

    def test_check_flags_dirty_and_wrong_origin(self, tmp_path: Path) -> None:
        repo = tmp_path / "meetingscribe"
        (repo / ".git").mkdir(parents=True)
        with (
            patch("meeting_scribe.cli.upgrade._repo_path", return_value=repo),
            patch("meeting_scribe.cli.upgrade.public_repo_url", return_value="https://x/y.git"),
            patch("meeting_scribe.cli.upgrade.origin_url", return_value="https://private/y.git"),
            patch("meeting_scribe.cli.upgrade.private_refs", return_value=["refs/heads/dev"]),
            patch("meeting_scribe.cli.upgrade.is_dirty", return_value=True),
            patch("meeting_scribe.cli.upgrade.remote_has_main", return_value=(True, True, "")),
        ):
            result = CliRunner().invoke(cli, ["upgrade", "--check"])
        assert result.exit_code != 0
        assert "NOT ready" in result.output

    def test_sync_refuses_dirty_tree(self, tmp_path: Path) -> None:
        # The dirty-tree refusal now lives in the versionless git_sync.sync_to_main
        # (identity-gated). Verify it there, with identity satisfied.
        from meeting_scribe.k3s import git_sync

        with (
            patch("meeting_scribe.k3s.git_sync.assert_is_ours", return_value=None),
            patch("meeting_scribe.k3s.git_sync.is_dirty", return_value=True),
            pytest.raises(click.ClickException, match="refusing to reset"),
        ):
            git_sync.sync_to_main(tmp_path, "meetingscribe")

    def test_offline_loads_images_and_enables_in_order(self) -> None:
        calls: list[list[str]] = []
        with (
            patch("meeting_scribe.cli.upgrade._console", side_effect=lambda n: f"/bin/{n}"),
            patch("meeting_scribe.cli.upgrade._repo_path", return_value=Path("/repo")),
            patch("meeting_scribe.cli.upgrade.remote_has_main", return_value=(True, True, "")),
            patch("meeting_scribe.cli.upgrade._snapshot", return_value={"heads": {}, "revs": {}}),
            patch("meeting_scribe.cli.upgrade._sync_to_release", return_value="abc1234"),
            patch("meeting_scribe.cli.upgrade._refresh_venv"),
            patch("meeting_scribe.cli.host_setup._install_apt_packages"),
            patch(
                "meeting_scribe.cli.upgrade._run", side_effect=lambda argv, **k: calls.append(argv)
            ),
            # The flow lazily imports provision._install_admin_console, which
            # uses provision's OWN _run: unpatched, this test executed a REAL
            # `sddc gb10 admin install` on the box running the suite
            # (2026-07-10 duplicate-console incident).
            patch(
                "meeting_scribe.cli.provision._install_admin_console",
                side_effect=lambda: calls.append(["console-install"]),
            ),
        ):
            result = CliRunner().invoke(cli, ["upgrade", "--offline", "--no-validate"])
        assert result.exit_code == 0, result.output
        flat = [" ".join(c) for c in calls]
        assert any("images-load" in c for c in flat)
        assert any(c == "console-install" for c in flat)  # console refresh still happens
        au = next(i for i, c in enumerate(flat) if c == "/bin/autosre start")
        ms = next(i for i, c in enumerate(flat) if c == "/bin/meeting-scribe k3s enable")
        assert au < ms
        # upgrade (re)installs the boot pod-reconcile units, so a box provisioned
        # before reboot auto-heal was wired gains it on the next `meeting-scribe upgrade`.
        assert any("k3s install-reconcile-service" in c for c in flat), flat

    def test_apt_reconcile_precedes_desktop_and_desktop_install_is_non_fatal(self) -> None:
        """The upgrade reconciles host apt deps BEFORE the peripheral desktop
        install, and a desktop-install failure is swallowed (warn) rather than
        rolling the whole upgrade back: a box upgrading from a release before
        x11-utils/xdpyinfo shipped must not lose an otherwise-successful core
        upgrade over a peripheral console feature."""
        calls: list[list[str]] = []

        def _fake_run(argv, **k):
            calls.append(argv)
            if argv[1:4] == ["remote-desktop", "physical", "install"]:
                raise click.ClickException("xdpyinfo not found")

        with (
            patch("meeting_scribe.cli.upgrade._console", side_effect=lambda n: f"/bin/{n}"),
            patch("meeting_scribe.cli.upgrade._repo_path", return_value=Path("/repo")),
            patch("meeting_scribe.cli.upgrade.remote_has_main", return_value=(True, True, "")),
            patch("meeting_scribe.cli.upgrade._snapshot", return_value={"heads": {}, "revs": {}}),
            patch("meeting_scribe.cli.upgrade._sync_to_release", return_value="abc1234"),
            patch("meeting_scribe.cli.upgrade._refresh_venv"),
            patch("meeting_scribe.cli.upgrade._rollback") as rollback,
            patch(
                "meeting_scribe.cli.host_setup._install_apt_packages",
                side_effect=lambda: calls.append(["apt-reconcile"]),
            ),
            patch("meeting_scribe.cli.upgrade._run", side_effect=_fake_run),
            patch("meeting_scribe.cli.provision._install_admin_console"),
        ):
            result = CliRunner().invoke(cli, ["upgrade", "--offline", "--no-validate"])
        assert result.exit_code == 0, result.output
        # A failed peripheral desktop install did NOT roll the core upgrade back.
        rollback.assert_not_called()
        flat = [" ".join(c) for c in calls]
        apt_i = next(i for i, c in enumerate(flat) if c == "apt-reconcile")
        desk_i = next(i for i, c in enumerate(flat) if "remote-desktop physical install" in c)
        assert apt_i < desk_i  # apt deps reconciled before the desktop install
        # the upgrade still proceeded past the peripheral failure to the units step.
        assert any("k3s install-reconcile-service" in c for c in flat), flat

    def test_online_upgrade_prepulls_images_with_budget_timeout(self) -> None:
        from meeting_scribe.k3s._core import PREPULL_BUDGET_S

        run = MagicMock()
        with (
            patch("meeting_scribe.cli.upgrade._console", side_effect=lambda n: f"/bin/{n}"),
            patch("meeting_scribe.cli.upgrade._repo_path", return_value=Path("/repo")),
            patch("meeting_scribe.cli.upgrade.remote_has_main", return_value=(True, True, "")),
            patch("meeting_scribe.cli.upgrade._snapshot", return_value={"heads": {}, "revs": {}}),
            patch("meeting_scribe.cli.upgrade._sync_to_release", return_value="abc1234"),
            patch("meeting_scribe.cli.upgrade._refresh_venv"),
            patch("meeting_scribe.cli.host_setup._install_apt_packages"),
            patch("meeting_scribe.cli.upgrade._run", run),
            patch("meeting_scribe.cli.provision._install_admin_console"),
        ):
            result = CliRunner().invoke(cli, ["upgrade", "--no-validate"])
        assert result.exit_code == 0, result.output
        prepull = [c for c in run.call_args_list if "images-pull" in " ".join(c.args[0])]
        assert len(prepull) == 1, "online upgrade must pre-pull images (online, not images-load)"
        assert prepull[0].kwargs.get("timeout") == PREPULL_BUDGET_S + 300
        assert not any("images-load" in " ".join(c.args[0]) for c in run.call_args_list)

    def test_aborts_before_any_mutation_when_target_unreachable(self) -> None:
        with (
            patch("meeting_scribe.cli.upgrade._console", side_effect=lambda n: f"/bin/{n}"),
            patch("meeting_scribe.cli.upgrade._repo_path", return_value=Path("/repo")),
            patch(
                "meeting_scribe.cli.upgrade.remote_has_main",
                return_value=(False, False, "unreachable"),
            ),
            patch("meeting_scribe.cli.upgrade._sync_to_release") as sync,
            patch("meeting_scribe.cli.upgrade._snapshot") as snap,
        ):
            result = CliRunner().invoke(cli, ["upgrade"])
        assert result.exit_code != 0
        assert "not reachable" in result.output
        sync.assert_not_called()  # nothing mutated
        snap.assert_not_called()

    def test_rolls_back_on_midflight_failure(self) -> None:
        with (
            patch("meeting_scribe.cli.upgrade._console", side_effect=lambda n: f"/bin/{n}"),
            patch("meeting_scribe.cli.upgrade._repo_path", return_value=Path("/repo")),
            patch("meeting_scribe.cli.upgrade.remote_has_main", return_value=(True, True, "")),
            patch("meeting_scribe.cli.upgrade._snapshot", return_value={"heads": {}, "revs": {}}),
            patch(
                "meeting_scribe.cli.upgrade._do_upgrade",
                side_effect=click.ClickException("helm upgrade failed"),
            ),
            patch("meeting_scribe.cli.upgrade._rollback") as rollback,
        ):
            result = CliRunner().invoke(cli, ["upgrade"])
        assert result.exit_code != 0
        rollback.assert_called_once()  # transaction rolled back


# --------------------------------------------------------------------------
# git_sync.private_refs
# --------------------------------------------------------------------------


class TestPrivateRefs:
    def _refs(self, refs: str):
        from unittest.mock import MagicMock

        return MagicMock(returncode=0, stdout=refs)

    def test_clean_public_clone(self) -> None:
        refs = "refs/heads/main\nrefs/remotes/origin/main\nrefs/remotes/origin/HEAD\nrefs/tags/v2.0.0\n"
        with patch("meeting_scribe.k3s.git_sync._git", return_value=self._refs(refs)):
            assert git_sync.private_refs(Path("/r")) == []

    def test_flags_dev_branch_and_nonrelease_tag(self) -> None:
        refs = "refs/heads/main\nrefs/heads/dev\nrefs/tags/v2.0.0\nrefs/tags/scratch\n"
        with patch("meeting_scribe.k3s.git_sync._git", return_value=self._refs(refs)):
            offenders = git_sync.private_refs(Path("/r"))
        assert "refs/heads/dev" in offenders
        assert "refs/tags/scratch" in offenders
