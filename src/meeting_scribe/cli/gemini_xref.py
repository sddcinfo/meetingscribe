"""gemini-xref subcommand: cross-validate local ASR + MT against Gemini.

Thin bridge to benchmarks/eval_suite/gemini_xref.py, same delegate pattern as
``eval-suite``: ``benchmarks/`` is not packaged in the wheel, so we invoke the
driver by path via sys.executable (which IS the venv python when the CLI runs)
and pass args through. The driver enforces the off-repo / consent / no-sensitive
writing rules.

We set SCRIBE_INSTANCE=dev so the local MT (and any --rerun-local-asr) GPU work
runs at the preemptible dev role: a live prod recording always wins the GPU.
"""

from __future__ import annotations

import os
import subprocess
import sys

import click

from meeting_scribe.cli import cli
from meeting_scribe.cli._common import PROJECT_ROOT


@cli.command("gemini-xref", context_settings={"ignore_unknown_options": True})
@click.argument("passthrough_args", nargs=-1, type=click.UNPROCESSED)
def gemini_xref(passthrough_args: tuple[str, ...]) -> None:
    """Cross-validate local ASR/translation against Gemini on the gold windows.

    Examples:
        meeting-scribe gemini-xref --dry-run
        meeting-scribe gemini-xref --mode asr --max-windows 2 --allow-gemini-upload
        meeting-scribe gemini-xref --mode all --allow-gemini-upload
    """
    script = PROJECT_ROOT / "benchmarks" / "eval_suite" / "gemini_xref.py"
    if not script.is_file():
        click.echo(f"gemini-xref engine missing: {script}", err=True)
        sys.exit(2)
    env = dict(os.environ)
    env.setdefault("SCRIBE_INSTANCE", "dev")  # preemptible GPU role
    rc = subprocess.run(  # noqa: S603
        [sys.executable, str(script), *passthrough_args], check=False, env=env
    ).returncode
    sys.exit(rc)
