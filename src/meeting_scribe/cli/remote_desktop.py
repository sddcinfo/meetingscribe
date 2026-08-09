"""``meeting-scribe remote-desktop`` - Direction-B lifecycle commands.

Stands up the GB10's own headless X11 desktop and streams it to a browser
over WebRTC, all under a dedicated unprivileged ``ms-remote`` account.

Sub-commands:
  * ``install`` - create the ``ms-remote`` user, generate the loopback
                    source secret, drop launcher scripts + two systemd
                    units, daemon-reload + enable. Idempotent.
  * ``uninstall`` - remove units + launchers (leaves the user + secret).
  * ``up`` / ``down`` / ``status`` - lifecycle.

Privileged writes (``/etc/systemd/system``, ``/usr/local/bin``,
``/etc/meeting-scribe``, useradd) shell out to ``sudo``. The secret is
owned by the meeting-scribe server's run-user (mode 0600); the stream
unit reads it via systemd ``LoadCredential`` (root), never as a cookie.
"""

from __future__ import annotations

import getpass
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import click

from meeting_scribe.cli import cli

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
_PROVISIONING_DIR = _REPO_ROOT / "provisioning"
_SOURCE_UNIT_X = _PROVISIONING_DIR / "systemd" / "meeting-scribe-remote-x.service"
_SOURCE_UNIT_STREAM = _PROVISIONING_DIR / "systemd" / "meeting-scribe-remote-stream.service"

_DEST_UNIT_DIR = Path("/etc/systemd/system")
_DEST_BIN_X = Path("/usr/local/bin/meeting-scribe-remote-x")
_DEST_BIN_STREAM = Path("/usr/local/bin/meeting-scribe-remote-stream")
# The self-contained daemon package is vendored here (world-readable) so
# the unprivileged ms-remote unit can import it: ms-remote cannot traverse
# the operator's home where the repo lives, and ProtectHome= hides it.
_VENDOR_DIR = Path("/usr/local/lib/meeting-scribe-remote")
_SRC_PKG = _REPO_ROOT / "src" / "meeting_scribe" / "remote_desktop"
_SECRET_DIR = Path("/etc/meeting-scribe")
_SECRET_PATH = _SECRET_DIR / "screen-source.key"

_REMOTE_USER = "ms-remote"
_REMOTE_HOME = "/var/lib/ms-remote"
_UNIT_X = "meeting-scribe-remote-x.service"
_UNIT_STREAM = "meeting-scribe-remote-stream.service"

# Physical mode: capture the REAL seat0 console (see remote_desktop/discovery.py).
# A root auth helper publishes the live display + cookie; the stream stays
# unprivileged (ms-remote).
_SOURCE_UNIT_PHYS_AUTH = (
    _PROVISIONING_DIR / "systemd" / "meeting-scribe-remote-physical-auth.service"
)
_SOURCE_UNIT_PHYS = _PROVISIONING_DIR / "systemd" / "meeting-scribe-remote-physical.service"
_DEST_BIN_PHYS_AUTH = Path("/usr/local/bin/meeting-scribe-remote-physical-auth")
_DEST_BIN_PHYS = Path("/usr/local/bin/meeting-scribe-remote-physical")
_UNIT_PHYS_AUTH = "meeting-scribe-remote-physical-auth.service"
_UNIT_PHYS = "meeting-scribe-remote-physical.service"

# Headless 1080p: with no HDMI attached the NVIDIA driver defaults to an
# unstable/oversized mode; a synthetic EDID pins the 1080p the remote desktop
# wants (see provisioning/xorg).
_XORG_SRC_DIR = _PROVISIONING_DIR / "xorg"
_XORG_CONF_DEST = Path("/etc/X11/xorg.conf.d/20-headless-1080.conf")
_EDID_DEST = Path("/etc/X11/edid-1080p.bin")


@cli.group("remote-desktop")
def remote_desktop_group():
    """Browser remote-desktop of the GB10 (Xvfb + WebRTC) lifecycle."""


def _sudo(*argv: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["sudo", *argv], check=check)  # noqa: S603, S607


def _secret_owner() -> str:
    """The user that must be able to READ the source secret: the SERVICE operator.

    meeting-scribe runs as a per-operator *user* systemd unit (e.g. delladmin),
    NOT a system unit as root. This secret is the ONLY credential for
    ``/api/ws/screen/source``, so it must be owned by the account that reads it.
    Resolving it from ``$SUDO_USER`` (the login that ran this install via
    sudo) left the key owned by that login's user:group while the ``delladmin``
    server read it - the screen-source HMAC then failed closed. Resolve the provisioned
    operator account instead; fall back to ``$SUDO_USER`` / the current user only
    on a dev box that has no provisioned operator. Ownership stays 0600 owner-only
    (the operator's private group), never a shared admin group.
    """
    from meeting_scribe.cli.operator_ctx import operator_home, operator_user

    if operator_home() is not None:
        return operator_user()
    return os.environ.get("SUDO_USER") or getpass.getuser()


def _provision_user() -> None:
    """Create the unprivileged ms-remote account + GPU groups (idempotent)."""
    exists = subprocess.run(["id", _REMOTE_USER], capture_output=True, check=False).returncode == 0  # noqa: S603, S607
    if not exists:
        _sudo(
            "useradd",
            "--system",
            "--home-dir",
            _REMOTE_HOME,
            "--create-home",
            "--shell",
            "/usr/sbin/nologin",
            _REMOTE_USER,
        )
        click.echo(click.style(f"    created user {_REMOTE_USER}", fg="cyan"))
    # video/render for /dev/nvidia* (NVENC). Idempotent.
    _sudo("usermod", "-aG", "video,render", _REMOTE_USER, check=False)


def _generate_secret() -> None:
    """Ensure the source secret exists, owned by the operator, mode 0600.

    The value is NOT rotated on re-install (a running daemon + the server
    share it, so churning it would break an active session); but ownership
    and mode are re-asserted every time so an earlier wrong owner is
    repaired idempotently.
    """
    _sudo("mkdir", "-p", str(_SECRET_DIR))
    owner = _secret_owner()
    if not _SECRET_PATH.exists():
        # Stage through a RANDOM-named, 0600 tempfile. The old fixed
        # /tmp/screen-source.key was world-readable for its lifetime
        # (write_text creates 0666 minus umask) and a predictable name in
        # a shared directory, so a pre-planted symlink could redirect the
        # secret and any local user could read it in transit; a failed
        # install also left the plaintext behind forever. mkstemp gives
        # 0600 + O_EXCL, and the finally always removes the staging copy.
        fd, tmp_name = tempfile.mkstemp(prefix="ms-remote-secret.")
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "w") as fh:
                fh.write(secrets.token_hex(32) + "\n")
            # Owner-only read; root (the system manager's LoadCredential)
            # can still read it for the unprivileged daemon's credential.
            _sudo("install", "-m", "0600", "-o", owner, "-g", owner, str(tmp), str(_SECRET_PATH))
        finally:
            tmp.unlink(missing_ok=True)
        click.echo(click.style(f"    generated source secret (owner {owner})", fg="cyan"))
    else:
        _sudo("chown", f"{owner}:{owner}", str(_SECRET_PATH))
        _sudo("chmod", "0600", str(_SECRET_PATH))


def _vendor_daemon() -> None:
    """Copy the self-contained ``remote_desktop`` package to a system path
    the unprivileged ms-remote unit can read.

    The repo lives in the operator's home, which ms-remote cannot traverse
    (and ``ProtectHome=`` hides anyway), so PYTHONPATH into the repo fails
    with ModuleNotFoundError. Vendoring to ``/usr/local/lib`` also survives
    an operator rename. The package only imports stdlib + apt ``gi``/
    ``Xlib``/``websockets``, so no other meeting_scribe code is needed.
    """
    if not _SRC_PKG.is_dir():
        raise click.ClickException(f"daemon package missing: {_SRC_PKG}")
    _sudo("mkdir", "-p", str(_VENDOR_DIR))
    _sudo("rm", "-rf", str(_VENDOR_DIR / "remote_desktop"))
    _sudo("cp", "-rT", str(_SRC_PKG), str(_VENDOR_DIR / "remote_desktop"))
    _sudo("chmod", "-R", "a+rX", str(_VENDOR_DIR))


def _install_launcher(dest: Path, module: str) -> None:
    """Drop a launcher that runs ``module`` under the SYSTEM python.

    The daemon needs apt ``python3-gi``/``python3-xlib``/``python3-websockets``
    (the mise venv lacks them), so we exec ``/usr/bin/python3`` with the
    vendored package dir on PYTHONPATH rather than the venv interpreter.
    """
    body = (
        "#!/bin/sh\n"
        "# Auto-generated by `meeting-scribe remote-desktop install`.\n"
        f'exec env PYTHONPATH={_VENDOR_DIR} /usr/bin/python3 -m {module} "$@"\n'
    )
    tmp = Path(tempfile.gettempdir()) / dest.name
    tmp.write_text(body)
    _sudo("install", "-m", "0755", str(tmp), str(dest))
    tmp.unlink(missing_ok=True)


def _sudo_install_unit(src: Path) -> None:
    if not src.exists():
        raise click.ClickException(f"source unit missing: {src}")
    _sudo("install", "-m", "0644", str(src), str(_DEST_UNIT_DIR / src.name))


@remote_desktop_group.command("install")
@click.option("--no-start", is_flag=True, help="Install but do not start the services.")
def remote_desktop_install(no_start: bool) -> None:
    """Provision the ms-remote desktop streaming stack (idempotent)."""
    _provision_user()
    _generate_secret()
    _vendor_daemon()
    _install_launcher(_DEST_BIN_X, "remote_desktop.xsession")
    _install_launcher(_DEST_BIN_STREAM, "remote_desktop.stream")
    _sudo_install_unit(_SOURCE_UNIT_X)
    _sudo_install_unit(_SOURCE_UNIT_STREAM)
    _sudo("systemctl", "daemon-reload")
    _sudo("systemctl", "enable", _UNIT_X, _UNIT_STREAM, check=False)
    click.echo(click.style("Remote-desktop units installed.", fg="green"))
    if not no_start:
        # Starting the stream pulls in the X session via Requires=.
        _sudo("systemctl", "start", _UNIT_STREAM, check=False)


@remote_desktop_group.command("uninstall")
def remote_desktop_uninstall() -> None:
    """Remove units + launchers (leaves the ms-remote user + secret)."""
    _sudo("systemctl", "stop", _UNIT_X, check=False)
    _sudo("systemctl", "disable", _UNIT_X, _UNIT_STREAM, check=False)
    for path in (
        _DEST_UNIT_DIR / _UNIT_X,
        _DEST_UNIT_DIR / _UNIT_STREAM,
        _DEST_BIN_X,
        _DEST_BIN_STREAM,
    ):
        _sudo("rm", "-f", str(path), check=False)
    _sudo("rm", "-rf", str(_VENDOR_DIR), check=False)
    _sudo("systemctl", "daemon-reload", check=False)
    click.echo(click.style("Remote-desktop units removed.", fg="green"))


@remote_desktop_group.command("up")
def remote_desktop_up() -> None:
    """Start the headless desktop + WebRTC source daemon."""
    _sudo("systemctl", "start", _UNIT_STREAM)
    click.echo(click.style("Remote desktop started.", fg="green"))


@remote_desktop_group.command("down")
def remote_desktop_down() -> None:
    """Stop the desktop stack (X session + stream cycle together)."""
    _sudo("systemctl", "stop", _UNIT_X)
    click.echo(click.style("Remote desktop stopped.", fg="green"))


@remote_desktop_group.command("status")
def remote_desktop_status() -> None:
    """Print service state for both units."""
    for unit in (_UNIT_X, _UNIT_STREAM):
        rc = subprocess.run(  # noqa: S603
            ["systemctl", "is-active", unit],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,  # noqa: S607
        )
        state = rc.stdout.strip() or "unknown"
        color = "green" if state == "active" else "yellow"
        click.echo(f"{unit:42s} {click.style(state, fg=color)}")
    if not _SECRET_PATH.exists():
        click.echo(click.style("warning: source secret not generated (run install)", fg="yellow"))
        sys.exit(0)


@remote_desktop_group.group("physical")
def physical_group():
    """Capture the REAL seat0 console (GDM greeter + your GNOME session)."""


_PHYS_BOUNDARY_NOTE = (
    "Physical mode streams the real seat0 console, so browser input drives the "
    "live machine. The gate is unchanged (admin cookie + single-use ticket + "
    "loopback source secret). Only the small auth helper is root; the stream "
    "daemon stays unprivileged (ms-remote)."
)


def _hdmi_connected() -> bool:
    """True if any DRM connector reports a physically attached monitor.

    Guards the headless-1080p force: on a box with a real display the forced
    EDID would override the monitor's native mode, so we only pin 1080p when the
    seat is genuinely headless (the appliance case).
    """
    import glob

    for status in glob.glob("/sys/class/drm/*/status"):
        try:
            with open(status, encoding="utf-8") as fh:
                if fh.read().strip() == "connected":
                    return True
        except OSError:
            continue
    return False


def _install_headless_resolution() -> None:
    """Stage the headless 1080p xorg config + a generated EDID.

    The GB10 has no HDMI attached, so the driver otherwise defaults to an
    unstable/oversized mode; the browser remote desktop needs a stable 1080p.
    This only stages the files: applying them restarts the greeter, so the
    caller is told to run ``systemctl restart gdm`` when ready. Skipped when a
    real monitor is attached so we never override a physical display.
    """
    if _hdmi_connected():
        click.echo(
            click.style(
                "    a monitor is attached; leaving the display resolution alone.", fg="yellow"
            )
        )
        return
    conf = _XORG_SRC_DIR / "20-headless-1080.conf"
    gen = _XORG_SRC_DIR / "gen_edid.py"
    if not conf.exists() or not gen.exists():
        raise click.ClickException(f"headless-resolution assets missing under {_XORG_SRC_DIR}")
    fd, tmp = tempfile.mkstemp(prefix="edid-1080p.")
    os.close(fd)
    try:
        subprocess.run([sys.executable, str(gen), tmp], check=True)  # noqa: S603
        _sudo("install", "-m", "0644", tmp, str(_EDID_DEST))
    finally:
        Path(tmp).unlink(missing_ok=True)
    _sudo("install", "-D", "-m", "0644", str(conf), str(_XORG_CONF_DEST))
    click.echo(click.style("    staged headless 1080p xorg config + EDID", fg="cyan"))


@physical_group.command("install")
@click.option("--no-start", is_flag=True, help="Install but do not start the services.")
@click.option("--no-resolution", is_flag=True, help="Skip staging the headless 1080p xorg config.")
def physical_install(no_start: bool, no_resolution: bool) -> None:
    """Provision the physical seat0 capture stack (idempotent)."""
    if shutil.which("xdpyinfo") is None:
        raise click.ClickException(
            "xdpyinfo not found: physical mode validates the display with it. "
            "Install it with: sudo apt-get install -y x11-utils"
        )
    _provision_user()
    _generate_secret()
    _vendor_daemon()
    _install_launcher(_DEST_BIN_PHYS_AUTH, "remote_desktop.discovery")
    _install_launcher(_DEST_BIN_PHYS, "remote_desktop.stream")
    _sudo_install_unit(_SOURCE_UNIT_PHYS_AUTH)
    _sudo_install_unit(_SOURCE_UNIT_PHYS)
    if not no_resolution:
        _install_headless_resolution()
    _sudo("systemctl", "daemon-reload")
    _sudo("systemctl", "enable", _UNIT_PHYS_AUTH, _UNIT_PHYS, check=False)
    click.echo(click.style("Physical remote-desktop units installed.", fg="green"))
    if not no_resolution:
        click.echo(
            click.style(
                "Headless 1080p staged. Apply with: sudo systemctl restart gdm "
                "(drops the greeter briefly).",
                fg="yellow",
            )
        )
    click.echo(click.style(_PHYS_BOUNDARY_NOTE, fg="yellow"))
    if not no_start:
        # Starting the stream pulls in the auth helper via Requires=, and its
        # Conflicts= stops the sandbox source.
        _sudo("systemctl", "start", _UNIT_PHYS, check=False)


@physical_group.command("uninstall")
def physical_uninstall() -> None:
    """Remove the physical units + launchers (leaves the ms-remote user + secret)."""
    _sudo("systemctl", "stop", _UNIT_PHYS, _UNIT_PHYS_AUTH, check=False)
    _sudo("systemctl", "disable", _UNIT_PHYS, _UNIT_PHYS_AUTH, check=False)
    for path in (
        _DEST_UNIT_DIR / _UNIT_PHYS,
        _DEST_UNIT_DIR / _UNIT_PHYS_AUTH,
        _DEST_BIN_PHYS,
        _DEST_BIN_PHYS_AUTH,
    ):
        _sudo("rm", "-f", str(path), check=False)
    _sudo("systemctl", "daemon-reload", check=False)
    click.echo(click.style("Physical remote-desktop units removed.", fg="green"))


@physical_group.command("up")
def physical_up() -> None:
    """Start the physical seat0 capture (stops the sandbox source)."""
    _sudo("systemctl", "start", _UNIT_PHYS)
    click.echo(click.style("Physical remote desktop started.", fg="green"))
    click.echo(click.style(_PHYS_BOUNDARY_NOTE, fg="yellow"))


@physical_group.command("down")
def physical_down() -> None:
    """Stop the physical seat0 capture (auth helper + stream)."""
    _sudo("systemctl", "stop", _UNIT_PHYS, _UNIT_PHYS_AUTH)
    click.echo(click.style("Physical remote desktop stopped.", fg="green"))


@physical_group.command("status")
def physical_status() -> None:
    """Print service state, the resolved daemon user, and runtime freshness."""
    for unit in (_UNIT_PHYS_AUTH, _UNIT_PHYS):
        rc = subprocess.run(  # noqa: S603
            ["systemctl", "is-active", unit],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,  # noqa: S607
        )
        state = rc.stdout.strip() or "unknown"
        color = "green" if state == "active" else "yellow"
        click.echo(f"{unit:48s} {click.style(state, fg=color)}")
    # Confirm the privilege split: the stream must run unprivileged.
    who = subprocess.run(  # noqa: S603
        ["systemctl", "show", "-p", "User", "--value", _UNIT_PHYS],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    stream_user = who or "unknown"
    color = "green" if stream_user == _REMOTE_USER else "red"
    click.echo(f"{'stream daemon user':48s} {click.style(stream_user, fg=color)}")
    display_file = Path("/run/ms-remote-physical/display")
    if display_file.exists():
        display = display_file.read_text(encoding="utf-8").strip()
        click.echo(f"{'published seat0 display':48s} {click.style(display, fg='green')}")
    else:
        click.echo(
            f"{'published seat0 display':48s} {click.style('none (no active X session yet)', fg='yellow')}"
        )
