"""`meeting-scribe appliance` / `admin-password` - per-device identity surface.

Exposes the single source of truth for the device identity that the
provisioning flow (cloud-init) and the running appliance must agree on: the
Dell Service Tag, the derived 4-digit PIN, and the ``DellMeetingAdmin<pin>``
admin password. The provisioning cloud-init computes the same PIN from the
same Service Tag with a shell sha256 (see
``sddc-cli .../payloads/gb10_provision/user-data.yaml.j2``) and sets the
matching ``delladmin`` OS password, so SSH and the web UI share one credential.
"""

from __future__ import annotations

import click

from meeting_scribe.cli import cli
from meeting_scribe.cli._common import (
    appliance_pin,
    read_dell_service_tag,
)


@cli.group()
def appliance() -> None:
    """Per-device identity (Service Tag → PIN → admin password)."""


@appliance.command("show")
def appliance_show() -> None:
    """Print the resolved identity: service tag, seed source, PIN, admin password."""
    from meeting_scribe.setup_state import _effective_admin_password, has_custom_admin_password

    tag = read_dell_service_tag()
    source = "dell-service-tag" if tag else "random-appliance-id"
    click.echo(f"service_tag:    {tag or '(unavailable - using random appliance-id)'}")
    click.echo(f"seed_source:    {source}")
    click.echo(f"pin:            {appliance_pin()}")
    pw_note = " (custom)" if has_custom_admin_password() else " (default)"
    click.echo(f"admin_password: {_effective_admin_password()}{pw_note}")


@appliance.command("claim")
def appliance_claim() -> None:
    """Headlessly claim the appliance (replaces the retired /setup wizard).

    Idempotently writes the deterministic auth artifacts - the
    ``admin-password-hmac``, ``guest-pin-hmac``, and ``setup-complete``
    marker - so web-UI / SSH sign-in works the moment the box boots,
    with no browser wizard. Re-running writes only what's missing and
    never clobbers a custom admin password.

    The net daemon and main service already run this at startup; this
    command is for explicit automation (e.g. ``sddc gb10 onboard``) and
    for repairing a box whose HMAC files were lost.
    """
    from meeting_scribe.setup_state import _effective_admin_password, ensure_claimed
    from meeting_scribe.terminal.auth import AdminSecretStore

    secret = AdminSecretStore.load_or_create().secret
    written = ensure_claimed(admin_secret=secret)
    wrote = sorted(k for k, v in written.items() if v)
    if wrote:
        click.secho(f"[OK] claimed - wrote {', '.join(wrote)}", fg="green")
    else:
        click.secho("[OK] already claimed (all auth artifacts present)", fg="green")
    click.echo(f"admin_password: {_effective_admin_password()}")
    click.echo("Sign in at https://10.42.0.1/auth (or :4443/auth for the network admin UI).")


@appliance.command("refresh-tag")
def appliance_refresh_tag() -> None:
    """Re-read the Dell Service Tag (via sudo) and refresh the on-disk cache.

    Run once (with sudo available) on an existing device to re-derive its
    identity from the Service Tag instead of the legacy random appliance-id.
    """
    # use_cache=False forces the sudo/dmidecode probe and rewrites the cache.
    tag = read_dell_service_tag(use_cache=False)
    if not tag:
        raise click.ClickException(
            "Could not read the Dell Service Tag. Ensure DMI is present and "
            "this user has (NOPASSWD) sudo for `cat /sys/class/dmi/id/product_serial`."
        )
    click.echo(f"Service Tag cached: {tag}")
    click.echo(f"PIN is now: {appliance_pin()}")


@cli.command("admin-password")
@click.argument("action", type=click.Choice(["show", "reset"]), default="show")
def admin_password(action: str) -> None:
    """Show or reset the web-UI admin password.

    ``show`` (default) prints the effective password - ``DellMeetingAdmin<pin>``
    unless an operator set a custom one. The same value gates the web UI
    and ``ssh delladmin@<ip>``.

    ``reset`` clears any custom password and re-mints the verification
    HMAC to the current deterministic default, rotating the OS
    ``delladmin`` SSH password to match. Use this after the device
    identity (PIN) changes so the stored credential lines up with the
    displayed ``DellMeetingAdmin<pin>`` again.
    """
    from meeting_scribe.setup_state import _effective_admin_password

    if action == "show":
        click.echo(_effective_admin_password())
        return

    # reset
    from meeting_scribe.setup_state import clear_admin_login_password
    from meeting_scribe.terminal.auth import AdminSecretStore

    secret = AdminSecretStore.load_or_create().secret
    clear_admin_login_password(admin_secret=secret)
    click.secho(
        f"admin password reset to default: {_effective_admin_password()} "
        "(web /auth + OS delladmin rotated)",
        fg="green",
    )
