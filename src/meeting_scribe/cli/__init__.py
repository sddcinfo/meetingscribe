"""Meeting Scribe CLI - manage server lifecycle and development tools.

Usage:
    meeting-scribe start     # Start the server
    meeting-scribe stop      # Stop gracefully
    meeting-scribe restart   # Stop + start
    meeting-scribe status    # Check server + backend status
    meeting-scribe logs      # Tail server logs

The ``cli`` group is defined here; topic modules under
``meeting_scribe.cli.<topic>`` register their commands by importing
this module and decorating with ``@cli.command()`` or
``@<group>.command()``. The ``main`` entry point is what
``[project.scripts]`` in pyproject.toml resolves to.
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version

import click

# Listener bind config is owned by the ``start`` command (admin HTTPS on 443
# at the AP IP), NOT by ``.env`` - which carries a legacy SCRIBE_PORT=8080 /
# SCRIBE_HOST=0.0.0.0 that would crash startup if injected. Never load these.
_LISTENER_OWNED = frozenset({"SCRIBE_PORT", "SCRIBE_HOST", "SCRIBE_CAPTIVE_HTTP_PORT"})


def _load_dotenv_into_environ() -> None:
    """Load the deployment ``.env`` so every CLI subcommand sees the same
    backend URLs the running server does (the canonical loader lives in
    ``config.load_deployment_env``; standalone tools call it too).

    ``_LISTENER_OWNED`` keys are skipped: the ``start`` command derives the
    admin bind host/port itself (443 on the AP IP), and ``.env`` carries a
    legacy ``SCRIBE_PORT=8080`` / ``SCRIBE_HOST=0.0.0.0`` that, if injected
    here, makes the server try to bind the wrong port and crash on startup.
    """
    from meeting_scribe.config import load_deployment_env

    load_deployment_env(skip_keys=_LISTENER_OWNED)


def _resolved_version() -> str:
    """Read the installed package version so ``--version`` reflects
    the actual deploy. Hardcoded literals drift across releases -
    the previous ``1.5.0`` literal stayed in place through the v2.0
    bump and showed the wrong number on every customer GB10."""
    try:
        return _pkg_version("meeting-scribe")
    except PackageNotFoundError:
        return "0.0.0+unknown"


@click.group()
@click.version_option(version=_resolved_version())
def cli() -> None:
    """Meeting Scribe - real-time bilingual transcription."""
    _load_dotenv_into_environ()


# Importing each topic module triggers its ``@cli.command()`` /
# ``@<group>.command()`` decorators, registering every command on the
# root ``cli`` group above. Order matters when one module's aliases
# reference another's command (e.g. ``up``/``down`` proxy the gb10
# group), so gb10 is imported before setup.
from meeting_scribe.cli import (
    appliance,  # noqa: F401
    audio,  # noqa: F401
    bench,  # noqa: F401
    benchmark,  # noqa: F401
    bootstrap,  # noqa: F401
    bt,  # noqa: F401
    clean_slate,  # noqa: F401
    config,  # noqa: F401
    debug,  # noqa: F401
    demo_smoke,  # noqa: F401
    deploy,  # noqa: F401
    dev,  # noqa: F401
    diarization,  # noqa: F401
    doctor,  # noqa: F401
    eval_suite,  # noqa: F401
    finalize,  # noqa: F401
    gb10,  # noqa: F401
    gemini_xref,  # noqa: F401
    glasses,  # noqa: F401
    hf_probe,  # noqa: F401
    host_setup,  # noqa: F401
    images,  # noqa: F401
    install_service,  # noqa: F401
    k3s,  # noqa: F401
    k3s_reconcile,  # noqa: F401
    k3s_versions,  # noqa: F401
    kiosk,  # noqa: F401
    library,  # noqa: F401
    lifecycle,  # noqa: F401
    meetings,  # noqa: F401
    meetings_analyze,  # noqa: F401
    operator,  # noqa: F401
    precommit,  # noqa: F401
    provision,  # noqa: F401
    queue,  # noqa: F401
    remote_desktop,  # noqa: F401
    setup,  # noqa: F401
    speakerphone,  # noqa: F401
    terminal,  # noqa: F401
    trust,  # noqa: F401
    upgrade,  # noqa: F401
    validate,  # noqa: F401
    versions,  # noqa: F401
    wifi,  # noqa: F401
)


def main() -> None:
    """Entry point - pyproject.toml resolves ``meeting-scribe`` to this."""
    cli()


if __name__ == "__main__":
    main()
