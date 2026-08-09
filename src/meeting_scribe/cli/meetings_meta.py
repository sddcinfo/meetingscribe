"""Per-meeting metadata commands (glossary + attendees groups), extracted
from cli/meetings.py to keep it under the size ceiling.

Registers on the shared ``cli`` group by import side-effect, exactly like
the parent module; cli/meetings.py imports this module at its bottom so the
single ``from meeting_scribe.cli import meetings`` in cli/__init__.py still
pulls in every meeting command.
"""

from __future__ import annotations

from pathlib import Path

import click

from meeting_scribe import paths
from meeting_scribe.cli import cli


def _storage_for_cli():
    from meeting_scribe.config import ServerConfig
    from meeting_scribe.storage import MeetingStorage

    meetings_dir = paths.meetings_dir()
    return MeetingStorage(ServerConfig(meetings_dir=meetings_dir))


def _validate_meeting(storage, meeting_id: str) -> bool:
    meeting_dir = storage._meeting_dir(meeting_id)
    if not meeting_dir.is_dir():
        click.secho(f"Meeting not found: {meeting_id}", fg="red")
        return False
    return True


@cli.group()
def glossary() -> None:
    """Per-meeting glossary (Phase 1 contextual biasing).

    The glossary is a ``{source: canonical}`` map of terms that Qwen3-ASR
    routinely mistranscribes - e.g. ``アレフィ -> RFI``,
    ``肉周り -> 認証周り``. At meeting start the sidecar is loaded into
    the ASR backend and spliced into the system prompt (chat transport).
    Stored at ``meetings/<id>/glossary.json`` so ordinary meta.json
    rewrites cannot strip it.
    """


@glossary.command("set")
@click.option("-m", "--meeting-id", required=True)
@click.option(
    "--term",
    "terms",
    multiple=True,
    help='Glossary entry "source=canonical". Repeatable. Replaces the whole sidecar.',
)
@click.option("--from-file", default=None, help='Path to a JSON file with {"terms": {...}}')
def glossary_set(meeting_id: str, terms: tuple[str, ...], from_file: str | None) -> None:
    """Replace the meeting's glossary with the given entries."""
    import json as _json

    storage = _storage_for_cli()
    if not _validate_meeting(storage, meeting_id):
        raise SystemExit(1)

    parsed: dict[str, str] = {}
    if from_file:
        path = Path(from_file)
        if not path.exists():
            click.secho(f"file not found: {path}", fg="red")
            raise SystemExit(1)
        data = _json.loads(path.read_text())
        if not isinstance(data, dict) or not isinstance(data.get("terms"), dict):
            click.secho('expected {"terms": {...}} object', fg="red")
            raise SystemExit(1)
        parsed.update({str(k): str(v) for k, v in data["terms"].items()})
    for entry in terms:
        if "=" not in entry:
            click.secho(f'bad --term {entry!r}: expected "source=canonical"', fg="red")
            raise SystemExit(1)
        src, dst = entry.split("=", 1)
        parsed[src.strip()] = dst.strip()

    storage.write_meeting_glossary(meeting_id, parsed)
    click.secho(f"glossary set: {len(parsed)} term(s)", fg="green")
    for k, v in sorted(parsed.items()):
        click.echo(f"  {k} -> {v}")


@glossary.command("add")
@click.option("-m", "--meeting-id", required=True)
@click.option(
    "--term",
    "terms",
    multiple=True,
    required=True,
    help='Glossary entry "source=canonical". Repeatable. Merged into existing sidecar.',
)
def glossary_add(meeting_id: str, terms: tuple[str, ...]) -> None:
    """Merge new entries into the meeting's glossary."""
    storage = _storage_for_cli()
    if not _validate_meeting(storage, meeting_id):
        raise SystemExit(1)
    current = storage.read_meeting_glossary(meeting_id)
    for entry in terms:
        if "=" not in entry:
            click.secho(f'bad --term {entry!r}: expected "source=canonical"', fg="red")
            raise SystemExit(1)
        src, dst = entry.split("=", 1)
        current[src.strip()] = dst.strip()
    storage.write_meeting_glossary(meeting_id, current)
    click.secho(f"glossary now has {len(current)} term(s)", fg="green")


@glossary.command("clear")
@click.option("-m", "--meeting-id", required=True)
def glossary_clear(meeting_id: str) -> None:
    """Remove the glossary sidecar entirely."""
    storage = _storage_for_cli()
    if not _validate_meeting(storage, meeting_id):
        raise SystemExit(1)
    storage.clear_meeting_glossary(meeting_id)
    click.secho("glossary cleared", fg="green")


@glossary.command("show")
@click.option("-m", "--meeting-id", required=True)
@click.option("--json", "as_json", is_flag=True)
def glossary_show(meeting_id: str, as_json: bool) -> None:
    """Print the meeting's glossary."""
    import json as _json

    storage = _storage_for_cli()
    if not _validate_meeting(storage, meeting_id):
        raise SystemExit(1)
    g = storage.read_meeting_glossary(meeting_id)
    if as_json:
        click.echo(_json.dumps({"terms": g}, ensure_ascii=False, indent=2))
        return
    if not g:
        click.echo("(empty)")
        return
    for k, v in sorted(g.items()):
        click.echo(f"  {k} -> {v}")


@cli.group()
def attendees() -> None:
    """Per-meeting attendee roster (Phase 1 contextual biasing).

    A list of proper-noun names spliced into the live ASR system prompt
    so Qwen3-ASR spells them correctly. Stored at
    ``meetings/<id>/attendees.json`` with an atomic write-rename;
    independent of MeetingMeta.
    """


@attendees.command("set")
@click.option("-m", "--meeting-id", required=True)
@click.option(
    "--name",
    "names",
    multiple=True,
    help="Attendee name. Repeatable. Replaces the whole roster.",
)
@click.option("--from-file", default=None, help='Path to a JSON file with {"attendees": [...]}')
def attendees_set(meeting_id: str, names: tuple[str, ...], from_file: str | None) -> None:
    """Replace the meeting's attendee roster."""
    import json as _json

    storage = _storage_for_cli()
    if not _validate_meeting(storage, meeting_id):
        raise SystemExit(1)
    roster: list[str] = []
    if from_file:
        path = Path(from_file)
        if not path.exists():
            click.secho(f"file not found: {path}", fg="red")
            raise SystemExit(1)
        data = _json.loads(path.read_text())
        if not isinstance(data, dict) or not isinstance(data.get("attendees"), list):
            click.secho('expected {"attendees": [...]} object', fg="red")
            raise SystemExit(1)
        roster.extend(str(a) for a in data["attendees"])
    roster.extend(names)
    # De-dupe while preserving order.
    seen: set[str] = set()
    dedup: list[str] = []
    for a in roster:
        a = a.strip()
        if a and a not in seen:
            dedup.append(a)
            seen.add(a)
    storage.write_meeting_attendees(meeting_id, dedup)
    click.secho(f"attendees set: {len(dedup)} name(s)", fg="green")
    for a in dedup:
        click.echo(f"  {a}")


@attendees.command("add")
@click.option("-m", "--meeting-id", required=True)
@click.option("--name", "names", multiple=True, required=True)
def attendees_add(meeting_id: str, names: tuple[str, ...]) -> None:
    """Append names to the meeting's attendee roster."""
    storage = _storage_for_cli()
    if not _validate_meeting(storage, meeting_id):
        raise SystemExit(1)
    current = storage.read_meeting_attendees(meeting_id)
    seen = set(current)
    for n in names:
        n = n.strip()
        if n and n not in seen:
            current.append(n)
            seen.add(n)
    storage.write_meeting_attendees(meeting_id, current)
    click.secho(f"attendees now has {len(current)} name(s)", fg="green")


@attendees.command("clear")
@click.option("-m", "--meeting-id", required=True)
def attendees_clear(meeting_id: str) -> None:
    """Remove the attendees sidecar entirely."""
    storage = _storage_for_cli()
    if not _validate_meeting(storage, meeting_id):
        raise SystemExit(1)
    storage.clear_meeting_attendees(meeting_id)
    click.secho("attendees cleared", fg="green")


@attendees.command("show")
@click.option("-m", "--meeting-id", required=True)
@click.option("--json", "as_json", is_flag=True)
def attendees_show(meeting_id: str, as_json: bool) -> None:
    """Print the meeting's attendee roster."""
    import json as _json

    storage = _storage_for_cli()
    if not _validate_meeting(storage, meeting_id):
        raise SystemExit(1)
    roster = storage.read_meeting_attendees(meeting_id)
    if as_json:
        click.echo(_json.dumps({"attendees": roster}, ensure_ascii=False, indent=2))
        return
    if not roster:
        click.echo("(empty)")
        return
    for a in roster:
        click.echo(f"  {a}")
