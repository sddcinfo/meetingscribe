"""meeting-scribe ensure-operator - create + configure the `delladmin` operator.

Public, Python-native port of `sddc gb10 ensure-delladmin` (no checked-in shell
script). Creates `delladmin` as a NEW user (UID assigned by useradd - never
assumes 1000 or renames an existing account), sets the unified
``DellMeetingAdmin<pin>`` credential (PIN = last 4 digits of the Dell Express
Service Code, derived from the live Service Tag - the same base-36 math as
``appliance_pin()``), grants NOPASSWD sudo + audio/USB groups + linger, and
caches the Service Tag at ``/etc/meeting-scribe/service-tag`` so the in-cluster
app derives the identical PIN.

Creating a user works on a live system with no reboot. The k3s chart must read
delladmin's ACTUAL uid (``id -u delladmin``) for the pod ``runAsUser`` - never
hardcode 1000. Idempotent: re-running on a box that already has delladmin (e.g.
imaged) just re-asserts the config.

Runs privileged steps directly when invoked as root (bootstrap.sh), else via
``sudo`` per call (the operator has NOPASSWD sudo).
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import click

from meeting_scribe.cli import cli

# SMBIOS/Dell placeholder serials (whitespace-free, lowercase) - the set the
# meeting-scribe appliance_pin() also rejects.
_PLACEHOLDER_TAGS = {
    "",
    "notspecified",
    "systemserialnumber",
    "tobefilledbyo.e.m.",
    "defaultstring",
    "0123456789",
    "none",
    "0",
}

# Supplementary groups the operator needs (only those that exist are added).
_OPERATOR_GROUPS = ("sudo", "adm", "audio", "video", "render", "plugdev", "dialout")

_SERVICE_TAG_SYSFS = Path("/sys/class/dmi/id/product_serial")
_BOARD_SERIAL_SYSFS = Path("/sys/class/dmi/id/board_serial")
_SERVICE_TAG_CACHE = Path("/etc/meeting-scribe/service-tag")


def _clean_tag(raw: str) -> str:
    tag = "".join(raw.split())
    return "" if tag.lower() in _PLACEHOLDER_TAGS else tag


def _tag_from_board_serial(raw: str) -> str:
    """Recover the Service Tag from the baseboard serial when the system serial
    is blank: Dell encodes it as ``/<servicetag>/<mfg-data>/`` (e.g.
    ``/2WJVCD4/TWCMT005AF0038/``). Take the first slash-delimited field."""
    s = raw.strip()
    if "/" not in s:
        return ""
    fields = [f for f in s.split("/") if f.strip()]
    return _clean_tag(fields[0]) if fields else ""


def _detect_service_tag() -> str:
    """Read the Dell Service Tag: system serial first, then the baseboard serial.

    Some GB10 units leave the system serial blank but carry the real tag in the
    baseboard serial, so ``ensure-operator`` would otherwise set the OS password
    from a random-id PIN that never matches the chassis sticker.
    """
    try:
        tag = _clean_tag(_SERVICE_TAG_SYSFS.read_text(encoding="utf-8"))
        if tag:
            return tag
    except OSError:
        pass
    for argv in (
        ["sudo", "-n", "cat", str(_SERVICE_TAG_SYSFS)],
        ["sudo", "-n", "dmidecode", "-s", "system-serial-number"],
    ):
        try:
            out = subprocess.run(argv, capture_output=True, text=True, timeout=10, check=False)  # noqa: S603
            if out.returncode == 0:
                tag = _clean_tag(out.stdout)
                if tag:
                    return tag
        except OSError, subprocess.SubprocessError:
            continue
    # Fallback: the tag is in the baseboard serial on units with a blank system
    # serial. sysfs board_serial is root-only, so the sudo paths do the work.
    try:
        tag = _tag_from_board_serial(_BOARD_SERIAL_SYSFS.read_text(encoding="utf-8"))
        if tag:
            return tag
    except OSError:
        pass
    for argv in (
        ["sudo", "-n", "cat", str(_BOARD_SERIAL_SYSFS)],
        ["sudo", "-n", "dmidecode", "-s", "baseboard-serial-number"],
    ):
        try:
            out = subprocess.run(argv, capture_output=True, text=True, timeout=10, check=False)  # noqa: S603
            if out.returncode == 0:
                tag = _tag_from_board_serial(out.stdout)
                if tag:
                    return tag
        except OSError, subprocess.SubprocessError:
            continue
    return ""


def express_pin(service_tag: str) -> str:
    """PIN = last 4 digits of the Express Service Code (Service Tag in base-36)."""
    return f"{int(service_tag, 36) % 10000:04d}"


def _priv(argv: list[str], *, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    """Run a privileged command - directly when root, else via ``sudo -n``."""
    prefix: list[str] = [] if os.geteuid() == 0 else ["sudo", "-n"]
    return subprocess.run(  # noqa: S603
        prefix + argv,
        input=input_text,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _user_exists(name: str) -> bool:
    return subprocess.run(["id", name], capture_output=True, check=False).returncode == 0  # noqa: S603, S607


def _group_exists(name: str) -> bool:
    return (
        subprocess.run(["getent", "group", name], capture_output=True, check=False).returncode == 0  # noqa: S603, S607
    )


def _ensure_operator(target: str, *, write_service_tag: bool) -> tuple[int, str]:
    """Idempotently create+configure ``target``. Returns (uid, pin)."""
    tag = _detect_service_tag()
    pin = express_pin(tag) if tag else "0000"
    if not tag:
        click.secho("  WARNING: no Dell Service Tag readable - PIN falls back to 0000", fg="yellow")
    password = f"DellMeetingAdmin{pin}"

    # Create the user if absent (NEW uid - never assume 1000).
    if not _user_exists(target):
        r = _priv(
            ["useradd", "--create-home", "--shell", "/bin/bash", "--comment", "Dell Admin", target]
        )
        if r.returncode != 0:
            raise click.ClickException(f"useradd {target} failed: {r.stderr.strip()[:200]}")

    # Group memberships (only groups that exist).
    present = [g for g in _OPERATOR_GROUPS if _group_exists(g)]
    if present:
        r = _priv(["usermod", "-aG", ",".join(present), target])
        if r.returncode != 0:
            raise click.ClickException(f"usermod groups failed: {r.stderr.strip()[:200]}")

    # Unified credential.
    r = _priv(["chpasswd"], input_text=f"{target}:{password}\n")
    if r.returncode != 0:
        raise click.ClickException(f"chpasswd failed: {r.stderr.strip()[:200]}")

    # NOPASSWD sudoers (validated with visudo before it counts).
    sudoers = f"/etc/sudoers.d/{target}"
    r = _priv(["tee", sudoers], input_text=f"{target} ALL=(ALL) NOPASSWD:ALL\n")
    if r.returncode != 0:
        raise click.ClickException(f"writing {sudoers} failed: {r.stderr.strip()[:200]}")
    _priv(["chmod", "0440", sudoers])
    r = _priv(["visudo", "-cf", sudoers])
    if r.returncode != 0:
        raise click.ClickException(f"visudo rejected {sudoers}: {r.stderr.strip()[:200]}")

    # Linger so the operator's user services persist without a login session.
    _priv(["loginctl", "enable-linger", target])

    # Cache the Service Tag so the in-cluster app derives the identical PIN.
    if write_service_tag:
        _priv(["install", "-d", "-m", "0755", str(_SERVICE_TAG_CACHE.parent)])
        _priv(["tee", str(_SERVICE_TAG_CACHE)], input_text=f"{tag}\n")

    uid_out = subprocess.run(["id", "-u", target], capture_output=True, text=True, check=False)  # noqa: S603, S607
    uid = int(uid_out.stdout.strip() or "0")
    return uid, pin


@cli.command("ensure-operator")
@click.option("--target", default="delladmin", show_default=True, help="Operator account name.")
@click.option(
    "--skip-service-tag",
    is_flag=True,
    help="Don't write /etc/meeting-scribe/service-tag (testing).",
)
@click.option("--dry-run", is_flag=True, help="Print what would happen; change nothing.")
def ensure_operator(target: str, skip_service_tag: bool, dry_run: bool) -> None:
    """Create + configure the delladmin operator account (idempotent, no reboot).

    \b
    Creates delladmin as a NEW user (UID assigned by useradd - never assumes
    1000 or renames an existing account), sets the unified DellMeetingAdmin<pin>
    credential, NOPASSWD sudo, audio/USB groups, linger, and the service-tag
    cache. Re-running on a box that already has delladmin just re-asserts config.
    Run as root (bootstrap) or as a sudoer.
    """
    tag = _detect_service_tag()
    pin = express_pin(tag) if tag else "0000"
    exists = _user_exists(target)

    click.secho("\n=== meeting-scribe ensure-operator ===", bold=True)
    click.echo(
        f"  account:          {target} ({'exists - re-assert config' if exists else 'will be CREATED (new uid)'})"
    )
    click.echo(f"  service tag:      {tag or '(unreadable - PIN 0000 fallback)'}")
    click.echo(f"  unified password: DellMeetingAdmin{pin}  (web UI + ssh {target}@host)")

    if dry_run:
        click.secho("  (dry-run - no changes made)", fg="cyan")
        return

    uid, pin = _ensure_operator(target, write_service_tag=not skip_service_tag)
    click.secho(f"\n✓ {target} ready (uid={uid}, pin={pin}).", fg="green", bold=True)
    click.echo(
        f"  ssh {target}@<host>  /  web UI: DellMeetingAdmin{pin}\n"
        f"  k3s chart reads `id -u {target}` ({uid}) for pod runAsUser - never hardcode 1000."
    )
