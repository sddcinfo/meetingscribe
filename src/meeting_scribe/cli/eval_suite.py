"""eval-suite subcommand: A/B candidate improvements vs baseline.

Thin bridge to benchmarks/improvement_matrix.py (same delegate pattern as
``benchmark-translate``): the harness guards block activating the venv from
outside, so this delegates via sys.executable (which IS the venv python when
the CLI runs) and passes args through. The engine itself enforces the
off-repo / no-sensitive-data writing rules.

The engine sets SCRIBE_INSTANCE=dev so any GPU work runs at the preemptible dev
role (prod recordings always win).
"""

from __future__ import annotations

import os
import subprocess
import sys

import click

from meeting_scribe.cli import cli
from meeting_scribe.cli._common import PROJECT_ROOT


@cli.command("eval-suite", context_settings={"ignore_unknown_options": True})
@click.argument("passthrough_args", nargs=-1, type=click.UNPROCESSED)
def eval_suite(passthrough_args: tuple[str, ...]) -> None:
    """Run the improvement evaluation suite (benchmarks/improvement_matrix.py).

    Example:
        meeting-scribe eval-suite --ids <meeting-id> --max-meetings 3
        meeting-scribe eval-suite --enable-live   # heavy live-replay/reprocess
    """
    script = PROJECT_ROOT / "benchmarks" / "improvement_matrix.py"
    if not script.is_file():
        click.echo(f"eval-suite engine missing: {script}", err=True)
        sys.exit(2)
    env = dict(os.environ)
    env.setdefault("SCRIBE_INSTANCE", "dev")  # preemptible GPU role
    rc = subprocess.run(  # noqa: S603
        [sys.executable, str(script), *passthrough_args], check=False, env=env
    ).returncode
    sys.exit(rc)
