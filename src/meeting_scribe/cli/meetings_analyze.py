"""``meeting-scribe analyze`` - deep, repeatable post-meeting analysis.

Reads a finalized meeting's journal + speaker artifacts and writes
``analysis.md`` + ``analysis.json`` into the meeting directory. Deterministic
and GPU-free. Registers on the shared ``cli`` group by import side-effect.
"""

from __future__ import annotations

import json

import click

from meeting_scribe import paths
from meeting_scribe.cli import cli


@cli.command("analyze")
@click.option("--meeting-id", "-m", required=True, help="Meeting id to analyze.")
@click.option(
    "--reprocess",
    is_flag=True,
    help="If the meeting is not diarized yet, run full-reprocess first (GPU-heavy).",
)
@click.option("--print/--no-print", "do_print", default=True, help="Echo the report to stdout.")
def analyze_cmd(meeting_id: str, reprocess: bool, do_print: bool) -> None:
    """Analyze a finalized meeting: speakers, interpreter sections, findings."""
    from meeting_scribe.analysis import analyze_meeting, render_markdown

    meeting_dir = paths.meetings_dir() / meeting_id
    if not meeting_dir.exists():
        raise click.ClickException(f"Meeting not found: {meeting_dir}")

    detected = meeting_dir / "detected_speakers.json"
    is_diarized = detected.exists() and detected.read_text(encoding="utf-8").strip() not in {
        "",
        "[]",
        "{}",
    }
    if not is_diarized and reprocess:
        click.secho("Not diarized; running full-reprocess first...", fg="yellow")
        from click.testing import CliRunner  # local import to avoid cycle at module load

        from meeting_scribe.cli.meetings import _default_diarize_url

        result = CliRunner().invoke(
            cli, ["full-reprocess", "-m", meeting_id, "--diarize-url", _default_diarize_url()]
        )
        click.echo(result.output)
        if result.exit_code != 0:
            raise click.ClickException("Reprocess failed; see output above.")
    elif not is_diarized:
        click.secho(
            "Note: meeting is not diarized, speaker breakdown will be empty. "
            "Re-run with --reprocess (GPU-heavy) to attach speakers.",
            fg="yellow",
        )

    report = analyze_meeting(meeting_dir)
    md = render_markdown(report)

    (meeting_dir / "analysis.md").write_text(md + "\n", encoding="utf-8")
    (meeting_dir / "analysis.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    click.secho(f"Wrote {meeting_dir / 'analysis.md'} and analysis.json", fg="green")
    if do_print:
        click.echo("")
        click.echo(md)
