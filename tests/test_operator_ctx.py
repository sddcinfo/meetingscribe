"""Tests for cli/operator_ctx.py - the operator-context resolver + re-exec."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from meeting_scribe.cli import operator_ctx as oc


class TestResolvers:
    def test_default_operator(self) -> None:
        with patch.dict("os.environ", {}, clear=False):
            import os

            os.environ.pop(oc._OPERATOR_ENV, None)
            assert oc.operator_user() == "delladmin"

    def test_operator_override_via_env(self) -> None:
        with patch.dict("os.environ", {oc._OPERATOR_ENV: "someoperator"}):
            assert oc.operator_user() == "someoperator"

    def test_operator_repo_under_repo_root(self, tmp_path: Path) -> None:
        # The clone resolves under paths.repo_root() (the appliance /data/repos
        # convention), NOT the operator's home, so the re-exec targets the
        # deployed checkout the live unit runs from.
        with (
            patch("meeting_scribe.cli.operator_ctx.operator_home", return_value=Path("/home/op")),
            patch.dict("os.environ", {"MEETING_SCRIBE_REPO_ROOT": str(tmp_path)}),
        ):
            assert oc.operator_repo("autosre") == tmp_path / "autosre"

    def test_operator_repo_none_when_no_operator(self) -> None:
        with patch("meeting_scribe.cli.operator_ctx.operator_home", return_value=None):
            assert oc.operator_repo() is None


class TestEnsureRunningAsOperator:
    def test_noop_when_already_operator(self) -> None:
        with (
            patch("meeting_scribe.cli.operator_ctx.is_operator", return_value=True),
            patch("meeting_scribe.cli.operator_ctx.synthesize_user_bus") as bus,
            patch("os.execvp") as execvp,
        ):
            oc.ensure_running_as_operator()
        bus.assert_called_once()
        execvp.assert_not_called()

    def test_runs_in_place_when_no_operator_console(self) -> None:
        # Dev box / pre-provision: not the operator, but no operator checkout.
        with (
            patch("meeting_scribe.cli.operator_ctx.is_operator", return_value=False),
            patch("meeting_scribe.cli.operator_ctx.operator_console", return_value=None),
            patch("meeting_scribe.cli.operator_ctx.synthesize_user_bus") as bus,
            patch("os.execvp") as execvp,
            patch.dict("os.environ", {}, clear=False),
        ):
            import os

            os.environ.pop(oc._NO_REEXEC_ENV, None)
            oc.ensure_running_as_operator()
        bus.assert_called_once()
        execvp.assert_not_called()  # never re-exec without a provisioned operator

    def test_reexecs_as_operator_when_provisioned(self, tmp_path: Path) -> None:
        console = tmp_path / "meeting-scribe"
        console.write_text("#!/bin/sh\n")
        captured: dict = {}

        def fake_execvp(file, argv):
            captured["file"] = file
            captured["argv"] = argv

        with (
            patch("meeting_scribe.cli.operator_ctx.is_operator", return_value=False),
            patch("meeting_scribe.cli.operator_ctx.operator_console", return_value=console),
            patch("meeting_scribe.cli.operator_ctx.operator_uid", return_value=1002),
            patch("os.execvp", side_effect=fake_execvp),
            patch("sys.argv", ["meeting-scribe", "upgrade", "--check"]),
            patch.dict("os.environ", {}, clear=False),
        ):
            import os

            os.environ.pop(oc._NO_REEXEC_ENV, None)
            oc.ensure_running_as_operator()
        assert captured["file"] == "sudo"
        argv = captured["argv"]
        assert argv[:3] == ["sudo", "-u", "delladmin"]
        assert str(console) in argv
        # original subcommand + args are forwarded
        assert argv[-2:] == ["upgrade", "--check"]
        # the no-reexec guard is propagated so the child doesn't loop
        assert any(a == f"{oc._NO_REEXEC_ENV}=1" for a in argv)

    def test_no_reexec_env_forces_in_place(self) -> None:
        with (
            patch("meeting_scribe.cli.operator_ctx.is_operator", return_value=False),
            patch("meeting_scribe.cli.operator_ctx.synthesize_user_bus") as bus,
            patch("os.execvp") as execvp,
            patch.dict("os.environ", {oc._NO_REEXEC_ENV: "1"}),
        ):
            oc.ensure_running_as_operator()
        bus.assert_called_once()
        execvp.assert_not_called()


class TestOperatorCommandDecorator:
    def test_decorator_invokes_resolver_then_func(self) -> None:
        calls = []

        @oc.operator_command
        def _cmd(x):
            calls.append(("func", x))
            return x * 2

        with patch(
            "meeting_scribe.cli.operator_ctx.ensure_running_as_operator",
            side_effect=lambda: calls.append(("resolver",)),
        ):
            result = _cmd(21)
        assert result == 42
        assert calls == [("resolver",), ("func", 21)]
