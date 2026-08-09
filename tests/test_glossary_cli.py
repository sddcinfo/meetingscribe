"""CLI tests for `meeting-scribe glossary {set,add,clear,show}` and
`meeting-scribe attendees {set,add,clear,show}` - Phase 1 of the JA↔EN
translation-quality plan. The verbs are the only mutation path for the
sidecar files; these tests pin their behaviour end-to-end via
CliRunner with PROJECT_ROOT monkeypatched onto a tmp tree.
"""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def fake_meeting(tmp_path, monkeypatch):
    """Build a minimal meeting dir under tmp_path/meetings/<id>/ and point the
    DATA-root resolver at it via SCRIBE_MEETINGS_DIR so the verbs resolve to it."""
    meeting_id = "abc-test"
    (tmp_path / "meetings" / meeting_id).mkdir(parents=True)
    (tmp_path / "meetings" / meeting_id / "meta.json").write_text(
        json.dumps(
            {
                "meeting_id": meeting_id,
                "state": "complete",
                "language_pair": ["en", "ja"],
            }
        )
    )
    monkeypatch.setenv("SCRIBE_MEETINGS_DIR", str(tmp_path / "meetings"))
    return tmp_path, meeting_id


class TestGlossaryCLI:
    def test_set_then_show_round_trips(self, runner, fake_meeting):
        from meeting_scribe.cli import cli

        tmp_path, meeting_id = fake_meeting

        rc = runner.invoke(
            cli,
            [
                "glossary",
                "set",
                "-m",
                meeting_id,
                "--term",
                "RFI=RFI",
                "--term",
                "Dell=Dell",
            ],
        )
        assert rc.exit_code == 0, rc.output
        on_disk = json.loads((tmp_path / "meetings" / meeting_id / "glossary.json").read_text())
        assert on_disk == {"terms": {"RFI": "RFI", "Dell": "Dell"}}

        show = runner.invoke(cli, ["glossary", "show", "-m", meeting_id, "--json"])
        assert show.exit_code == 0
        parsed = json.loads(show.output)
        assert parsed == {"terms": {"RFI": "RFI", "Dell": "Dell"}}

    def test_set_from_file_replaces_sidecar(self, runner, fake_meeting):
        from meeting_scribe.cli import cli

        tmp_path, meeting_id = fake_meeting
        glossary_file = tmp_path / "glossary.yaml.json"
        glossary_file.write_text(json.dumps({"terms": {"APC": "APC", "DTW": "DTW"}}))

        rc = runner.invoke(
            cli,
            [
                "glossary",
                "set",
                "-m",
                meeting_id,
                "--from-file",
                str(glossary_file),
            ],
        )
        assert rc.exit_code == 0, rc.output
        on_disk = json.loads((tmp_path / "meetings" / meeting_id / "glossary.json").read_text())
        assert on_disk == {"terms": {"APC": "APC", "DTW": "DTW"}}

    def test_add_merges_into_existing(self, runner, fake_meeting):
        from meeting_scribe.cli import cli

        tmp_path, meeting_id = fake_meeting
        runner.invoke(
            cli,
            ["glossary", "set", "-m", meeting_id, "--term", "RFI=RFI"],
        )
        rc = runner.invoke(
            cli,
            ["glossary", "add", "-m", meeting_id, "--term", "Dell=Dell"],
        )
        assert rc.exit_code == 0, rc.output
        on_disk = json.loads((tmp_path / "meetings" / meeting_id / "glossary.json").read_text())
        assert on_disk == {"terms": {"RFI": "RFI", "Dell": "Dell"}}

    def test_clear_removes_sidecar(self, runner, fake_meeting):
        from meeting_scribe.cli import cli

        tmp_path, meeting_id = fake_meeting
        runner.invoke(
            cli,
            ["glossary", "set", "-m", meeting_id, "--term", "x=y"],
        )
        rc = runner.invoke(cli, ["glossary", "clear", "-m", meeting_id])
        assert rc.exit_code == 0, rc.output
        assert not (tmp_path / "meetings" / meeting_id / "glossary.json").exists()

    def test_unknown_meeting_errors(self, runner, fake_meeting):
        from meeting_scribe.cli import cli

        _tmp_path, _mid = fake_meeting
        rc = runner.invoke(cli, ["glossary", "set", "-m", "does-not-exist", "--term", "x=y"])
        assert rc.exit_code != 0
        assert "Meeting not found" in rc.output

    def test_bad_term_format_errors(self, runner, fake_meeting):
        """--term must be source=canonical; a bare string with no `=`
        is operator error - fail loudly rather than silently dropping
        it."""
        from meeting_scribe.cli import cli

        _tmp_path, meeting_id = fake_meeting
        rc = runner.invoke(
            cli, ["glossary", "set", "-m", meeting_id, "--term", "RFI-with-no-equals"]
        )
        assert rc.exit_code != 0
        assert "source=canonical" in rc.output


class TestAttendeesCLI:
    def test_set_then_show_round_trips(self, runner, fake_meeting):
        from meeting_scribe.cli import cli

        tmp_path, meeting_id = fake_meeting
        rc = runner.invoke(
            cli,
            [
                "attendees",
                "set",
                "-m",
                meeting_id,
                "--name",
                "Tanaka",
                "--name",
                "Nakajima",
            ],
        )
        assert rc.exit_code == 0, rc.output
        on_disk = json.loads((tmp_path / "meetings" / meeting_id / "attendees.json").read_text())
        assert on_disk == {"attendees": ["Tanaka", "Nakajima"]}

    def test_set_dedupes_preserving_first_occurrence_order(self, runner, fake_meeting):
        from meeting_scribe.cli import cli

        tmp_path, meeting_id = fake_meeting
        rc = runner.invoke(
            cli,
            [
                "attendees",
                "set",
                "-m",
                meeting_id,
                "--name",
                "Tanaka",
                "--name",
                "Nakajima",
                "--name",
                "Tanaka",
            ],
        )
        assert rc.exit_code == 0
        on_disk = json.loads((tmp_path / "meetings" / meeting_id / "attendees.json").read_text())
        assert on_disk == {"attendees": ["Tanaka", "Nakajima"]}

    def test_add_appends_dedupes(self, runner, fake_meeting):
        from meeting_scribe.cli import cli

        tmp_path, meeting_id = fake_meeting
        runner.invoke(cli, ["attendees", "set", "-m", meeting_id, "--name", "Tanaka"])
        rc = runner.invoke(
            cli,
            [
                "attendees",
                "add",
                "-m",
                meeting_id,
                "--name",
                "Nakajima",
                "--name",
                "Tanaka",
            ],
        )
        assert rc.exit_code == 0
        on_disk = json.loads((tmp_path / "meetings" / meeting_id / "attendees.json").read_text())
        assert on_disk == {"attendees": ["Tanaka", "Nakajima"]}

    def test_clear_removes_sidecar(self, runner, fake_meeting):
        from meeting_scribe.cli import cli

        tmp_path, meeting_id = fake_meeting
        runner.invoke(cli, ["attendees", "set", "-m", meeting_id, "--name", "Tanaka"])
        rc = runner.invoke(cli, ["attendees", "clear", "-m", meeting_id])
        assert rc.exit_code == 0
        assert not (tmp_path / "meetings" / meeting_id / "attendees.json").exists()
