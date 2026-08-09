"""``meeting-scribe install-service`` / ``uninstall-service``.

Writes a user-level systemd unit for the scribe server so it starts at
boot. Why user-level instead of system-wide:

* No sudo on every ``start`` / ``stop`` / ``restart``. The customer
  owns their checkout and their venv; matching ownership at the
  service layer means ``systemctl --user`` works without elevation.
* ``loginctl enable-linger <user>`` makes user services start at boot
  before login - which is what a fresh customer GB10 needs after a
  power-cycle.

The unit uses ``Type=notify`` because the FastAPI lifespan calls
``sd_notify(READY=1)`` once all backends are reachable; that's the
right signal for ``RequiredBy`` consumers later (e.g. an external
reverse proxy waiting on the scribe API).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

import click

from meeting_scribe import paths
from meeting_scribe.cli import cli
from meeting_scribe.cli._common import _DEV_SYSTEMD_UNIT, _SYSTEMD_UNIT, PROJECT_ROOT
from meeting_scribe.cli.operator_ctx import operator_command

# The always-on network daemon. Independent of the main service -
# boots in seconds, owns the AP + STA + captive HTTP + admin shell on
# port 8443. See ``meeting_scribe.net_daemon`` for the runtime model.
_NET_SYSTEMD_UNIT = "meeting-scribe-net.service"

# The INMO GO3 lens-display sidecar. Installed DORMANT (no [Install]
# WantedBy=) - meeting_scribe.glasses_display.ensure_glasses_display_registered
# is the sole start/stop control, not this install step. Must match
# glasses_display.GLASSES_UNIT (kept as a local literal, mirroring
# _NET_SYSTEMD_UNIT above, rather than an import, to avoid a module-load-time
# dependency on glasses_display from every CLI invocation).
_GLASSES_SYSTEMD_UNIT = "meeting-scribe-glasses.service"


def _user_unit_dir() -> Path:
    """Resolve ``$XDG_CONFIG_HOME/systemd/user`` (or the ``~/.config`` default)."""
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "systemd" / "user"


def _venv_bin() -> Path:
    """The venv's ``bin/`` directory containing ``meeting-scribe``."""
    return PROJECT_ROOT / ".venv" / "bin"


_OOM_DROP_IN_NAME = "oom-priority.conf"


def _render_oom_drop_in() -> str:
    """Drop-in that ships the OOM-protection settings as part of
    `meeting-scribe install-service`. Lives at
    ``service.d/oom-priority.conf`` so the operator-tunable bits stay
    decoupled from the rendered base unit. Without this drop-in,
    user-mode systemd inherits OOMScoreAdjust=+100 from
    user@<uid>.service and another +100 from app.slice, leaving the
    transcription server as the kernel's preferred OOM victim - the
    2026-04-30 17:35 incident root cause. Paired with the +500 the
    sddc-cli QEMU smoke-test sets on its own subprocess
    (sddc.iso_qemu.run_qemu) so a runaway smoke-test guest is the
    obvious target instead.
    """
    return """[Service]
# Operator intent: protect the live transcription server from being
# the OOM-killer's first choice. The kernel clamps -100 to +100 for
# unprivileged user services (user@<uid>.service has no
# CAP_SYS_RESOURCE, so a child cannot descend below the user
# manager's baseline), but the declaration is honoured the day
# CAP_SYS_RESOURCE is granted. The actual differential protection
# comes from the matching +500 set on the QEMU smoke-test child in
# sddc-cli/src/sddc/iso_qemu.py:run_qemu.
OOMScoreAdjust=-100
# Soft 2 GiB memory reservation for scribe - under host pressure the
# kernel reclaim machinery skips anonymous pages below this floor
# until every other unprotected cgroup has been touched. cgroup
# memory.low works for user services without elevated capabilities,
# unlike OOMScoreAdjust.
MemoryLow=2G
"""


def _dev_environment(home: Path) -> list[tuple[str, str]]:
    """The A3 environment-isolation block for the dev sidecar unit.

    Each var is verified to be read somewhere in the codebase (A3); together
    they keep the dev instance off prod's port/devices and out of prod's
    config / state / data / auth / temp trees, while sharing the k3s GPU
    backends and the HF model cache. ``HOME``/``PATH`` are set separately by
    the renderer.
    """
    cfg = home / ".config-meeting-scribe-dev"
    state_home = home / ".local" / "state-meeting-scribe-dev"
    return [
        # Role + listener.
        ("SCRIBE_INSTANCE", "dev"),
        ("SCRIBE_PORT", "8080"),
        ("SCRIBE_HOST", "0.0.0.0"),  # noqa: S104
        # Posture: never touch prod-owned hardware or shared backend lifecycle.
        ("SCRIBE_DEV_NO_DEVICE_TOUCH", "1"),
        ("SCRIBE_DEV_NO_BACKEND_RECOVERY", "1"),
        ("SCRIBE_DISABLE_CAPTIVE_HTTP", "1"),
        ("SCRIBE_DISABLE_MDNS", "1"),
        ("SCRIBE_DISABLE_KIOSK_LISTENER", "1"),
        ("MEETING_SCRIBE_DISABLE_SPEAKERPHONE_UDS", "1"),
        # Per-profile browser cookies so prod + dev sessions don't clobber.
        ("SCRIBE_COOKIE_SUFFIX", "_dev"),
        # Config / state / data / auth / temp isolation.
        ("XDG_CONFIG_HOME", str(cfg)),
        ("XDG_STATE_HOME", str(state_home)),
        ("XDG_DATA_HOME", str(home / ".local" / "share-meeting-scribe-dev")),
        ("SCRIBE_STATE_DIR", str(state_home / "var-lib")),
        ("SCRIBE_DATA_ROOT", "/data/meeting-scribe-dev"),
        ("SCRIBE_ADMIN_SECRET_FILE", str(cfg / "meeting-scribe" / "admin-secret")),
        (
            "MEETING_SCRIBE_SESSION_SALT_PATH",
            str(cfg / "meeting-scribe" / "session-salt"),
        ),
        ("TMPDIR", str(home / ".cache" / "meeting-scribe-dev" / "tmp")),
        # Shared model cache (read-only contention-free; same owner).
        ("HF_HOME", str(paths.hf_cache_dir())),
    ]


@dataclass(frozen=True)
class UnitProfile:
    """Declarative description of a rendered ``systemctl --user`` unit.

    Used to render the dev sidecar unit (A1). The prod ``main``/``net`` bodies
    stay as literal templates in :func:`_render_unit` (battle-tested); this
    dataclass keeps the dev profile's many ``Environment=`` lines and its
    non-re-execing ExecStart auditable and unit-testable.
    """

    unit_name: str
    description: str
    working_dir: Path
    path_value: str
    home: Path
    exec_start: str
    environment: list[tuple[str, str]] = field(default_factory=list)
    exec_start_pre: str | None = None
    timeout_start_sec: int = 300

    def render(self) -> str:
        env_lines = "\n".join(f"Environment={key}={value}" for key, value in self.environment)
        pre = f"ExecStartPre={self.exec_start_pre}\n" if self.exec_start_pre else ""
        return f"""[Unit]
Description={self.description}
Documentation=https://github.com/sddcinfo/meetingscribe
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=600
StartLimitBurst=3

[Service]
Type=notify
NotifyAccess=main
WorkingDirectory={self.working_dir}
# Ad-hoc operator overrides (settings + experiment knobs like
# SCRIBE_ASR_BUFFER_SECONDS). Backend endpoints default to the chart-pinned
# ClusterIP constants baked into config, so .env is optional and nothing
# writes it automatically. Placed BEFORE the Environment= block so the dev
# listener keys always win. '-' = tolerate a missing file.
EnvironmentFile=-{self.working_dir}/.env
Environment=HOME={self.home}
Environment=PATH={self.path_value}
{env_lines}

{pre}# Non-re-execing entrypoint (A1a). ``-m meeting_scribe.server`` runs
# server.main() in place via the __main__ guard, reading SCRIBE_PORT/host from
# the env block above. It deliberately does NOT use the ``start`` subcommand,
# whose @operator_command wrapper would ``sudo -u`` re-exec into the prod
# operator checkout (~delladmin/<name>) and discard this dev clone's
# WorkingDirectory/.venv/.env/env block.
ExecStart={self.exec_start}

# No ExecStopPost AP teardown: the dev sidecar never owns the AP/captive/mDNS.
KillMode=control-group
KillSignal=SIGTERM
TimeoutStartSec={self.timeout_start_sec}
TimeoutStopSec=30

Restart=on-failure
RestartSec=10
RestartPreventExitStatus=64 65

[Install]
WantedBy=default.target
"""


def _render_dev_unit(project_root: Path | None = None, venv_bin: Path | None = None) -> str:
    """Render the dev sidecar unit body (A1) from a :class:`UnitProfile`."""
    root = project_root or PROJECT_ROOT
    vbin = venv_bin or (root / ".venv" / "bin")
    home = Path.home()
    user_bins = f"{home}/.local/bin:{home}/.local/share/mise/shims"
    profile = UnitProfile(
        unit_name=_DEV_SYSTEMD_UNIT,
        description="Meeting Scribe (dev sidecar) - :8080, shared k3s backends",
        working_dir=root,
        path_value=(
            f"{vbin}:/usr/local/cuda/bin:/usr/local/sbin:/usr/local/bin:"
            f"/usr/sbin:/usr/bin:/sbin:/bin:{user_bins}"
        ),
        home=home,
        exec_start=f"{vbin}/python3 -m meeting_scribe.server",
        environment=_dev_environment(home),
    )
    return profile.render()


def _render_glasses_unit() -> str:
    """Render ``meeting-scribe-glasses.service``: the INMO GO3 lens sidecar.

    Installed DORMANT - no ``[Install] WantedBy=`` - because
    ``glasses_display.ensure_glasses_display_registered`` is the sole
    start/stop control, gated on the operator's display toggle, an active
    recording, and radio ownership. ``BindsTo``/``PartOf`` the main service
    so a scribe restart or stop takes the display down with it.
    """
    from meeting_scribe.glasses_display import _mac_from_configured_sink
    from sovereignsight_hub.config import DEFAULT_VIEW_WS_URL

    venv_bin = _venv_bin()
    py = f"{venv_bin}/python3 -m meeting_scribe"
    mac = _mac_from_configured_sink()
    # Only pin INMO_MAC when a glasses sink is actually configured;
    # otherwise the sidecar's own --mac / $INMO_MAC / driver-default
    # resolution applies at runtime, so an unconfigured box doesn't bake a
    # stale MAC into the unit at install time.
    mac_env_line = f"Environment=INMO_MAC={mac}\n" if mac else ""
    return f"""[Unit]
Description=meeting-scribe INMO GO3 glasses lens display
Documentation=https://github.com/sddcinfo/meetingscribe
After=meeting-scribe.service
BindsTo=meeting-scribe.service
PartOf=meeting-scribe.service

[Service]
Type=simple
{mac_env_line}RuntimeDirectory=meeting-scribe-lens
Environment=SCRIBE_LENS_RUNTIME_ROOT=%t/meeting-scribe-lens
ExecCondition={py} preflight --mode=glasses-precondition
ExecStart={venv_bin}/python3 -m sovereignsight_hub.cli display-sidecar --ws-url {DEFAULT_VIEW_WS_URL} --role phone --capture --keepalive
Restart=on-failure
RestartSec=5
RestartPreventExitStatus=64 65
"""


def _render_unit(kind: str = "main") -> str:
    """Render the systemd unit body for the named service.

    Four kinds:
      - ``"main"`` - the canonical ``meeting-scribe.service`` (this
        signature was the original ``_render_unit()`` body; preserved
        for backwards-compatible behaviour).
      - ``"net"`` - the always-on ``meeting-scribe-net.service``
        network daemon. Fast preflight (no k3s/docker/compose probes),
        no ExecStartPre wait window, no ExecStopPost teardown (the AP
        must survive a daemon restart).
      - ``"dev"`` - the dev sidecar (A1), rendered from a
        :class:`UnitProfile`: non-re-execing ExecStart, the A3 env block,
        no AP teardown.
      - ``"glasses"`` - the INMO GO3 lens-display sidecar, installed
        dormant (see :func:`_render_glasses_unit`).
    """
    if kind == "dev":
        return _render_dev_unit()
    if kind == "glasses":
        return _render_glasses_unit()
    if kind not in ("main", "net"):
        raise ValueError(f"_render_unit: unknown kind {kind!r}")

    venv_bin = _venv_bin()
    # Operator tool dirs appended to PATH so the daemons can resolve the
    # sibling ``sddc`` console script (WARP + PXE-serve admin routes shell
    # out to it). ``sddc`` lives in the mise-managed Python and is on PATH
    # only for interactive shells; without these the net daemon's
    # ``sddc gb10 warp up`` raises FileNotFoundError → 500. Appended last
    # so system tools (nmcli/iw) still resolve from /usr/bin first.
    user_bins = f"{Path.home()}/.local/bin:{Path.home()}/.local/share/mise/shims"
    # Every Exec* line invokes the venv interpreter directly via
    # ``python3 -m meeting_scribe`` instead of the
    # ``.venv/bin/meeting-scribe`` console-script wrapper. The wrapper
    # has been observed to land as a bare ``#!/bin/sh\n`` after
    # ``pip install -e .`` races; when that happens, systemd's
    # ``Type=notify`` start fails with ``Result: protocol`` because the
    # truncated shell script exits 0 without ever sending ``READY=1``.
    # ``-m meeting_scribe`` (resolved by ``__main__.py``) invokes the
    # CLI through Python directly, sidestepping the wrapper entirely.
    # See docs/known-issues/wrapper-truncation.md for the residual-risk
    # tracking.
    py = f"{venv_bin}/python3 -m meeting_scribe"

    if kind == "main":
        return f"""[Unit]
Description=Meeting Scribe - real-time multilingual meeting transcription
Documentation=https://github.com/sddcinfo/meetingscribe
# k3s manages all backend pods (pyannote, tts, vllm-asr).
# meeting-scribe.service connects to them via ClusterIP after k3s enable.
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=600
StartLimitBurst=3

[Service]
Type=notify
NotifyAccess=main
WorkingDirectory={PROJECT_ROOT}
Environment=HOME={Path.home()}
Environment=PATH={venv_bin}:/usr/local/cuda/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:{user_bins}

# Phase 0 - filesystem-only hard gates. Exit 64/65 are reserved
# for non-retriable failures (prevented from triggering Restart=on-failure).
# Exit 2 (EXIT_SKIP) is the radio mutual-exclusivity stand-down: when splatfarm
# owns the shared MT7925 radio, :443 belongs to the splat viewer, so this unit
# condition-skips (shows inactive/condition, NOT failed) by design.
ExecCondition={py} preflight --mode=precondition

# No backend-readiness ExecStartPre wait. The auth + management plane does not
# need the ASR/TTS/translate/diarize models, so the server binds and serves
# /auth + /api/admin/authorize + /api/auth/guest-pin in seconds while the
# backends warm in the BACKGROUND (runtime/lifespan.py _warm_backends). READY=1
# fires once the auth plane is up, not after model warmup, so the management
# plane is reachable at boot instead of ~5 min later.

# ``--foreground`` skips the daemonize fork - systemd needs the
# top-level PID to receive READY=1 over NotifyAccess=main.
ExecStart={py} start --foreground

# Static audit on every stop.
ExecStopPost={py} preflight --mode=shutdown

KillMode=control-group
KillSignal=SIGTERM
# READY fires after the auth plane (seconds) with model warmup backgrounded, so
# a tight start timeout is safe and still catches a genuinely wedged start.
TimeoutStartSec=90
TimeoutStopSec=30

Restart=on-failure
RestartSec=10
RestartPreventExitStatus=64 65

[Install]
WantedBy=default.target
"""

    # the remaining kind is "net"
    py_net = f"{venv_bin}/python3 -m meeting_scribe.net_daemon"
    # :4443 cutover, codified (no operator steps): when the standalone sddc
    # admin console ships on this box (the bootstrap's sddc-cli gate makes
    # that the norm), the console owns :4443 and the net daemon must not
    # bind it - it serves the loopback WAN-ops listener on 127.0.0.1:4480
    # instead, which the console reverse-proxies. Without this env a
    # regenerated unit races the console for :4443 and whichever starts
    # second crash-loops on EADDRINUSE (the 2026-07-02 R2R box failure).
    if shutil.which("sddc"):
        cutover_env = (
            "# Standalone sddc console owns :4443; serve loopback WAN ops for its proxy.\n"
            "Environment=SCRIBE_NET_DISABLE_ADMIN=1\n"
            "Environment=SCRIBE_NET_WAN_OPS=1"
        )
    else:
        cutover_env = "# No sddc console on this box: the net daemon serves :4443 itself."
    return f"""[Unit]
Description=Meeting Scribe - network daemon (AP + STA + captive + admin)
Documentation=https://github.com/sddcinfo/meetingscribe
# Independent of meeting-scribe.service - boots fast (no k3s wait).
# After= NetworkManager so nmcli is available; user-mode ordering is
# established once linger has brought up user@<uid>.service.
After=network-online.target NetworkManager.service
Wants=network-online.target NetworkManager.service
StartLimitIntervalSec=600
StartLimitBurst=3

[Service]
Type=notify
NotifyAccess=main
WorkingDirectory={PROJECT_ROOT}
Environment=HOME={Path.home()}
Environment=PATH={venv_bin}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:{user_bins}
{cutover_env}

# Net-only Phase 0 - FS + WiFi-binary checks. No docker/k3s probes.
# Exit 2 (EXIT_SKIP) = radio mutual-exclusivity stand-down: when splatfarm owns
# the shared radio it holds the AP + captive :80, so this unit condition-skips
# (inactive/condition, NOT failed) by design. The crash-loop that exit code cures
# was the EADDRINUSE on 10.42.0.1:80 when splatfarm-captive already held it.
ExecCondition={py} preflight --mode=net-precondition

# No ExecStartPre - net-precondition is the only gate. The daemon's
# own boot sequence brings the AP up synchronously before binding
# listeners (so :80 + :8443 can't fail with EADDRNOTAVAIL).
ExecStart={py_net} serve

# KillMode=process so SIGTERM hits ONLY the daemon process - the AP
# stays up across daemon restarts (NM persists the connection state).
# No ExecStopPost - preserve every nmcli profile we own.
KillMode=process
KillSignal=SIGTERM
TimeoutStartSec=60
TimeoutStopSec=10

Restart=on-failure
RestartSec=5
RestartPreventExitStatus=64 65

[Install]
WantedBy=default.target
"""


def _systemctl_user(*args: str) -> tuple[int, str, str]:
    proc = subprocess.run(  # noqa: S603
        ["systemctl", "--user", *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def _enable_linger(quiet: bool) -> None:
    """``loginctl enable-linger`` so the user manager runs at boot.

    Without lingering, ``--user`` services only start when the user has
    an active login session. A fresh GB10 with no logged-in console
    session won't autostart anything - exactly the boot scenario this
    command exists to handle. ``loginctl`` requires root to set the
    flag for another user; for the invoking user (which is what we
    want) most distros allow it without sudo via polkit, but we still
    fall back to sudo if the unprivileged path fails.
    """
    user = os.environ.get("USER") or Path.home().name
    proc = subprocess.run(  # noqa: S603
        ["loginctl", "enable-linger", user],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0:
        if not quiet:
            click.secho(f"[OK] linger enabled for user '{user}'", fg="green")
        return
    # Polkit-rejected - escalate. Non-fatal: services still install,
    # they just won't autostart on a cold boot until the user
    # manually enables linger.
    sudo_proc = subprocess.run(  # noqa: S603
        ["sudo", "-n", "loginctl", "enable-linger", user],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    if sudo_proc.returncode == 0:
        if not quiet:
            click.secho(f"[OK] linger enabled (via sudo) for user '{user}'", fg="green")
        return
    click.secho(
        f"[WARN] could not enable linger for '{user}'. The service will install "
        "but won't autostart at boot until you run:",
        fg="yellow",
    )
    click.echo(f"  sudo loginctl enable-linger {user}")


def _write_unit_atomic(unit_path: Path, body: str, quiet: bool) -> None:
    """Atomically write a unit body iff it changed (shared install body)."""
    unit_path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    existing = unit_path.read_text() if unit_path.exists() else None
    if existing != body:
        tmp = unit_path.with_suffix(unit_path.suffix + f".tmp.{os.getpid()}")
        tmp.write_text(body)
        os.replace(tmp, unit_path)
        if not quiet:
            click.secho(f"[OK] wrote {unit_path}", fg="green")
    elif not quiet:
        click.secho(f"[OK] {unit_path} already up-to-date", fg="green")


def ensure_glasses_display_installed(*, quiet: bool) -> int:
    """Write + daemon-reload the glasses-display unit, installed DORMANT.

    Unlike the main/net/speakerphone units, this one is never enabled or
    started here - ``glasses_display.ensure_glasses_display_registered``
    starts/stops it per meeting lifecycle and the operator's display
    toggle. Called from ``install_service()``; best-effort by design of
    that caller (a glasses-unit hiccup must never fail the main install).
    """
    unit_path = _user_unit_dir() / _GLASSES_SYSTEMD_UNIT
    _write_unit_atomic(unit_path, _render_unit(kind="glasses"), quiet)

    rc, _, err = _systemctl_user("daemon-reload")
    if rc != 0 and not quiet:
        click.secho(
            f"[WARN] systemctl --user daemon-reload (glasses unit) failed: {err}", fg="yellow"
        )
    return rc


def _daemon_reload_and_enable(
    unit_name: str, *, no_enable: bool, no_start: bool, quiet: bool
) -> None:
    """Run ``daemon-reload`` + linger + enable/start for ``unit_name``.

    The shared tail of every user-unit install. Exits the process on a
    hard ``systemctl`` failure (matching the prod install behaviour).
    """
    rc, _, err = _systemctl_user("daemon-reload")
    if rc != 0:
        click.secho(f"systemctl --user daemon-reload failed: {err}", fg="red")
        sys.exit(rc or 1)
    if not quiet:
        click.secho("[OK] systemd user manager reloaded", fg="green")

    if no_enable:
        click.secho(
            "Skipping enable/start (--no-enable). To activate later:\n"
            f"  systemctl --user enable --now {unit_name}",
            fg="cyan",
        )
        return

    _enable_linger(quiet)
    enable_args = ["enable"] if no_start else ["enable", "--now"]
    rc, _, err = _systemctl_user(*enable_args, unit_name)
    if rc != 0:
        click.secho(
            f"systemctl --user {' '.join(enable_args)} {unit_name} failed: {err}",
            fg="red",
        )
        sys.exit(rc or 1)
    if no_start:
        click.secho(f"[OK] {unit_name} enabled for boot (not started yet)", fg="green")
    else:
        click.secho(f"[OK] {unit_name} enabled + started", fg="green")


@cli.command("install-service")
@click.option(
    "--no-enable",
    is_flag=True,
    help="Write the unit file but do not enable/start it.",
)
@click.option(
    "--no-start",
    is_flag=True,
    help="Enable for boot but skip starting now.",
)
@click.option("-q", "--quiet", is_flag=True, help="Reduce output to errors only.")
@operator_command
def install_service(no_enable: bool, no_start: bool, quiet: bool) -> None:
    """Install the user systemd unit so meeting-scribe starts on boot.

    Writes ``~/.config/systemd/user/meeting-scribe.service`` (or
    ``$XDG_CONFIG_HOME/systemd/user/...``), runs ``daemon-reload``,
    enables the unit for boot, and optionally starts it now. Also
    runs ``loginctl enable-linger`` so user services run before
    login - required for a customer GB10 that boots without a
    console session.
    """
    if shutil.which("systemctl") is None:
        click.secho("systemctl not found - this OS doesn't use systemd.", fg="red")
        sys.exit(1)

    # Sanity: the venv must actually contain the meeting-scribe entry
    # point, otherwise the ExecStart= line points at nothing and the
    # unit will fail in a confusing way at boot.
    venv_entry = _venv_bin() / "meeting-scribe"
    if not venv_entry.exists():
        click.secho(
            f"meeting-scribe entry point missing: {venv_entry}\n"
            "Run ./bootstrap.sh (or `pip install -e .` inside .venv) first.",
            fg="red",
        )
        sys.exit(1)

    unit_dir = _user_unit_dir()
    unit_path = unit_dir / _SYSTEMD_UNIT
    unit_dir.mkdir(parents=True, exist_ok=True, mode=0o755)

    body = _render_unit()
    existing = unit_path.read_text() if unit_path.exists() else None
    if existing != body:
        # Atomic write so a concurrent ``daemon-reload`` doesn't see
        # half the file.
        tmp = unit_path.with_suffix(unit_path.suffix + f".tmp.{os.getpid()}")
        tmp.write_text(body)
        os.replace(tmp, unit_path)
        if not quiet:
            click.secho(f"[OK] wrote {unit_path}", fg="green")
    elif not quiet:
        click.secho(f"[OK] {unit_path} already up-to-date", fg="green")

    # OOM-priority drop-in. Kept out of the base unit body so an
    # operator can hand-tune MemoryLow/OOMScoreAdjust without churning
    # the rendered unit hash on every install-service run.
    drop_in_dir = unit_dir / f"{_SYSTEMD_UNIT}.d"
    drop_in_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
    drop_in_path = drop_in_dir / _OOM_DROP_IN_NAME
    drop_in_body = _render_oom_drop_in()
    drop_in_existing = drop_in_path.read_text() if drop_in_path.exists() else None
    if drop_in_existing != drop_in_body:
        tmp = drop_in_path.with_suffix(drop_in_path.suffix + f".tmp.{os.getpid()}")
        tmp.write_text(drop_in_body)
        os.replace(tmp, drop_in_path)
        if not quiet:
            click.secho(f"[OK] wrote {drop_in_path}", fg="green")
    elif not quiet:
        click.secho(f"[OK] {drop_in_path} already up-to-date", fg="green")

    rc, _, err = _systemctl_user("daemon-reload")
    if rc != 0:
        click.secho(f"systemctl --user daemon-reload failed: {err}", fg="red")
        sys.exit(rc or 1)
    if not quiet:
        click.secho("[OK] systemd user manager reloaded", fg="green")

    # Operator-side speakerphone artifacts: the WirePlumber SP325 pin + the
    # listener daemon user unit. This is the half of the speakerphone install
    # that must run AFTER the user bus is up, which install-service guarantees
    # (it re-execs as the operator via @operator_command). The privileged udev
    # rule is host-setup's job at provision. Best-effort: a speakerphone hiccup
    # must never fail the main service install. Honours --no-enable / --no-start
    # so it tracks the main unit's activation policy.
    try:
        from meeting_scribe.cli.speakerphone import ensure_speakerphone_installed

        sp_rc = ensure_speakerphone_installed(quiet=quiet, no_enable=no_enable, no_start=no_start)
        if sp_rc != 0:
            click.secho(
                f"[WARN] speakerphone listener install returned {sp_rc} (main service unaffected)",
                fg="yellow",
            )
    except Exception as exc:
        click.secho(f"[WARN] speakerphone listener install skipped: {exc}", fg="yellow")

    # Operator half of the glasses/speakerphone audio-ownership fix: re-enable
    # the bluez + alsa WirePlumber monitors for the operator alone, in its own
    # ~/.config. The system "off" halves (host_setup._install_glasses_bt_ownership)
    # already ran at provision time as root; this is the half that needs the
    # user bus, exactly like the speakerphone artifacts above. Best-effort: a
    # hiccup here must never fail the main service install.
    try:
        from meeting_scribe.cli import operator_ctx
        from meeting_scribe.cli.host_setup import install_glasses_audio_owner_fragments

        if not install_glasses_audio_owner_fragments(operator_ctx.operator_user(), quiet=quiet):
            click.secho(
                "[WARN] glasses/speakerphone audio owner-on fragments incomplete "
                "(main service unaffected)",
                fg="yellow",
            )
    except Exception as exc:
        click.secho(f"[WARN] glasses audio owner-on fragments skipped: {exc}", fg="yellow")

    # Glasses-display unit: written + daemon-reloaded but left DORMANT (no
    # enable/start here, regardless of --no-enable/--no-start) - the meeting
    # lifecycle + admin toggle reconcile (glasses_display.py) own its
    # start/stop entirely. Best-effort: a glasses-unit hiccup must never
    # fail the main service install.
    try:
        gl_rc = ensure_glasses_display_installed(quiet=quiet)
        if gl_rc != 0:
            click.secho(
                f"[WARN] glasses display unit install returned {gl_rc} (main service unaffected)",
                fg="yellow",
            )
    except Exception as exc:
        click.secho(f"[WARN] glasses display unit install skipped: {exc}", fg="yellow")

    if no_enable:
        click.secho(
            "Skipping enable/start (--no-enable). To activate later:\n"
            f"  systemctl --user enable --now {_SYSTEMD_UNIT}",
            fg="cyan",
        )
        return

    _enable_linger(quiet)

    enable_args = ["enable"] if no_start else ["enable", "--now"]
    rc, _, err = _systemctl_user(*enable_args, _SYSTEMD_UNIT)
    if rc != 0:
        click.secho(
            f"systemctl --user {' '.join(enable_args)} {_SYSTEMD_UNIT} failed: {err}",
            fg="red",
        )
        sys.exit(rc or 1)

    if no_start:
        click.secho(
            f"[OK] {_SYSTEMD_UNIT} enabled for boot (not started yet - run "
            f"`systemctl --user start {_SYSTEMD_UNIT}` when ready)",
            fg="green",
        )
    else:
        click.secho(
            f"[OK] {_SYSTEMD_UNIT} enabled + started - will auto-start on boot",
            fg="green",
        )
        click.echo(
            "  Verify:  systemctl --user status meeting-scribe.service\n"
            "  Logs:    journalctl --user -u meeting-scribe.service -f"
        )


@cli.command("install-service-net")
@click.option(
    "--no-enable",
    is_flag=True,
    help="Write the unit file but do not enable/start it.",
)
@click.option(
    "--no-start",
    is_flag=True,
    help="Enable for boot but skip starting now.",
)
@click.option("-q", "--quiet", is_flag=True, help="Reduce output to errors only.")
@operator_command
def install_service_net(no_enable: bool, no_start: bool, quiet: bool) -> None:
    """Install the network-daemon user systemd unit.

    Writes ``~/.config/systemd/user/meeting-scribe-net.service``,
    runs ``daemon-reload``, enables the unit for boot, and optionally
    starts it now. The daemon owns AP/STA lifecycle + captive HTTP
    (:80) + admin shell (:8443) - independent of the main service's
    k3s readiness gate.

    Safe to run alongside ``install-service``: the two services share
    the same WiFi modules (idempotent fast-paths handle the double-
    call case) and the same admin cookie realm (single sign-on).
    """
    if shutil.which("systemctl") is None:
        click.secho("systemctl not found - this OS doesn't use systemd.", fg="red")
        sys.exit(1)

    venv_entry = _venv_bin() / "meeting-scribe"
    if not venv_entry.exists():
        click.secho(
            f"meeting-scribe entry point missing: {venv_entry}\n"
            "Run ./bootstrap.sh (or `pip install -e .` inside .venv) first.",
            fg="red",
        )
        sys.exit(1)

    unit_dir = _user_unit_dir()
    unit_path = unit_dir / _NET_SYSTEMD_UNIT
    unit_dir.mkdir(parents=True, exist_ok=True, mode=0o755)

    body = _render_unit(kind="net")
    existing = unit_path.read_text() if unit_path.exists() else None
    if existing != body:
        tmp = unit_path.with_suffix(unit_path.suffix + f".tmp.{os.getpid()}")
        tmp.write_text(body)
        os.replace(tmp, unit_path)
        if not quiet:
            click.secho(f"[OK] wrote {unit_path}", fg="green")
    elif not quiet:
        click.secho(f"[OK] {unit_path} already up-to-date", fg="green")

    rc, _, err = _systemctl_user("daemon-reload")
    if rc != 0:
        click.secho(f"systemctl --user daemon-reload failed: {err}", fg="red")
        sys.exit(rc or 1)
    if not quiet:
        click.secho("[OK] systemd user manager reloaded", fg="green")

    if no_enable:
        click.secho(
            "Skipping enable/start (--no-enable). To activate later:\n"
            f"  systemctl --user enable --now {_NET_SYSTEMD_UNIT}",
            fg="cyan",
        )
        return

    _enable_linger(quiet)

    enable_args = ["enable"] if no_start else ["enable", "--now"]
    rc, _, err = _systemctl_user(*enable_args, _NET_SYSTEMD_UNIT)
    if rc != 0:
        click.secho(
            f"systemctl --user {' '.join(enable_args)} {_NET_SYSTEMD_UNIT} failed: {err}",
            fg="red",
        )
        sys.exit(rc or 1)

    if no_start:
        click.secho(
            f"[OK] {_NET_SYSTEMD_UNIT} enabled for boot (not started yet - run "
            f"`systemctl --user start {_NET_SYSTEMD_UNIT}` when ready)",
            fg="green",
        )
    else:
        click.secho(
            f"[OK] {_NET_SYSTEMD_UNIT} enabled + started - will auto-start on boot",
            fg="green",
        )
        click.echo(
            f"  Verify:  systemctl --user status {_NET_SYSTEMD_UNIT}\n"
            f"  Logs:    journalctl --user -u {_NET_SYSTEMD_UNIT} -f\n"
            f"  Admin:   https://10.42.0.1:4443/"
        )


@cli.command("uninstall-service-net")
@click.option("-q", "--quiet", is_flag=True, help="Reduce output to errors only.")
def uninstall_service_net(quiet: bool) -> None:
    """Stop, disable, and remove the network-daemon user systemd unit."""
    if shutil.which("systemctl") is None:
        click.secho("systemctl not found - nothing to uninstall.", fg="yellow")
        return

    for action in ("stop", "disable"):
        rc, _, err = _systemctl_user(action, _NET_SYSTEMD_UNIT)
        if rc != 0 and "not loaded" not in err.lower() and "no such file" not in err.lower():
            click.secho(
                f"[WARN] systemctl --user {action} {_NET_SYSTEMD_UNIT}: {err}",
                fg="yellow",
            )

    unit_path = _user_unit_dir() / _NET_SYSTEMD_UNIT
    if unit_path.exists():
        unit_path.unlink()
        if not quiet:
            click.secho(f"[OK] removed {unit_path}", fg="green")

    rc, _, err = _systemctl_user("daemon-reload")
    if rc != 0 and not quiet:
        click.secho(f"daemon-reload after removal: {err}", fg="yellow")

    if not quiet:
        click.secho(f"[OK] {_NET_SYSTEMD_UNIT} uninstalled", fg="green")


@cli.command("uninstall-service")
@click.option("-q", "--quiet", is_flag=True, help="Reduce output to errors only.")
def uninstall_service(quiet: bool) -> None:
    """Stop, disable, and remove the user systemd unit.

    Does not undo ``loginctl enable-linger`` - that flag is generic
    and may be wanted by other user services.
    """
    if shutil.which("systemctl") is None:
        click.secho("systemctl not found - nothing to uninstall.", fg="yellow")
        return

    # Stop + disable, but tolerate "unit not loaded" since the user
    # may be running this on a system where install never happened.
    for action in ("stop", "disable"):
        rc, _, err = _systemctl_user(action, _SYSTEMD_UNIT)
        if rc != 0 and "not loaded" not in err.lower() and "no such file" not in err.lower():
            click.secho(
                f"[WARN] systemctl --user {action} {_SYSTEMD_UNIT}: {err}",
                fg="yellow",
            )

    unit_path = _user_unit_dir() / _SYSTEMD_UNIT
    if unit_path.exists():
        unit_path.unlink()
        if not quiet:
            click.secho(f"[OK] removed {unit_path}", fg="green")

    rc, _, err = _systemctl_user("daemon-reload")
    if rc != 0 and not quiet:
        click.secho(f"daemon-reload after removal: {err}", fg="yellow")

    if not quiet:
        click.secho(f"[OK] {_SYSTEMD_UNIT} uninstalled", fg="green")
