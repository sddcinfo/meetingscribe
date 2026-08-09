"""Tests for ``meeting-scribe ensure-operator`` (Python operator bootstrap)."""

from __future__ import annotations

from unittest.mock import patch

from click.testing import CliRunner

from meeting_scribe.cli import cli
from meeting_scribe.cli import operator as op


class TestExpressPin:
    def test_known_tag(self) -> None:
        # 33CXM94 (base-36) % 10000 - the documented appliance PIN derivation.
        assert op.express_pin("33CXM94") == op.express_pin("33cxm94")
        assert len(op.express_pin("33CXM94")) == 4

    def test_clean_tag_rejects_placeholders(self) -> None:
        assert op._clean_tag("  To Be Filled By O.E.M.  ") == ""
        assert op._clean_tag("Not Specified") == ""
        assert op._clean_tag("33CXM94") == "33CXM94"

    def test_tag_from_board_serial(self) -> None:
        # Blank system serial: recover the tag from /<servicetag>/<mfg>/.
        assert op._tag_from_board_serial("/2WJVCD4/TWCMT005AF0038/") == "2WJVCD4"
        assert op._tag_from_board_serial("2WJVCD4") == ""  # no encoding, no guess
        # tag 2WJVCD4 -> PIN 7368 (matches the chassis sticker).
        assert op.express_pin("2WJVCD4") == "7368"


class TestEnsureOperator:
    def test_registered(self) -> None:
        assert "ensure-operator" in cli.commands

    def test_dry_run_changes_nothing(self) -> None:
        with (
            patch("meeting_scribe.cli.operator._detect_service_tag", return_value="33CXM94"),
            patch("meeting_scribe.cli.operator._user_exists", return_value=False),
            patch("meeting_scribe.cli.operator._priv") as priv,
        ):
            result = CliRunner().invoke(cli, ["ensure-operator", "--dry-run"])
        assert result.exit_code == 0, result.output
        assert "dry-run" in result.output
        priv.assert_not_called()

    def test_creates_user_and_filters_missing_groups(self) -> None:
        from unittest.mock import MagicMock

        calls: list[list[str]] = []

        def fake_priv(argv, **_k):
            calls.append(argv)
            return MagicMock(returncode=0, stderr="", stdout="")

        with (
            patch("meeting_scribe.cli.operator._detect_service_tag", return_value="33CXM94"),
            patch("meeting_scribe.cli.operator._user_exists", return_value=False),
            # only audio + sudo exist on this box
            patch(
                "meeting_scribe.cli.operator._group_exists",
                side_effect=lambda g: g in {"audio", "sudo"},
            ),
            patch("meeting_scribe.cli.operator._priv", side_effect=fake_priv),
            patch(
                "meeting_scribe.cli.operator.subprocess.run",
                return_value=MagicMock(returncode=0, stdout="1002\n"),
            ),
        ):
            result = CliRunner().invoke(cli, ["ensure-operator"])
        assert result.exit_code == 0, result.output
        flat = [" ".join(c) for c in calls]
        assert any(c.startswith("useradd") for c in flat)
        # usermod -aG only with the present groups, comma-joined.
        usermod = next(c for c in flat if c.startswith("usermod"))
        assert "audio" in usermod and "sudo" in usermod and "dialout" not in usermod
        assert "uid=1002" in result.output
