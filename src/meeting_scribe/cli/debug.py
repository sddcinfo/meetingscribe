"""``meeting-scribe debug`` - local-only diagnostics that hit the
running server through the canonical admin-cookie auth flow.

These commands exist so an operator (or an assistant chasing a bug)
can probe the live server without hand-rolling SSL + auth from a
throwaway script. They reuse :func:`_api_request` from
``cli/_common.py`` so they automatically authenticate via the
deterministic local admin password and follow the same auth-retry
contract as every other CLI verb.

Subcommands:

* ``meeting-scribe debug fetch <PATH>`` - GET a JSON endpoint and
  pretty-print the response. ``--method PUT/POST/DELETE`` is supported
  for write probes, but most live debugging is read-only.
* ``meeting-scribe debug meeting <ID>`` - convenience shortcut for
  ``debug fetch /api/meetings/<ID>`` with a transcript-event summary
  (counts events by language, dumps the first few segments).
"""

from __future__ import annotations

import json
import sys

import click

from meeting_scribe.cli import cli
from meeting_scribe.cli._common import (
    UnauthenticatedRedirect,
    _api_request,
)


@cli.group()
def debug() -> None:
    """Authenticated probes against the running server."""


@debug.command("fetch")
@click.argument("path")
@click.option(
    "--method",
    default="GET",
    show_default=True,
    type=click.Choice(["GET", "POST", "PUT", "DELETE"], case_sensitive=False),
    help="HTTP method.",
)
@click.option(
    "--port",
    type=int,
    default=443,
    show_default=True,
    help="Server port (default matches the HTTPS listener).",
)
@click.option(
    "--raw",
    is_flag=True,
    help="Print the response as a single line (no indent). Useful for piping into jq.",
)
def fetch_cmd(path: str, method: str, port: int, raw: bool) -> None:
    """GET a JSON endpoint with the local admin cookie.

    PATH must start with ``/`` - anything else is rejected. The
    deterministic admin password is minted via
    :func:`meeting_scribe.setup_state._mint_admin_password`, so this
    works on any meeting-scribe install without prompting.
    """
    if not path.startswith("/"):
        raise click.UsageError("PATH must start with '/' (e.g. /api/meetings)")
    try:
        data = _api_request(path, method=method.upper(), port=port)
    except UnauthenticatedRedirect as exc:
        raise click.ClickException(
            f"server returned an auth redirect ({exc}); is the local admin "
            f"password reachable? See setup_state._mint_admin_password."
        ) from exc
    if data is None:
        raise click.ClickException(
            "no JSON response (server unreachable, non-JSON body, or method "
            "blocked by the admin gate)."
        )
    if raw:
        click.echo(json.dumps(data, ensure_ascii=False))
    else:
        click.echo(json.dumps(data, ensure_ascii=False, indent=2))


@debug.command("meeting")
@click.argument("meeting_id")
@click.option(
    "--port",
    type=int,
    default=443,
    show_default=True,
    help="Server port (default matches the HTTPS listener).",
)
@click.option(
    "--max-events",
    type=int,
    default=5,
    show_default=True,
    help="How many transcript events to dump.",
)
def meeting_cmd(meeting_id: str, port: int, max_events: int) -> None:
    """Summary view of a meeting via /api/meetings/<id>.

    Counts events, shows language pair, and dumps the first
    ``--max-events`` segments. Useful for "why is the popout's
    backfill empty?" - confirms whether the server has anything
    to serve in the first place.
    """
    try:
        data = _api_request(f"/api/meetings/{meeting_id}", port=port)
    except UnauthenticatedRedirect as exc:
        raise click.ClickException(f"auth redirect: {exc}") from exc
    if data is None:
        raise click.ClickException("no JSON response from /api/meetings")

    meta = data.get("meta") or {}
    events = data.get("events") or []
    click.echo(f"meeting_id     = {meeting_id}")
    click.echo(f"state          = {meta.get('state', '?')}")
    click.echo(f"language_pair  = {meta.get('language_pair', '?')}")
    click.echo(f"ephemeral_meta = {meta.get('ephemeral', '?')}")
    click.echo(f"total_events   = {data.get('total_events', len(events))}")

    if not events:
        click.echo(
            "(no events returned - for Privacy-Mode meetings this is normal "
            "if the in-memory buffer hasn't seen any segments yet)"
        )
        return

    click.echo("")
    click.echo(f"first {min(max_events, len(events))} events:")
    for ev in events[:max_events]:
        sid = ev.get("segment_id", "?")
        lang = ev.get("language", "?")
        text = (ev.get("text") or "")[:80]
        click.echo(f"  [{lang}] {sid}: {text}")
    if len(events) > max_events:
        click.echo(f"  … ({len(events) - max_events} more)")


# Catch import errors loud during module load so missing helpers
# don't silently disable the verb at runtime.
if "fetch_cmd" not in dir():  # pragma: no cover - defensive
    sys.stderr.write("meeting_scribe.cli.debug: fetch_cmd missing\n")
