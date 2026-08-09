"""Tests for ``meeting-scribe clean-slate`` (from-scratch teardown)."""

from __future__ import annotations

import getpass
from unittest.mock import MagicMock, patch

from click.testing import CliRunner

from meeting_scribe.cli import cli


def _ok(*_a, **_k):
    return MagicMock(returncode=0, stdout="", stderr="")


class TestCleanSlate:
    def test_registered(self) -> None:
        assert "clean-slate" in cli.commands

    def test_refuses_current_operator(self) -> None:
        me = getpass.getuser()
        result = CliRunner().invoke(cli, ["clean-slate", "--operator", me, "--yes"])
        assert result.exit_code != 0
        assert me in result.output

    def test_aborts_without_confirmation(self) -> None:
        # No --yes, answer "n" to the confirm prompt.
        result = CliRunner().invoke(cli, ["clean-slate"], input="n\n")
        assert result.exit_code != 0
        assert "aborted" in result.output

    def test_default_is_true_clean_slate(self, tmp_path, monkeypatch) -> None:
        calls: list[list[str]] = []

        def rec(argv, **_k):
            calls.append(list(argv))
            return MagicMock(returncode=0, stdout="", stderr="")

        # Clones live under repo_root() (/data/repos); identity gate stubbed ours.
        monkeypatch.setenv("MEETING_SCRIBE_REPO_ROOT", str(tmp_path / "repos"))
        with (
            patch("meeting_scribe.cli.clean_slate.shutil.which", return_value="/bin/x"),
            patch("meeting_scribe.cli.clean_slate.subprocess.run", side_effect=rec),
            patch("meeting_scribe.cli.clean_slate._is_ours_clone", return_value=True),
            patch("meeting_scribe.cli.clean_slate.Path.exists", return_value=True),
        ):
            result = CliRunner().invoke(cli, ["clean-slate", "--yes"])
        assert result.exit_code == 0, result.output
        flat = [" ".join(c) for c in calls]
        # default = TRUE clean slate: k3s-uninstall, wipe models, wipe whole clones.
        assert any("k3s-uninstall.sh" in c for c in flat)
        assert any("huggingface" in c for c in flat)
        assert any(c.endswith("repos/meetingscribe") for c in flat)  # whole clone, not just .venv
        # but NOT userdel by default, and never the current operator account.
        assert not any("userdel" in c for c in flat)

    def test_keep_flags_scope_partial_reset(self, tmp_path, monkeypatch) -> None:
        calls: list[list[str]] = []

        def rec(argv, **_k):
            calls.append(list(argv))
            return MagicMock(returncode=0, stdout="", stderr="")

        monkeypatch.setenv("MEETING_SCRIBE_REPO_ROOT", str(tmp_path / "repos"))
        with (
            patch("meeting_scribe.cli.clean_slate.shutil.which", return_value="/bin/x"),
            patch("meeting_scribe.cli.clean_slate.subprocess.run", side_effect=rec),
            patch("meeting_scribe.cli.clean_slate._is_ours_clone", return_value=True),
            patch("meeting_scribe.cli.clean_slate.Path.exists", return_value=True),
        ):
            result = CliRunner().invoke(
                cli, ["clean-slate", "--yes", "--keep-k3s", "--keep-models", "--keep-clones"]
            )
        assert result.exit_code == 0, result.output
        flat = [" ".join(c) for c in calls]
        assert not any("k3s-uninstall" in c for c in flat)  # keep-k3s
        assert not any("huggingface" in c for c in flat)  # keep-models
        assert any(c.endswith(".venv") for c in flat)  # keep-clones → only .venv wiped

    def test_refuses_to_wipe_foreign_clone(self, tmp_path, monkeypatch) -> None:
        """A clone at our path whose origin is not ours must be left untouched."""
        calls: list[list[str]] = []

        def rec(argv, **_k):
            calls.append(list(argv))
            return MagicMock(returncode=0, stdout="", stderr="")

        monkeypatch.setenv("MEETING_SCRIBE_REPO_ROOT", str(tmp_path / "repos"))
        with (
            patch("meeting_scribe.cli.clean_slate.shutil.which", return_value="/bin/x"),
            patch("meeting_scribe.cli.clean_slate.subprocess.run", side_effect=rec),
            patch("meeting_scribe.cli.clean_slate._is_ours_clone", return_value=False),
            patch("meeting_scribe.cli.clean_slate.Path.exists", return_value=True),
        ):
            result = CliRunner().invoke(
                cli, ["clean-slate", "--yes", "--keep-k3s", "--keep-models"]
            )
        assert result.exit_code == 0, result.output
        flat = [" ".join(c) for c in calls]
        # No clone directory is removed when identity says "not ours".
        assert not any(c.endswith("repos/meetingscribe") for c in flat)

    def test_purge_images_only_targets_custom(self) -> None:
        from meeting_scribe.cli import clean_slate as cs

        listing = MagicMock(
            returncode=0,
            stdout=(
                "ghcr.io/sddcinfo/scribe-tts:2.0.0\n"
                "ghcr.io/sddcinfo/autosre-proxy:2.0.0\n"
                "docker.io/vllm/vllm-openai:latest\n"
            ),
            stderr="",
        )
        removed: list[list[str]] = []

        def fake_run(argv, *, sudo=False):
            if "list" in argv:
                return listing
            removed.append(argv)
            return MagicMock(returncode=0, stdout="", stderr="")

        with patch("meeting_scribe.cli.clean_slate._run", side_effect=fake_run):
            cs._purge_images()
        rm_refs = [a[-1] for a in removed if "rm" in a]
        assert "ghcr.io/sddcinfo/scribe-tts:2.0.0" in rm_refs
        assert "ghcr.io/sddcinfo/autosre-proxy:2.0.0" in rm_refs
        # upstream vllm image is NOT purged.
        assert not any("vllm-openai" in r for r in rm_refs)


class TestForeignPathEnvSurvives:
    def test_foreign_dir_keeps_env_too(self, tmp_path, monkeypatch) -> None:
        """The .env inside a foreign meetingscribe directory inherits the
        step-4 identity gate: refusing to wipe the directory but then
        deleting its .env would still destroy foreign data."""
        calls: list[list[str]] = []

        def rec(argv, **_k):
            calls.append(list(argv))
            return MagicMock(returncode=0, stdout="", stderr="")

        monkeypatch.setenv("MEETING_SCRIBE_REPO_ROOT", str(tmp_path / "repos"))
        with (
            patch("meeting_scribe.cli.clean_slate.shutil.which", return_value="/bin/x"),
            patch("meeting_scribe.cli.clean_slate.subprocess.run", side_effect=rec),
            patch("meeting_scribe.cli.clean_slate._is_ours_clone", return_value=False),
            patch("meeting_scribe.cli.clean_slate.Path.exists", return_value=True),
        ):
            result = CliRunner().invoke(
                cli, ["clean-slate", "--yes", "--keep-k3s", "--keep-models"]
            )
        assert result.exit_code == 0, result.output
        flat = [" ".join(c) for c in calls]
        assert not any(c.endswith("repos/meetingscribe") for c in flat)
        assert not any(c.endswith("repos/meetingscribe/.env") for c in flat)

    def test_non_git_dir_fails_closed_without_patching_gate(self, tmp_path, monkeypatch) -> None:
        """A plain directory (no .git) at our path must survive with its
        .env: the real _is_ours_clone returns False for non-git content.
        Old bug: the ``(clone / ".git").exists() and`` precondition
        short-circuited the gate and the dir was rm -rf'd."""
        calls: list[list[str]] = []

        def rec(argv, **_k):
            calls.append(list(argv))
            return MagicMock(returncode=0, stdout="", stderr="")

        root = tmp_path / "repos"
        foreign = root / "meetingscribe"
        foreign.mkdir(parents=True)
        (foreign / ".env").write_text("KEEP=1\n")
        monkeypatch.setenv("MEETING_SCRIBE_REPO_ROOT", str(root))
        with (
            patch("meeting_scribe.cli.clean_slate.shutil.which", return_value="/bin/x"),
            patch("meeting_scribe.cli.clean_slate.subprocess.run", side_effect=rec),
        ):
            result = CliRunner().invoke(
                cli, ["clean-slate", "--yes", "--keep-k3s", "--keep-models"]
            )
        assert result.exit_code == 0, result.output
        flat = [" ".join(c) for c in calls]
        assert not any("repos/meetingscribe" in c for c in flat if c.startswith("rm"))
        assert foreign.exists()
        assert (foreign / ".env").read_text() == "KEEP=1\n"
