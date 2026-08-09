"""``meeting-scribe k3s versions`` + ``remediate`` verbs.

Thin CLI over ``k3s.versions.collect`` / ``remediate``. Kept in its own topic
module so ``cli/k3s.py`` stays under the 1000-line ceiling. ``sddc gb10 versions``
and the :4443 dashboard shell out to these.
"""

from __future__ import annotations

import json as _json
import sys

import click

from meeting_scribe.cli.k3s import k3s
from meeting_scribe.k3s import versions as _versions


@k3s.command("versions")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
def versions_cmd(as_json: bool) -> None:
    """Report required-vs-actual for every appliance minimum (driver, cuda, k3s,
    helm, python, disk, ram, vLLM image, model snapshots, stack rollout).

    Exits nonzero if any required component is not met."""
    report = _versions.collect()
    if as_json:
        click.echo(_json.dumps(report))
    else:
        click.secho(f"versions: {report['state']} ({report['summary']})", bold=True)
        for slug, c in report["by_component"].items():
            mark = "OK    " if c["ok"] else "FAIL  "
            fg = "green" if c["ok"] else "red"
            click.secho(f"  {mark} {slug:18s} {c['actual']}  (need {c['required']})", fg=fg)
    if report["state"] != "ok":
        sys.exit(1)


@k3s.command("remediate")
@click.option("--component", help="Component slug to remediate (see `k3s versions`).")
@click.option("--all", "all_", is_flag=True, help="Remediate every failing component, in order.")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
@click.option("--dry-run", is_flag=True, help="Show the fix that would run, do not execute.")
def remediate_cmd(component: str | None, all_: bool, as_json: bool, dry_run: bool) -> None:
    """Run the idempotent fix for a failing component (or --all in dependency order).

    A driver fix can require a reboot and returns a terminal 'reboot_required'
    result rather than chaining into a deploy that would fail."""
    if all_ == bool(component):
        raise click.UsageError("pass exactly one of --component <slug> or --all")
    if all_:
        result = _versions.remediate_all(dry_run=dry_run)
        ok = result["final_state"] == "ok"
    else:
        result = _versions.remediate(component, dry_run=dry_run)
        ok = result["status"] in ("ok", "planned", "reboot_required")
    if as_json:
        click.echo(_json.dumps(result))
    else:
        click.echo(_json.dumps(result, indent=2))
    # reboot_required is a terminal signal, not a failure; surface it nonzero so a
    # caller pauses, but distinctly from a hard failure.
    if not all_ and result.get("status") == "reboot_required":
        sys.exit(2)
    if not ok:
        sys.exit(1)
