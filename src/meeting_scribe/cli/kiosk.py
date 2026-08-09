"""``meeting-scribe kiosk`` - HDMI kiosk lifecycle commands.

Sub-commands:
  * ``meeting-scribe kiosk install`` - drop systemd units + udev rule
                                         + symlink the runtime entry,
                                         then daemon-reload + reload
                                         udev rules. Idempotent.
  * ``meeting-scribe kiosk uninstall`` - reverse of install.
  * ``meeting-scribe kiosk up`` - systemctl start kiosk.service.
  * ``meeting-scribe kiosk down`` - systemctl stop kiosk.service.
  * ``meeting-scribe kiosk status`` - systemctl status JSON.
  * ``meeting-scribe kiosk run-runtime`` - cage's ExecStart payload;
       owns the runtime loop (mode enumeration, chromium launch, DPMS).

Privileged file system writes (under ``/etc/systemd/system`` and
``/etc/udev/rules.d``) require sudo; the install / uninstall commands
shell out to ``sudo`` directly. The other lifecycle verbs run as the
operator's user with no extra privileges.
"""

from __future__ import annotations

import getpass
import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import click

from meeting_scribe.cli import cli

# Source files in the repo (shipped under provisioning/).
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
_PROVISIONING_DIR = _REPO_ROOT / "provisioning"
_SOURCE_UNIT_KIOSK = _PROVISIONING_DIR / "systemd" / "meeting-scribe-kiosk.service"
_SOURCE_UNIT_HOTPLUG = _PROVISIONING_DIR / "systemd" / "meeting-scribe-kiosk-hotplug.service"
_SOURCE_UDEV_RULE = _PROVISIONING_DIR / "udev" / "85-meeting-scribe-hdmi-hotplug.rules"

# Installed paths.
_DEST_UNIT_DIR = Path("/etc/systemd/system")
_DEST_UDEV_DIR = Path("/etc/udev/rules.d")
_DEST_BIN = Path("/usr/local/bin/meeting-scribe-kiosk-runtime")


@cli.group("kiosk")
def kiosk_group():
    """HDMI kiosk (cage + chromium) lifecycle commands."""


def _operator_identity() -> tuple[str, int]:
    """Return the (username, uid) the kiosk should run as.

    The kiosk runs as the desktop operator. Resolution prefers the user
    actually running the install, and only consults ``SUDO_USER`` when
    that user is ``root``. This matters on the appliance: provisioning runs
    the installer via ``sudo -u delladmin meeting-scribe ...``, which leaves
    ``SUDO_USER`` pointing at the bootstrap *caller* (often root or the
    human admin), not the operator. A naive ``SUDO_USER``-first read would
    then render the units for the wrong account, so the kiosk would launch
    against a non-existent home / runtime dir. Preferring the current
    non-root user fixes both ``sudo -u delladmin`` (operator = delladmin)
    and a bare ``sudo meeting-scribe kiosk install`` by an admin (current
    user is root, so fall back to SUDO_USER = the admin). The unit
    templates carry ``__SCRIBE_USER__`` / ``__SCRIBE_UID__`` placeholders so
    the resolved account is baked in at install time.
    """
    user = getpass.getuser()
    if user == "root":
        user = os.environ.get("SUDO_USER") or "root"
    return user, pwd.getpwnam(user).pw_uid


def _sudo_install(src: Path, dest_dir: Path, mode: str = "0644") -> None:
    """Render unit placeholders and copy ``src`` into ``dest_dir`` as root."""
    if not src.exists():
        raise click.ClickException(f"source file missing: {src}")
    dest = dest_dir / src.name
    user, uid = _operator_identity()
    rendered = src.read_text().replace("__SCRIBE_USER__", user).replace("__SCRIBE_UID__", str(uid))
    with tempfile.NamedTemporaryFile(
        "w", delete=False, dir=tempfile.gettempdir(), suffix=src.suffix
    ) as fh:
        fh.write(rendered)
        staged = Path(fh.name)
    try:
        subprocess.run(["sudo", "install", "-m", mode, str(staged), str(dest)], check=True)  # noqa: S603, S607
    finally:
        staged.unlink(missing_ok=True)


def _sudo_symlink(target: Path, link: Path) -> None:
    """Create / replace ``link`` -> ``target`` (root-owned)."""
    subprocess.run(["sudo", "ln", "-sfn", str(target), str(link)], check=True)  # noqa: S603, S607


def _sudo_remove(path: Path) -> None:
    """Remove ``path`` if present (silently)."""
    subprocess.run(["sudo", "rm", "-f", str(path)], check=False)  # noqa: S603, S607


def _gdm_present() -> bool:
    """True when gdm.service exists on this host (it won't on non-GNOME)."""
    rc = subprocess.run(
        ["systemctl", "list-unit-files", "gdm.service"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    return "gdm.service" in rc.stdout


def _mask_gdm() -> None:
    """Mask + stop gdm so the graphical login never races the kiosk for the
    DRM seat on tty1. Without this, GDM's Xorg (``-novtswitch -keeptty``)
    holds DRM master and cage times out grabbing the wlroots backend
    (observed 2026-05-14 on the GB10 - "Timeout waiting session to become
    active"). Mask is persistent, so it is the boot-time guarantee; the
    kiosk.service ``Conflicts=gdm.service`` covers live transitions."""
    if not _gdm_present():
        return
    subprocess.run(["sudo", "systemctl", "mask", "gdm.service"], check=False)  # noqa: S607
    subprocess.run(["sudo", "systemctl", "stop", "gdm.service"], check=False)  # noqa: S607


def _unmask_gdm(start: bool = True) -> None:
    """Reverse :func:`_mask_gdm` so the normal desktop login returns."""
    if not _gdm_present():
        return
    subprocess.run(["sudo", "systemctl", "unmask", "gdm.service"], check=False)  # noqa: S607
    if start:
        subprocess.run(["sudo", "systemctl", "start", "gdm.service"], check=False)  # noqa: S607


def _set_hdmi_enabled(value: bool) -> None:
    """Persist the ``hdmi_enabled`` opt-in flag the hotplug reactor reads."""
    from meeting_scribe.server_support.settings_store import (
        _load_settings_override,
        _save_settings_override,
    )

    overrides = _load_settings_override()
    overrides["hdmi_enabled"] = value
    _save_settings_override(overrides)


@kiosk_group.command("install")
@click.option("--no-start", is_flag=True, help="Install units but do not start the kiosk service.")
def kiosk_install(no_start: bool) -> None:
    """Install systemd units + udev rule for the HDMI kiosk (dormant)."""
    from meeting_scribe.server_support.settings_store import _effective_hdmi_enabled

    # Locate the kiosk-runtime entry point. The Python script lives in
    # the package as ``meeting_scribe.kiosk.runtime``; we exec it via
    # the meeting-scribe venv's python.
    venv_python = (
        _REPO_ROOT / ".venv" / "bin" / "python3"
        if (_REPO_ROOT / ".venv" / "bin" / "python3").exists()
        else Path(sys.executable)
    )

    # Drop a tiny launcher script at the canonical /usr/local/bin path
    # that the systemd unit's ExecStart references. Using a script
    # wrapper (rather than symlinking python directly) means the unit
    # can stay stable even if the venv path moves.
    launcher_body = (
        "#!/bin/sh\n"
        "# Auto-generated by `meeting-scribe kiosk install`.\n"
        "# Hands off into the kiosk runtime owned by the meeting-scribe venv.\n"
        f'exec {venv_python} -m meeting_scribe.kiosk.runtime "$@"\n'
    )

    # PR2: TMPDIR-honoring so a dev sidecar's ``kiosk install`` doesn't
    # race the production install over the same scratch path.
    tmp_launcher = Path(tempfile.gettempdir()) / "meeting-scribe-kiosk-runtime"
    tmp_launcher.write_text(launcher_body)
    subprocess.run(["sudo", "install", "-m", "0755", str(tmp_launcher), str(_DEST_BIN)], check=True)  # noqa: S603, S607
    tmp_launcher.unlink(missing_ok=True)

    _sudo_install(_SOURCE_UNIT_KIOSK, _DEST_UNIT_DIR)
    _sudo_install(_SOURCE_UNIT_HOTPLUG, _DEST_UNIT_DIR)
    _sudo_install(_SOURCE_UDEV_RULE, _DEST_UDEV_DIR)

    # Reload systemd + udev so the new units / rules take effect now.
    subprocess.run(["sudo", "systemctl", "daemon-reload"], check=True)  # noqa: S607
    subprocess.run(["sudo", "udevadm", "control", "--reload-rules"], check=True)  # noqa: S607
    subprocess.run(["sudo", "udevadm", "trigger", "--subsystem-match=drm"], check=False)  # noqa: S607

    # Enable the hotplug oneshot so it fires on subsequent DRM events.
    subprocess.run(
        ["sudo", "systemctl", "enable", "meeting-scribe-kiosk-hotplug.service"],  # noqa: S607
        check=False,
    )

    # Install reconciles gdm with the opt-in state in BOTH directions. The
    # mask lives in /etc/systemd, which outlives every wipe/re-provision: a
    # box that once ran the kiosk keeps gdm masked forever unless a
    # kiosk-off install unmasks it, leaving the HDMI port on bare console
    # TTYs (the 2026-07-02 R2R box). Enabled appliances survive a
    # re-provision; disabled ones get the normal desktop login back.
    if _effective_hdmi_enabled():
        _mask_gdm()
        click.echo(click.style("    hdmi_enabled=true: gdm.service masked + stopped", fg="cyan"))
    else:
        _unmask_gdm()
        click.echo(
            click.style(
                "    hdmi_enabled=false: gdm.service unmasked (desktop login on HDMI)",
                fg="cyan",
            )
        )

    click.echo(click.style("HDMI kiosk units installed (dormant until enabled).", fg="green"))

    if not no_start and _effective_hdmi_enabled():
        # Best-effort start: if the cable is already connected the
        # hotplug oneshot may already have brought the kiosk up.
        subprocess.run(
            ["sudo", "systemctl", "start", "meeting-scribe-kiosk-hotplug.service"],  # noqa: S607
            check=False,
        )


@kiosk_group.command("uninstall")
def kiosk_uninstall() -> None:
    """Remove systemd units + udev rule + launcher script."""
    subprocess.run(["sudo", "systemctl", "stop", "meeting-scribe-kiosk.service"], check=False)  # noqa: S607
    subprocess.run(
        ["sudo", "systemctl", "disable", "meeting-scribe-kiosk-hotplug.service"],  # noqa: S607
        check=False,
    )
    _sudo_remove(_DEST_UNIT_DIR / "meeting-scribe-kiosk.service")
    _sudo_remove(_DEST_UNIT_DIR / "meeting-scribe-kiosk-hotplug.service")
    _sudo_remove(_DEST_UDEV_DIR / "85-meeting-scribe-hdmi-hotplug.rules")
    _sudo_remove(_DEST_BIN)
    # Reverse the mask gdm.service did during install; harmless when
    # gdm wasn't masked (systemctl unmask exits 0 on already-unmasked).
    rc = subprocess.run(
        ["systemctl", "list-unit-files", "gdm.service"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    if "gdm.service" in rc.stdout:
        subprocess.run(["sudo", "systemctl", "unmask", "gdm.service"], check=False)  # noqa: S607
    subprocess.run(["sudo", "systemctl", "daemon-reload"], check=False)  # noqa: S607
    subprocess.run(["sudo", "udevadm", "control", "--reload-rules"], check=False)  # noqa: S607
    click.echo(click.style("HDMI kiosk units removed.", fg="green"))


@kiosk_group.command("up")
def kiosk_up() -> None:
    """Start the kiosk service (cage + chromium) on tty7."""
    subprocess.run(["sudo", "systemctl", "start", "meeting-scribe-kiosk.service"], check=True)  # noqa: S607
    click.echo(click.style("HDMI kiosk started.", fg="green"))


@kiosk_group.command("down")
def kiosk_down() -> None:
    """Stop the kiosk service."""
    subprocess.run(["sudo", "systemctl", "stop", "meeting-scribe-kiosk.service"], check=True)  # noqa: S607
    click.echo(click.style("HDMI kiosk stopped.", fg="green"))


@kiosk_group.command("enable")
def kiosk_enable() -> None:
    """Opt the HDMI port into kiosk mode (persistent).

    Sets ``hdmi_enabled=true`` and masks gdm so the kiosk owns the DRM
    seat, then fires the hot-plug reactor so the kiosk comes up now if a
    monitor is attached. This is the explicit opt-in: a freshly provisioned
    appliance leaves the normal desktop login on the HDMI port until this
    runs (or the operator flips the toggle in the admin Settings page).
    """
    _set_hdmi_enabled(True)
    _mask_gdm()
    subprocess.run(
        ["sudo", "systemctl", "start", "meeting-scribe-kiosk-hotplug.service"],  # noqa: S607
        check=False,
    )
    click.echo(
        click.style("HDMI kiosk enabled (gdm masked; kiosk owns the HDMI port).", fg="green")
    )


@kiosk_group.command("disable")
def kiosk_disable() -> None:
    """Opt the HDMI port back out of kiosk mode (persistent).

    Sets ``hdmi_enabled=false``, stops the kiosk, and unmasks + starts gdm
    so the normal GB10 desktop login returns on the HDMI port. The units
    stay installed (dormant), so re-enabling later is a single command.
    """
    _set_hdmi_enabled(False)
    subprocess.run(["sudo", "systemctl", "stop", "meeting-scribe-kiosk.service"], check=False)  # noqa: S607
    _unmask_gdm()
    click.echo(click.style("HDMI kiosk disabled (normal desktop login restored).", fg="green"))


@kiosk_group.command("mode")
@click.argument("mode", required=False, type=click.Choice(["transcript", "screencast"]))
def kiosk_mode(mode: str | None) -> None:
    """Show or set the HDMI kiosk display mode.

    ``transcript`` (default) shows the live transcript popout;
    ``screencast`` loads the Direction-A WebRTC receiver so a laptop can
    mirror its screen onto the HDMI output. Changing the mode relaunches
    the kiosk's chromium onto the matching page within a few seconds (the
    runtime watches the settings file).
    """
    from meeting_scribe.server_support.settings_store import (
        _load_settings_override,
        _save_settings_override,
    )

    overrides = _load_settings_override()
    if mode is None:
        click.echo(overrides.get("kiosk_mode", "transcript"))
        return
    overrides["kiosk_mode"] = mode
    _save_settings_override(overrides)
    click.echo(click.style(f"kiosk_mode = {mode} (chromium will relaunch)", fg="green"))


@kiosk_group.command("status")
@click.option("--json", "as_json", is_flag=True, help="JSON output.")
def kiosk_status(as_json: bool) -> None:
    """Print systemd + HDMI status snapshot."""
    rc = subprocess.run(
        ["systemctl", "is-active", "meeting-scribe-kiosk.service"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    is_active = rc.stdout.strip() == "active"

    # Read via the same resolver the runtime writes through (honors
    # MEETING_SCRIBE_HDMI_STATUS_PATH / TMPDIR). The old hardcoded
    # /run/meeting-scribe path never matched the runtime's write path, so
    # `kiosk status` always reported "not started" even when it was running.
    from meeting_scribe.kiosk import hdmi_status as _hs

    hdmi_status = _hs.read_status()
    started = hdmi_status.get("source") not in ("sentinel", "stale")

    if as_json:
        click.echo(json.dumps({"active": is_active, "hdmi_status": hdmi_status}, indent=2))
        return

    click.echo(f"service:   {'active' if is_active else 'inactive'}")
    if not started:
        click.echo(f"hdmi:      (no live status snapshot, source={hdmi_status.get('source')})")
    else:
        click.echo(
            f"hdmi:      connected={hdmi_status.get('connected')} "
            f"mode={hdmi_status.get('current_mode')} "
            f"rotation={hdmi_status.get('rotation')}"
        )


@kiosk_group.command("mint-nonce")
def kiosk_mint_nonce() -> None:
    """Mint a single-use bootstrap nonce (admin-authenticated).

    Hits ``POST /api/admin/kiosk/mint-nonce`` via the CLI's standard
    admin auth helper so the kiosk-runtime can exchange the result for
    a ``scribe_kiosk`` cookie at ``/kiosk-bootstrap``.
    """
    from meeting_scribe.cli._common import UnauthenticatedRedirect, _api_request

    try:
        parsed = _api_request("/api/admin/kiosk/mint-nonce", method="POST")
    except UnauthenticatedRedirect as exc:
        raise click.ClickException(
            f"mint-nonce failed: server redirected to {exc.suffix} (admin auth required)"
        ) from None
    if not isinstance(parsed, dict):
        raise click.ClickException("mint-nonce failed: no JSON response (admin auth?)")
    click.echo(parsed.get("nonce", ""))


@kiosk_group.command("run-runtime", hidden=True)
def kiosk_run_runtime() -> None:
    """Hidden entry point invoked by the systemd unit inside the cage
    session. Not for interactive use; users want ``kiosk up`` instead.
    """
    # Quiet import-time check that cage / wlr-randr / chromium snap
    # are actually present. Surfaces a clean message instead of a
    # cryptic ENOENT from inside cage.
    for tool in ("wlr-randr", "chromium"):
        if shutil.which(tool) is None:
            click.echo(
                f"meeting-scribe kiosk: missing tool {tool!r} on PATH",
                err=True,
            )
    from meeting_scribe.kiosk.runtime import main as _runtime_main

    _runtime_main()
