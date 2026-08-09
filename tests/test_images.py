"""Tests for ``meeting-scribe images`` (build / load / push, rootless buildah)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from click.testing import CliRunner

from meeting_scribe.cli import cli
from meeting_scribe.cli.images import _IMAGES, _ref


def _ok(*_a, **_k):
    return MagicMock(returncode=0, stdout="")


class TestImagesGroup:
    def test_registered(self) -> None:
        result = CliRunner().invoke(cli, ["images", "--help"])
        assert result.exit_code == 0
        assert "build" in result.output and "load" in result.output and "push" in result.output

    def test_build_issues_buildah_bud_per_image(self) -> None:
        calls: list[list[str]] = []

        def rec(argv, **_k):
            calls.append(list(argv))
            return MagicMock(returncode=0)

        with (
            patch("meeting_scribe.cli.images.shutil.which", return_value="/usr/bin/buildah"),
            patch("meeting_scribe.cli.images.subprocess.run", side_effect=rec),
        ):
            result = CliRunner().invoke(cli, ["images", "build", "--tag", "9.9.9"])
        assert result.exit_code == 0, result.output
        builds = [c for c in calls if c[:2] == ["buildah", "bud"]]
        assert len(builds) == len(_IMAGES)
        for c in builds:
            assert "--isolation" in c and "chroot" in c and "-t" in c
            assert any(_ref(n, "9.9.9") in c for n in _IMAGES)
        assert not any(c and c[0] == "docker" for c in calls)

    def test_build_fails_without_buildah(self) -> None:
        with patch("meeting_scribe.cli.images.shutil.which", return_value=None):
            result = CliRunner().invoke(cli, ["images", "build", "--tag", "9.9.9"])
        assert result.exit_code != 0
        assert "buildah" in result.output

    def test_load_pushes_archive_then_ctr_import_and_cleans_up(self, tmp_path) -> None:
        calls: list[list[str]] = []

        def rec(argv, **_k):
            calls.append(list(argv))
            if argv[:3] == ["buildah", "images", "--json"]:
                return MagicMock(returncode=0, stdout='[{"size": 1024}]')
            return MagicMock(returncode=0, stdout="")

        with (
            patch("meeting_scribe.cli.images.shutil.which", return_value="/usr/bin/buildah"),
            patch("meeting_scribe.cli.images._archive_dir", return_value=tmp_path),
            patch("meeting_scribe.cli.images.subprocess.run", side_effect=rec),
        ):
            result = CliRunner().invoke(
                cli, ["images", "load", "--tag", "9.9.9", "--image", "scribe-tts"]
            )
        assert result.exit_code == 0, result.output
        ref = _ref("scribe-tts", "9.9.9")
        assert any(c[:3] == ["buildah", "push", ref] and "docker-archive:" in c[3] for c in calls)
        assert any(c[:4] == ["sudo", "k3s", "ctr", "images"] for c in calls)
        assert list(tmp_path.glob("*.tar")) == []

    def test_load_cleans_up_archive_on_failed_import(self, tmp_path) -> None:
        def rec(argv, **_k):
            if argv[:3] == ["buildah", "images", "--json"]:
                return MagicMock(returncode=0, stdout='[{"size": 1024}]')
            if argv[:4] == ["sudo", "k3s", "ctr", "images"]:
                return MagicMock(returncode=1, stdout="")
            return MagicMock(returncode=0, stdout="")

        with (
            patch("meeting_scribe.cli.images.shutil.which", return_value="/usr/bin/buildah"),
            patch("meeting_scribe.cli.images._archive_dir", return_value=tmp_path),
            patch("meeting_scribe.cli.images.subprocess.run", side_effect=rec),
        ):
            result = CliRunner().invoke(
                cli, ["images", "load", "--tag", "9.9.9", "--image", "scribe-tts"]
            )
        assert result.exit_code != 0
        assert list(tmp_path.glob("*.tar")) == []

    def test_push_refuses_latest(self) -> None:
        with patch("meeting_scribe.cli.images.shutil.which", return_value="/usr/bin/buildah"):
            result = CliRunner().invoke(cli, ["images", "push", "--tag", "latest"])
        assert result.exit_code != 0
        assert "latest" in result.output

    def test_push_calls_buildah_push(self) -> None:
        calls: list[list[str]] = []

        def rec(argv, **_k):
            calls.append(list(argv))
            return MagicMock(returncode=0, stdout="")

        with (
            patch("meeting_scribe.cli.images.shutil.which", return_value="/usr/bin/buildah"),
            patch.dict("meeting_scribe.cli.images.os.environ", {"GH_TOKEN": ""}, clear=False),
            patch("meeting_scribe.cli.images.subprocess.run", side_effect=rec),
        ):
            result = CliRunner().invoke(
                cli, ["images", "push", "--tag", "9.9.9", "--image", "scribe-tts"]
            )
        assert result.exit_code == 0, result.output
        assert ["buildah", "push", _ref("scribe-tts", "9.9.9")] in calls
        assert not any(c and c[0] == "docker" for c in calls)

    def test_unknown_image_errors(self) -> None:
        result = CliRunner().invoke(cli, ["images", "build", "--image", "nope"])
        assert result.exit_code != 0
        assert "unknown image" in result.output
