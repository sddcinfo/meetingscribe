"""meeting-scribe host-setup - Python port of the bootstrap.sh privileged host-config.

The 1000-line shell ``bootstrap.sh`` is gone; the host-level configuration it
performed (apt packages, WiFi regdomain, kernel sysctl, speakerphone udev, the
root helper + mDNS system units, ``setcap`` on the operator venv, locale persist)
moves here as ``subprocess.run`` calls that ``provision`` invokes early.

It runs inside ``provision`` as the ``delladmin`` operator and uses ``sudo -n``
for the privileged bits (the operator has NOPASSWD sudo via ``ensure-operator``);
it also runs standalone as root (``meeting-scribe host-setup``). It is NOT wrapped
in ``@operator_command`` - like ``ensure-operator`` it configures the host *for*
the operator by resolved path, never by re-execing into a different user.

Every step is idempotent and best-effort: a failing optional step warns and keeps
going (matching the old ``|| echo WARN`` shell idiom) so a single missing source
file or unavailable tool never aborts the whole provision. The operator's
NOPASSWD sudo grant (written by ``ensure-operator``) replaces the old scoped
``/etc/sudoers.d/meeting-scribe`` fragment - the service calls ``nmcli``/``iw``/
``setcap`` directly through it, so that fragment is intentionally not re-created.
"""

from __future__ import annotations

import getpass
import os
import pwd
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import click

from meeting_scribe import paths
from meeting_scribe.cli import cli, operator_ctx
from meeting_scribe.config import PROJECT_ROOT

# apt packages the appliance needs beyond the base image: ffmpeg + the audio
# libs for capture/playback, rfkill/iw for the WiFi AP, ipset for the captive
# per-IP allowlist. The kernel ip_set modules ship with the stock kernel; only
# the userspace tools need installing. buildah: the offline image path
# (`k3s images-load`, `upgrade --offline`) is a rootless daemonless build -
# without it a box cannot rebuild images when ghcr is unreachable or a chart
# tag is not published yet (the 2026-07-02 R2R box).
_APT_PACKAGES = (
    "ffmpeg",
    "libportaudio2",
    "libsndfile1",
    "rfkill",
    "iw",
    "ipset",
    "buildah",
    # Browser remote desktop (`remote-desktop physical`): the vendored daemon
    # captures + encodes the seat0 console over WebRTC and injects input under
    # the SYSTEM python, so its runtime is apt packages, not the mise venv.
    # gstreamer plugins-bad carries nvh264enc (NVENC) + webrtcbin; the gir1.2-*
    # typelibs are what `gi.require_version("GstWebRTC"/"GstSdp"/"Gst")` loads
    # (the plugin packages alone do NOT ship them); x11-utils is xdpyinfo, the
    # display-readiness probe the units gate on. gstreamer1.0-nice is webrtcbin's
    # ICE transport: without it webrtcbin cannot build a transceiver, so linking
    # the H264 payloader fails ("sendrecv can't handle caps") and the stream
    # never produces video. libnice10 (the library) is NOT enough; the plugin
    # wrapper is a separate package.
    "python3-gi",
    "python3-xlib",
    "python3-websockets",
    "gstreamer1.0-plugins-base",
    "gstreamer1.0-plugins-good",
    "gstreamer1.0-plugins-bad",
    "gstreamer1.0-nice",
    "gir1.2-gstreamer-1.0",
    "gir1.2-gst-plugins-base-1.0",
    "gir1.2-gst-plugins-bad-1.0",
    "x11-utils",
    # Glasses lens OCR read-back (best-effort quality check on the live preview):
    # the host tesseract binary + Japanese language data. English (eng) ships
    # with the base tesseract-ocr package; jpn is a separate data package. Absent
    # at runtime, the lens verdict is "unavailable" and the preview still works.
    "tesseract-ocr",
    "tesseract-ocr-jpn",
)

# DGX OOBE units run their own captive hotspot on :80 - they collide head-on
# with meeting-scribe's AP + portal, so we stop/disable/mask them.
_OOBE_UNITS = (
    "dgx-oobe.service",
    "dgx-oobe-admin.service",
    "dgx-oobe-hotspot.service",
    "dgx-oobe-hotspot-watchdog.service",
    "dgx-dashboard.service",
    "dgx-dashboard-admin.service",
)
_OOBE_NM_PROFILES = ("OobeHotspot", "DgxHotspot")

_OPTIONAL_APT_SOURCES = ("ai-workbench-desktop",)

_TZ_TO_CC = {
    "Europe/London": "GB",
    "Asia/Tokyo": "JP",
    "Asia/Shanghai": "CN",
    "Asia/Singapore": "SG",
}
_LANG_PREFIX_PAIR = {
    "en": "en,ja",
    "ja": "ja,en",
    "es": "es,en",
    "fr": "fr,en",
    "de": "de,en",
    "zh": "zh,en",
    "ko": "ko,en",
}


# --------------------------------------------------------------------------
# privilege + helpers
# --------------------------------------------------------------------------
def _priv(
    argv: list[str], *, input_text: str | None = None, timeout: int = 300
) -> subprocess.CompletedProcess[str]:
    """Run a privileged command - directly when root, else via ``sudo -n``."""
    prefix: list[str] = [] if os.geteuid() == 0 else ["sudo", "-n"]
    return subprocess.run(  # noqa: S603
        prefix + argv,
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _warn(message: str) -> None:
    click.secho(f"  WARN: {message}", fg="yellow")


def _ok(message: str) -> None:
    click.echo(f"  {message}")


def _have(tool: str) -> bool:
    return shutil.which(tool) is not None


@dataclass(frozen=True)
class OperatorIdentity:
    """Canonical operator identity from one passwd lookup: name + uid + gid + home.

    Resolved once and threaded through the owner-fragment writer, the
    non-operator reconcile, and the doctor check so an explicit ``--operator``
    override and its uid/home never disagree. Mixing a name from one source
    with a home from another (``operator_ctx.operator_home()`` with no argument)
    is exactly what let a direct dev run write the operator fragments into the
    caller's home and turn its lingering WirePlumber into a competing A2DP owner.
    """

    name: str
    uid: int
    gid: int
    home: Path


def _resolve_operator(operator: str | None = None) -> OperatorIdentity:
    """Resolve the canonical operator identity in a single ``pwd.getpwnam``.

    Defaults to ``operator_ctx.operator_user()`` (env ``MEETING_SCRIBE_OPERATOR``
    or ``delladmin``), NEVER ``getpass.getuser()``: a dev bring-up run directly
    as a login user (e.g. a personal login) must still target the appliance operator.
    Classifying the caller as the operator is what installed the owner-on
    fragments into that login's home and let its WirePlumber win the seatless
    operator's GO3 A2DP race. Raises ``KeyError`` (from ``pwd.getpwnam``) when
    the account does not exist, so best-effort callers can skip on a dev box.
    """
    name = operator or operator_ctx.operator_user()
    entry = pwd.getpwnam(name)
    return OperatorIdentity(name=name, uid=entry.pw_uid, gid=entry.pw_gid, home=Path(entry.pw_dir))


def _detect_country(timezone: str) -> str:
    if timezone.startswith("America/"):
        return "US"
    if timezone.startswith("Europe/"):
        return _TZ_TO_CC.get(timezone, "DE")
    if timezone.startswith("Australia/"):
        return "AU"
    return _TZ_TO_CC.get(timezone, "JP")


def detect_locale() -> tuple[str, str, str]:
    """Auto-detect (country, timezone, lang_pair) with env overrides.

    ``MEETING_SCRIBE_COUNTRY`` / ``_TIMEZONE`` / ``_LANG_PAIR`` win; otherwise
    derive from ``timedatectl`` + ``$LANG`` the way the old shell prompts did,
    defaulting to the lab's JP / Asia/Tokyo / en,ja.
    """
    tz = os.environ.get("MEETING_SCRIBE_TIMEZONE", "")
    if not tz and _have("timedatectl"):
        r = subprocess.run(
            ["timedatectl", "show", "--property=Timezone", "--value"],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
        )
        tz = r.stdout.strip()
    tz = tz or "Asia/Tokyo"

    country = os.environ.get("MEETING_SCRIBE_COUNTRY") or _detect_country(tz)

    lang_pair = os.environ.get("MEETING_SCRIBE_LANG_PAIR", "")
    if not lang_pair:
        lang = os.environ.get("LANG", "")
        lang_pair = _LANG_PREFIX_PAIR.get(lang[:2], "en,ja")
    return country, tz, lang_pair


# --------------------------------------------------------------------------
# individual configuration steps
# --------------------------------------------------------------------------
def _disable_oobe() -> None:
    """Stop/disable/mask the DGX OOBE captive-hotspot units + their NM profiles."""
    for unit in _OOBE_UNITS:
        listed = subprocess.run(  # noqa: S603
            ["systemctl", "list-unit-files", unit, "--no-legend"],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
        )
        if not listed.stdout.strip():
            continue
        _priv(["systemctl", "stop", unit])
        _priv(["systemctl", "disable", unit])
        _priv(["systemctl", "mask", unit])
        _ok(f"disabled+masked {unit} (DGX OOBE superseded by meeting-scribe)")
    snippet = Path("/etc/NetworkManager/dnsmasq-shared.d/dgx-oobe.conf")
    if snippet.exists():
        _priv(["rm", "-f", str(snippet)])
        _ok("removed conflicting dgx-oobe dnsmasq snippet")
    if _have("nmcli"):
        for name in _OOBE_NM_PROFILES:
            shown = subprocess.run(
                ["nmcli", "-t", "-f", "NAME", "connection", "show"],  # noqa: S607
                capture_output=True,
                text=True,
                check=False,
            )
            if name in shown.stdout.split("\n"):
                _priv(["nmcli", "connection", "down", name])
                _priv(["nmcli", "connection", "delete", name])
                _ok(f"deleted NM profile {name!r} (DGX OOBE hotspot)")


def _install_apt_packages() -> None:
    """Install the appliance's apt deps (skips packages already present)."""
    if not _have("dpkg") or not _have("apt-get"):
        _warn("apt-get/dpkg not found - skipping OS package install (non-Debian host?).")
        return
    missing = [
        p
        for p in _APT_PACKAGES
        if subprocess.run(["dpkg", "-s", p], capture_output=True, check=False).returncode != 0  # noqa: S603, S607
    ]
    if not missing:
        _ok("apt packages already present")
        return
    for base in _OPTIONAL_APT_SOURCES:
        src = Path(f"/etc/apt/sources.list.d/{base}.sources")
        if src.exists():
            _priv(["mv", str(src), f"{src}.disabled"])
            _ok(f"disabled optional apt source {src.name} (expired key, not required)")
    upd = _priv(["apt-get", "update", "-qq"], timeout=300)
    if upd.returncode != 0:
        _warn(f"apt-get update reported issues: {upd.stderr.strip()[:160]}")
    _ok(f"installing apt packages: {' '.join(missing)}")
    env_argv = ["env", "DEBIAN_FRONTEND=noninteractive", "apt-get", "install", "-y", *missing]
    r = _priv(env_argv, timeout=900)
    if r.returncode != 0:
        _warn(f"apt-get install failed: {r.stderr.strip()[:200]}")


def _configure_wifi(country: str) -> None:
    """Unblock the radio + set/persist the regulatory domain."""
    if _have("rfkill"):
        _priv(["rfkill", "unblock", "wifi"])
        _ok("rfkill: wifi radio unblocked")
    if _have("nmcli"):
        _priv(["nmcli", "radio", "wifi", "on"])
    if _have("iw"):
        _priv(["iw", "reg", "set", country])
        _ok(f"runtime regdomain set to {country}")
    # Persist for systemd-rfkill at boot.
    _priv(["tee", "/etc/default/crda"], input_text=f"REGDOMAIN={country}\n")


def _apply_sysctl(repo: Path) -> None:
    src = repo / "provisioning" / "sysctl" / "60-meeting-scribe.conf"
    if not src.exists():
        _warn(f"sysctl source missing: {src} - kernel tuning skipped")
        return
    dst = "/etc/sysctl.d/60-meeting-scribe.conf"
    if _priv(["install", "-m", "0644", str(src), dst]).returncode != 0:
        _warn("could not install sysctl drop-in")
        return
    if _priv(["sysctl", "--system"]).returncode == 0:
        _ok(f"installed {dst} (vm.swappiness tuned)")
    else:
        _warn(f"{dst} installed but `sysctl --system` failed")


def _install_speakerphone_udev() -> None:
    """Install the privileged half of the speakerphone integration: the udev rule.

    The rule body is the single source in ``cli.speakerphone._UDEV_RULE_BODY`` -
    it grants the operator group rw on the SP325 event*/hidraw* nodes (buttons +
    LED), grants the parent USB-device ACL the libusb wideband-HID path needs, and
    disables USB autosuspend so the DSP wideband state survives idle. host_setup
    runs privileged at provision (root, or the operator's NOPASSWD sudo), so this
    is the ONLY speakerphone artifact installed here. The operator-side WirePlumber
    pin + listener daemon unit (``systemctl --user`` work) land later in
    ``install-service``, after the user bus is up - never from this pre-bus phase.
    """
    from meeting_scribe.cli.speakerphone import _UDEV_RULE_BODY, _UDEV_RULE_PATH

    dst = str(_UDEV_RULE_PATH)
    if _priv(["tee", dst], input_text=_UDEV_RULE_BODY).returncode != 0:
        _warn("could not install speakerphone udev rule")
        return
    _priv(["chmod", "0644", dst])
    if _have("udevadm"):
        _priv(["udevadm", "control", "--reload"])
        _priv(["udevadm", "trigger"])
    _ok(f"speakerphone udev rule installed at {dst}")


def _install_wireplumber_no_persist(repo: Path, operator: str) -> None:
    """Disable WirePlumber's default-node/route/profile/stream persistence.

    WirePlumber otherwise saves the "default" audio device to the operator's
    ``~/.local/state/wireplumber`` and restores it at every start. A device
    plugged in once and then removed leaves an authoritative default-source
    pointer behind that silently mis-routes meeting capture (the 2026-06-17
    Poly Sync incident). That per-user state is invisible to the repo and
    accretes one entry per device ever attached, so it rides along to
    customer machines. Disabling persistence makes default selection
    priority-based and fresh every boot; meeting-scribe's own routing stays
    authoritative. Best-effort: a missing source must not fail provisioning.
    """
    src = repo / "provisioning" / "wireplumber" / "89-sddc-no-persist.lua"
    if not src.exists():
        _warn(f"wireplumber drop-in source missing: {src} - audio-persistence hardening skipped")
        return
    dst = "/etc/wireplumber/main.lua.d/89-sddc-no-persist.lua"
    if _priv(["install", "-D", "-m", "0644", str(src), dst]).returncode != 0:
        _warn("could not install wireplumber no-persist drop-in")
        return
    _ok(f"installed {dst} (WirePlumber default-device persistence disabled)")

    # One-time self-heal: drop any stale persisted defaults the operator
    # already accumulated. New ones will not be written now that persistence
    # is off; the drop-in takes effect on the next wireplumber start (the
    # user bus is not assumed up in this pre-bus host phase, so we do not
    # restart it here).
    try:
        home = Path(pwd.getpwnam(operator).pw_dir)
    except KeyError:
        return
    state_dir = home / ".local" / "state" / "wireplumber"
    removed = []
    for name in ("default-nodes", "default-routes", "default-profile", "restore-stream"):
        target = state_dir / name
        if target.exists() and _priv(["rm", "-f", str(target)]).returncode == 0:
            removed.append(name)
    if removed:
        _ok(f"cleared stale WirePlumber state: {', '.join(removed)}")


def _install_glasses_bt_ownership(repo: Path, operator: str) -> None:
    """Make the operator the SOLE WirePlumber owner of the glasses' Bluetooth
    audio, system half only (the operator half runs later, see
    :func:`install_glasses_audio_owner_fragments`).

    The earlier theory here (turning off ``with-logind`` alone gates
    registration by the ``bluetooth`` group) was wrong and is why glasses BT
    "broke a few times" even after that fix landed: the BlueZ D-Bus policy on
    this image (``/usr/share/dbus-1/system.d/bluetooth.conf``) ends with an
    allow-all default context, so every user, group membership or not, can
    talk to ``org.bluez``. There is no group-gated path. All three per-user
    WirePlumber 0.4 instances that can exist on this box (the gdm greeter, any
    dev login, the headless operator) kept their bluez monitors enabled and
    raced each other for the GO3 endpoint; the operator's journal showed weeks
    of ``RegisterProfile() failed: NotPermitted`` and "Multiple sound server
    instances ... trying to use Bluetooth audio at the same time", and the
    seatless operator usually lost.

    The actual fix is single ownership at the monitor level, not the D-Bus
    level: disable the bluez AND alsa monitors for every user by system
    default (this function, root, ``/etc``), then re-enable both ONLY for the
    operator via fragments in the operator's own ``~/.config`` (the other
    half, once the user bus exists - the gdm greeter and any dev login never
    get their override, so they stay disabled and cede outright instead of
    losing a race). The alsa monitor gets the identical treatment because the
    USB speakerphone hits the exact same claim race the glasses did.

    Load order is the load-bearing detail. WP 0.4 does NOT defer
    ``bluez_monitor.enable()`` / ``alsa_monitor.enable()`` to after every
    fragment loads: ``90-enable-all.lua`` calls them at fragment position 90.
    So the system default here is numbered 60 (after the stock configs enable
    each monitor, before 90 reads the flag) and the operator's override is 61
    (after 60, still before 90) - see
    ``provisioning/wireplumber/{bluetooth,main}.lua.d/60-*-off.lua`` and
    ``61-*-on.lua`` for the fragments themselves.

    HFP is dropped on the operator's bluez (``bluez5.roles = "[ a2dp_source
    ]"``, set in the operator's ``61-ms-bt-owner-on.lua``) for a second,
    independent reason: the GO3 initiates an HFP negotiation on every
    connect, and WP 0.4's native HFP backend (there is no ofono/modem on this
    box) chokes on the resulting AT command stream (``AT+NREC``,
    ``AT+CCWA``) and wedges the entire WirePlumber process, taking the A2DP
    sink down with it - confirmed live, the wedge appeared immediately after
    those AT lines in the operator's journal. The glasses are output-only by
    product decision anyway (no glasses mic), so a2dp-source-only both avoids
    the wedge and matches what we actually use the device for.

    Idempotent, best-effort: a missing source file must not fail
    provisioning. Like the no-persist step, the user bus is not assumed up in
    this pre-bus host phase, so WirePlumber is not restarted here; these
    drop-ins take effect on the next WirePlumber start for every user (a live
    apply of the operator half separately needs its user manager's
    WirePlumber restarted - see :func:`install_glasses_audio_owner_fragments`).
    """
    for rel_parts, dst in (
        (
            ("bluetooth.lua.d", "60-ms-bt-owner-off.lua"),
            "/etc/wireplumber/bluetooth.lua.d/60-ms-bt-owner-off.lua",
        ),
        (
            ("main.lua.d", "60-ms-alsa-owner-off.lua"),
            "/etc/wireplumber/main.lua.d/60-ms-alsa-owner-off.lua",
        ),
    ):
        src = repo / "provisioning" / "wireplumber" / Path(*rel_parts)
        if not src.exists():
            _warn(f"glasses audio ownership source missing: {src} - ownership hardening skipped")
            continue
        if _priv(["install", "-D", "-m", "0644", str(src), dst]).returncode != 0:
            _warn(f"could not install {dst}")
            continue
        _ok(f"installed {dst} (monitor disabled for every user by default)")

    group_check = subprocess.run(  # noqa: S603
        ["getent", "group", "bluetooth"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    if group_check.returncode != 0:
        _warn("bluetooth group does not exist - skipping bluetooth group grant")
    elif _priv(["usermod", "-aG", "bluetooth", operator]).returncode == 0:
        _ok(f"{operator} added to the bluetooth group (harmless, kept for defense in depth)")
    else:
        _warn(f"could not add {operator} to the bluetooth group")

    _ok(
        "glasses/speakerphone audio ownership: system half installed (operator half at install-service)"
    )

    # Evict any competing owner-on fragment that leaked into a NON-operator home
    # (the personal-login-pollution root cause): remove the strays, restart that user's
    # WirePlumber so the running monitor releases the transport, re-nudge the
    # operator side. Best-effort: a missing operator account (dev box) or any
    # reconcile hiccup warns and continues rather than failing the host config.
    try:
        identity = _resolve_operator(operator)
    except KeyError:
        _warn(
            f"operator {operator!r} not found in passwd; "
            "skipping the non-operator owner-fragment reconcile"
        )
    else:
        from meeting_scribe.cli import glasses_owner

        try:
            glasses_owner.reconcile_non_operator_owner_fragments(identity)
        except Exception as exc:
            _warn(f"non-operator owner-fragment reconcile skipped: {exc}")


def _copy_operator_wp_owner_fragment(*, src: Path, dst: Path, quiet: bool) -> tuple[bool, bool]:
    """Idempotent copy of one owner-on fragment from the repo into the
    operator's own ``~/.config/wireplumber``. Returns ``(ok, changed)``:
    ``ok`` is False only when the source is missing; ``changed`` is True only
    when bytes were actually written, so the caller can decide whether a
    WirePlumber restart is warranted. No ``sudo`` here - unlike the system
    "off" halves in :func:`_install_glasses_bt_ownership`, this writes into
    the CALLER's own home directory, which is the operator's when this runs
    under ``install-service``'s ``@operator_command`` re-exec.
    """
    if not src.exists():
        if not quiet:
            _warn(f"operator owner-on fragment source missing: {src}")
        return False, False
    body = src.read_text(encoding="utf-8")
    dst.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    if dst.exists() and dst.read_text(encoding="utf-8") == body:
        if not quiet:
            _ok(f"{dst} already up-to-date")
        return True, False
    tmp = dst.with_suffix(dst.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(body, encoding="utf-8")
    os.replace(tmp, dst)
    if not quiet:
        _ok(f"wrote {dst}")
    return True, True


def _in_operator_user_bus(identity: OperatorIdentity) -> bool:
    """True when the current process is wired into the operator's user bus.

    The ``@operator_command`` re-exec (``operator_ctx``) runs as the operator
    AND points ``XDG_RUNTIME_DIR`` at ``/run/user/<operator-uid>``. Either
    signal is enough to trust that a write lands in the operator's own session.
    """
    return os.environ.get("XDG_RUNTIME_DIR") == f"/run/user/{identity.uid}"


def install_glasses_audio_owner_fragments(
    operator: str | None = None, repo: Path | None = None, *, quiet: bool = False
) -> bool:
    """Operator half of :func:`_install_glasses_bt_ownership`: re-enable the
    bluez + alsa monitors for the operator alone, in its own ``~/.config``.

    Must run AFTER the user bus is up - unlike the system "off" halves this
    writes user-level WirePlumber config and, when a fragment actually
    changes, restarts the operator's own ``wireplumber`` via ``systemctl
    --user`` so the change takes effect immediately rather than waiting for
    the next login. Called from ``install-service`` (see
    ``cli/install_service.py``), mirroring exactly how
    ``speakerphone.ensure_speakerphone_installed`` installs its own operator-
    side WirePlumber pin at that same point in the flow.

    The destination is the operator's *passwd* home (via
    :func:`_resolve_operator`), never ``Path.home()``/``XDG_CONFIG_HOME``: a
    direct run as a non-operator login must not write these fragments into the
    caller's home, or that user's WirePlumber becomes a competing A2DP owner
    (the "glasses don't appear" root cause). If the caller is not the operator
    and is not re-execed into the operator's user bus, the write is skipped
    with a warning rather than polluting the caller's home.

    Idempotent: a fragment already on disk with identical bytes is left
    alone and does not trigger a restart. Best-effort: a missing provisioning
    source warns and continues rather than aborting the caller's install.
    """
    repo = repo or PROJECT_ROOT
    try:
        identity = _resolve_operator(operator)
    except KeyError:
        if not quiet:
            _warn(
                f"operator {operator or operator_ctx.operator_user()!r} not found in passwd; "
                "owner-on fragments not written"
            )
        return False

    running = getpass.getuser()
    if running != identity.name and not _in_operator_user_bus(identity):
        if not quiet:
            _warn(
                f"running as {running!r}, not the operator {identity.name!r}, and not in its "
                f"user bus; skipping owner-on fragment write to avoid polluting {running!r}'s home"
            )
        return False

    wp_base = identity.home / ".config" / "wireplumber"

    bt_ok, bt_changed = _copy_operator_wp_owner_fragment(
        src=repo / "provisioning" / "wireplumber" / "bluetooth.lua.d" / "61-ms-bt-owner-on.lua",
        dst=wp_base / "bluetooth.lua.d" / "61-ms-bt-owner-on.lua",
        quiet=quiet,
    )
    alsa_ok, alsa_changed = _copy_operator_wp_owner_fragment(
        src=repo / "provisioning" / "wireplumber" / "main.lua.d" / "61-ms-alsa-owner-on.lua",
        dst=wp_base / "main.lua.d" / "61-ms-alsa-owner-on.lua",
        quiet=quiet,
    )

    if bt_changed or alsa_changed:
        rc = subprocess.run(
            ["systemctl", "--user", "restart", "wireplumber"],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
        ).returncode
        if rc != 0 and not quiet:
            _warn(
                "could not restart wireplumber automatically; owner-on fragments "
                "will load on next session start"
            )
        elif not quiet:
            _ok("wireplumber restarted (operator is now the sole bluez + alsa owner)")

    return bt_ok and alsa_ok


def _install_helper_unit(repo: Path, operator: str) -> None:
    """Install the root-owned firewall/nmcli helper unit + console symlinks.

    Renders the @SERVICE_USER@/@SERVICE_GROUP@ template to the operator, symlinks
    the repo into /usr/local/lib and the console into /usr/local/bin (so root and
    every login user resolve the same ``meeting-scribe`` entrypoint), and starts
    the unit. Best-effort.
    """
    unit_src = repo / "provisioning" / "systemd" / "meeting-scribe-helper.service"
    tmpfiles_src = repo / "provisioning" / "tmpfiles" / "meeting-scribe.conf"
    if not unit_src.exists():
        _warn(f"helper unit source missing: {unit_src}")
        return
    installed_lib = "/usr/local/lib/meeting-scribe"
    _priv(["install", "-d", "/usr/local/lib"])
    _priv(["ln", "-sfn", str(repo), installed_lib])
    _priv(
        ["ln", "-sf", f"{installed_lib}/.venv/bin/meeting-scribe", "/usr/local/bin/meeting-scribe"]
    )

    # The sddc CLI must be reachable by ROOT too (the firmware/driver remediation
    # `sddc gb10 firmware apply` runs as root, and the bootstrap only installs a
    # per-operator ~/.local/bin shim). Mirror the meeting-scribe symlink so every
    # login user resolves the same `sddc`. Best-effort: skip if sddc-cli isn't
    # built yet (a meetingscribe-only box).
    from meeting_scribe.paths import repo_root

    sddc_console = repo_root() / "sddc-cli" / ".venv" / "bin" / "sddc"
    if sddc_console.exists():
        _priv(["ln", "-sf", str(sddc_console), "/usr/local/bin/sddc"])
        _ok("sddc console symlinked to /usr/local/bin (root-resolvable)")
    else:
        _warn(f"sddc console not found at {sddc_console}; /usr/local/bin/sddc not created")

    rendered = (
        unit_src.read_text(encoding="utf-8")
        .replace("@SERVICE_USER@", operator)
        .replace("@SERVICE_GROUP@", operator)
    )
    if (
        _priv(
            ["tee", "/etc/systemd/system/meeting-scribe-helper.service"], input_text=rendered
        ).returncode
        != 0
    ):
        _warn("could not write helper unit")
        return
    _priv(["chmod", "0644", "/etc/systemd/system/meeting-scribe-helper.service"])
    if tmpfiles_src.exists():
        tmpfiles = tmpfiles_src.read_text(encoding="utf-8").replace("@SERVICE_GROUP@", operator)
        _priv(["tee", "/etc/tmpfiles.d/meeting-scribe.conf"], input_text=tmpfiles)
        _priv(["systemd-tmpfiles", "--create", "/etc/tmpfiles.d/meeting-scribe.conf"])
    _priv(["systemctl", "daemon-reload"])
    _priv(["systemctl", "enable", "meeting-scribe-helper.service"])
    _priv(["systemctl", "restart", "meeting-scribe-helper.service"])
    _ok(f"meeting-scribe-helper.service installed (svc={operator})")


def _ensure_avahi_for_mdns(repo: Path) -> None:
    """Ensure avahi is present so the server can publish its device-bound
    mDNS names. Best-effort.

    The per-device names (``meeting-scribe-<pin>.local`` and
    ``meeting-<pin>.local``) are published by the running server's lifespan
    task via ``avahi-publish-address`` (see ``runtime/lifespan.py`` and
    ``server_support/mdns.py``), driven off the single identity function
    ``_required_leaf_dns_sans()``. That is the one mDNS owner: a second
    publisher for the same name just collides in avahi, and reimplementing
    the pin math in shell would reintroduce identity drift. So here we only
    make sure avahi-daemon (and avahi-publish) exist and the daemon runs.

    We also deliberately do NOT rename the OS hostname: the names resolve
    regardless of the system hostname, and a rename would break anything
    keyed off it (e.g. a co-located k3s node, whose identity is the
    hostname). The hostname is left as provisioned.
    """
    if not _have("avahi-publish"):
        _priv(
            [
                "env",
                "DEBIAN_FRONTEND=noninteractive",
                "apt-get",
                "install",
                "-y",
                "avahi-daemon",
                "avahi-utils",
            ],
            timeout=300,
        )
    if _priv(["systemctl", "enable", "--now", "avahi-daemon.service"]).returncode == 0:
        _ok("avahi-daemon active (server publishes meeting-scribe-<pin>.local)")


def _grant_net_bind(repo: Path) -> None:
    """setcap cap_net_bind_service on the operator venv python so the portal binds :80."""
    py = repo / ".venv" / "bin" / "python3"
    if not py.exists():
        _warn(f"operator venv python missing: {py} - skipping setcap")
        return
    real = py.resolve()
    if _priv(["setcap", "cap_net_bind_service=+ep", str(real)]).returncode == 0:
        _ok(f"cap_net_bind_service granted to {real}")


def _persist_locale(repo: Path, country: str, timezone: str, lang_pair: str) -> None:
    """Write regdomain/timezone into settings.json + SCRIBE_LANGUAGE_PAIR into .env."""
    py = repo / ".venv" / "bin" / "python"
    script = repo / "scripts" / "persist-locale-settings.py"
    if py.exists() and script.exists():
        r = subprocess.run(  # noqa: S603
            [str(py), str(script), country, timezone], capture_output=True, text=True, check=False
        )
        if r.returncode != 0:
            _warn(f"persist-locale-settings failed: {r.stderr.strip()[:160]}")
    env = repo / ".env"
    existing = env.read_text(encoding="utf-8") if env.exists() else ""
    if "SCRIBE_LANGUAGE_PAIR=" not in existing:
        with env.open("a", encoding="utf-8") as fh:
            fh.write(f"SCRIBE_LANGUAGE_PAIR={lang_pair}\n")
    _ok(f"locale persisted (country={country} tz={timezone} languages={lang_pair})")


def _ensure_hf_cache(operator: str) -> None:
    """Create the HF weight cache dir owned by the operator (pods mount it)."""
    target = paths.hf_cache_dir()
    if target.exists():
        return
    _priv(["install", "-d", "-o", operator, "-g", operator, "-m", "0775", str(target)])
    _ok(f"HF cache dir created at {target} (owner {operator})")


def ensure_data_root(operator: str) -> None:
    """Create the durable DATA root (+ meetings/ + diagnostics/) owned by the
    operator so the *user-level* service can write recordings to it.

    Idempotent. Called from ``configure_host`` (fresh provision) AND from the
    upgrade flow before the durable-root migration needs the tree (WI-3) - ``/data``
    is root-owned, so without this the unprivileged service's ``mkdir`` at
    ``MeetingStorage.startup`` would fail.
    """
    root = paths.DURABLE_DATA_ROOT
    # Only OUR subdirs under /data, never /data itself (the box may host other
    # work). repo_root() (/data/repos) is created here too so the upgrade/reinstall
    # path can re-clone the stack into an operator-owned dir.
    for d in (root, root / "meetings", root / "diagnostics", paths.repo_root()):
        if d.exists():
            continue
        _priv(["install", "-d", "-o", operator, "-g", operator, "-m", "0775", str(d)])
        _ok(f"DATA dir created at {d} (owner {operator})")


# --------------------------------------------------------------------------
# orchestrator + command
# --------------------------------------------------------------------------
def configure_host(operator: str | None = None, repo: Path | None = None) -> None:
    """Run every host-config step for the appliance (idempotent, best-effort)."""
    operator = operator or operator_ctx.operator_user()
    repo = repo or PROJECT_ROOT
    country, timezone, lang_pair = detect_locale()

    click.secho("\n=== meeting-scribe host-setup (privileged host config) ===", bold=True)
    click.echo(f"  operator={operator}  repo={repo}")
    click.echo(f"  country={country}  timezone={timezone}  languages={lang_pair}")

    _disable_oobe()
    _install_apt_packages()
    _configure_wifi(country)
    _apply_sysctl(repo)
    _install_speakerphone_udev()
    _install_wireplumber_no_persist(repo, operator)
    _install_glasses_bt_ownership(repo, operator)
    _install_helper_unit(repo, operator)
    _ensure_avahi_for_mdns(repo)
    _grant_net_bind(repo)
    _persist_locale(repo, country, timezone, lang_pair)
    _ensure_hf_cache(operator)
    ensure_data_root(operator)
    _priv(["loginctl", "enable-linger", operator])

    click.secho("  ✓ host-setup complete.", fg="green")


@cli.command("host-setup")
@click.option(
    "--operator",
    default=None,
    help="Account to configure the host for (default: the appliance operator, delladmin).",
)
def host_setup(operator: str | None) -> None:
    """Apply the privileged host configuration (apt, WiFi, sysctl, units, setcap).

    \b
    Idempotent port of the old bootstrap.sh host-config. Runs the steps directly
    when invoked as root, else via the operator's NOPASSWD sudo. Normally called
    automatically as the first step of ``meeting-scribe provision``; exposed
    standalone for re-running or debugging the host layer in isolation.
    """
    # Resolve the operator's repo when configuring for someone else by name.
    repo = None
    if operator and operator != getpass.getuser():
        try:
            repo = Path(pwd.getpwnam(operator).pw_dir) / "meetingscribe"
        except KeyError as exc:
            raise click.ClickException(f"operator {operator!r} does not exist") from exc
    configure_host(operator, repo)
