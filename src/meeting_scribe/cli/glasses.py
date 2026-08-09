"""meeting-scribe glasses - INMO GO3 glasses device provisioning + control."""

from __future__ import annotations

import click

from meeting_scribe.cli import cli, operator_ctx
from meeting_scribe.config import PROJECT_ROOT


@cli.group("glasses")
def glasses() -> None:
    """INMO GO3 glasses integration commands."""


@glasses.command("host-setup")
@click.option(
    "--operator", default=None, help="Account to configure for (default: the operator, delladmin)."
)
def glasses_host_setup(operator: str | None) -> None:
    """Make the operator the sole owner of the glasses Bluetooth A2DP sink.

    Installs the WirePlumber ownership drop-ins and adds the operator to the
    bluetooth group. Idempotent. Takes effect on the next WirePlumber start.
    """
    from meeting_scribe.cli.host_setup import _install_glasses_bt_ownership

    op = operator or operator_ctx.operator_user()
    click.secho("=== meeting-scribe glasses host-setup ===", bold=True)
    _install_glasses_bt_ownership(PROJECT_ROOT, op)
    click.secho("  done.", fg="green")
