"""``meeting-scribe doctor`` - operator diagnostics.

Currently houses ``watch-pressure``: a foreground tail of
``/proc/pressure/memory`` for ad-hoc inspection during a known-heavy
workload. The same sampling runs as a background task inside the
server lifespan (see ``runtime.health_monitors.mem_pressure_monitor``);
this CLI exists so an operator can watch the host without bringing
the whole stack up.

Added 2026-05-01 alongside the other guardrails for the 2026-04-30 OOM.
"""

from __future__ import annotations

import logging
import sys
import time
from pathlib import Path

import click

from meeting_scribe.cli import cli
from meeting_scribe.runtime.health_monitors import (
    PRESSURE_PATH,
    read_pressure_snapshot,
)

logger = logging.getLogger(__name__)

# The two system "off" halves (host_setup._install_glasses_bt_ownership) and
# the operator "on" halves (host_setup.install_glasses_audio_owner_fragments)
# of the glasses/speakerphone audio single-ownership fix. Read-only file
# paths, mirrored here rather than imported, so this check has zero risk of
# accidentally triggering the privileged install path.
_SYSTEM_BT_OFF_FRAGMENT = Path("/etc/wireplumber/bluetooth.lua.d/60-ms-bt-owner-off.lua")
_SYSTEM_ALSA_OFF_FRAGMENT = Path("/etc/wireplumber/main.lua.d/60-ms-alsa-owner-off.lua")
_OPERATOR_BT_ON_FRAGMENT_NAME = ("bluetooth.lua.d", "61-ms-bt-owner-on.lua")
_OPERATOR_ALSA_ON_FRAGMENT_NAME = ("main.lua.d", "61-ms-alsa-owner-on.lua")


def _operator_wp_config_dir() -> Path | None:
    """The operator's ``~/.config/wireplumber`` resolved from its passwd home,
    NOT ``Path.home()``/``XDG_CONFIG_HOME``.

    ``doctor`` run as a non-operator login (e.g. a personal login on a dev box) must
    still inspect the operator's fragments, so the home comes from the same
    canonical resolver the writer uses. Returns None when the operator account
    does not exist (itself a FAIL: no operator, no owner).
    """
    from meeting_scribe.cli import operator_ctx
    from meeting_scribe.cli.host_setup import _resolve_operator

    try:
        return _resolve_operator(operator_ctx.operator_user()).home / ".config" / "wireplumber"
    except KeyError:
        return None


def _operator_bt_on_fragment_path() -> Path | None:
    base = _operator_wp_config_dir()
    return base / Path(*_OPERATOR_BT_ON_FRAGMENT_NAME) if base else None


def _operator_alsa_on_fragment_path() -> Path | None:
    base = _operator_wp_config_dir()
    return base / Path(*_OPERATOR_ALSA_ON_FRAGMENT_NAME) if base else None


def _enumerate_active_strays() -> tuple[list[Path], list[Path]]:
    """(bt_strays, alsa_strays): existing, non-``*.disabled*`` owner-on
    fragments in every NON-operator home. Read-only, best-effort: returns
    ``([], [])`` when the operator is absent or enumeration fails."""
    from meeting_scribe.cli import operator_ctx
    from meeting_scribe.cli.glasses_owner import enumerate_non_operator_owner_strays
    from meeting_scribe.cli.host_setup import _resolve_operator

    try:
        identity = _resolve_operator(operator_ctx.operator_user())
        return enumerate_non_operator_owner_strays(identity)
    except KeyError:
        return [], []
    except Exception:
        logger.exception("glasses-audio: non-operator stray enumeration failed (best-effort)")
        return [], []


def _live_non_operator_owners(mac: str) -> list[str]:
    """Names of NON-operator users whose live WirePlumber currently owns a GO3
    bluez node (the actual competing-owner fault, independent of file state).

    Probes each non-operator user's PipeWire via ``pw-dump`` on that user's own
    bus (the same MAC-scoped primitive the runtime reconcile uses), so a match
    means that user really published the GO3 device. Read-only, best-effort:
    any probe error is treated as 'not an owner'.
    """
    from meeting_scribe.bt import _pw_dump_to_pactl_cards
    from meeting_scribe.cli import operator_ctx
    from meeting_scribe.cli.glasses_owner import _iter_non_operator_owner_users, _run_as_user
    from meeting_scribe.cli.host_setup import _resolve_operator

    try:
        identity = _resolve_operator(operator_ctx.operator_user())
        users = _iter_non_operator_owner_users(identity)
    except KeyError:
        return []
    except Exception:
        logger.exception("glasses-audio: live-owner user enumeration failed (best-effort)")
        return []

    import json

    owners: list[str] = []
    for name, uid, _gid, _home in users:
        try:
            r = _run_as_user(name, uid, ["pw-dump"], timeout=6)
            if r.returncode != 0 or not r.stdout.strip():
                continue
            if json.loads(_pw_dump_to_pactl_cards(r.stdout, mac=mac)):
                owners.append(name)
        except Exception:
            logger.exception("glasses-audio: live-owner probe failed for %s (best-effort)", name)
    return owners


def _read_fragment(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def evaluate_glasses_audio_ownership(
    *,
    system_bt_off_body: str | None,
    system_alsa_off_body: str | None,
    operator_bt_on_body: str | None,
    operator_alsa_on_body: str | None,
    connected: bool,
    sink_present: bool,
    active_bt_strays: list[Path] | None = None,
    active_alsa_strays: list[Path] | None = None,
    live_non_operator_owners: list[str] | None = None,
) -> tuple[str, list[str]]:
    """Pure PASS/WARN/FAIL verdict for the glasses BT-audio ownership
    mechanism (no I/O - the caller reads the fragments, enumerates strays, and
    probes BlueZ / per-user PipeWire).

    FAIL when: any half of the single-owner mechanism is missing; the operator
    bluez fragment does not restrict bluez to a2dp_source-only (the HFP-wedge
    risk would be back); the operator ALSA on-fragment is missing (the SP325
    owner symmetry); a NON-operator home carries an active owner-on fragment
    (``active_bt_strays`` / ``active_alsa_strays`` - a competing owner in
    config); or a non-operator user's live WirePlumber currently owns the GO3
    bluez node (``live_non_operator_owners`` - the fault itself, independent of
    file state). Inert ``*.disabled*`` backups are excluded by the caller and
    never FAIL. WARN: the mechanism is intact but the glasses are connected
    with no live A2DP sink node right now - the runtime self-heal
    (``audio.glasses_audio_reconcile.ensure_glasses_audio_sink``) should clear
    this on its next tick; this check never triggers it itself. PASS: otherwise.
    """
    lines: list[str] = []
    fail = False
    active_bt_strays = active_bt_strays or []
    active_alsa_strays = active_alsa_strays or []
    live_non_operator_owners = live_non_operator_owners or []

    if system_bt_off_body is None or "bluez_monitor.enabled = false" not in system_bt_off_body:
        lines.append(f"FAIL: {_SYSTEM_BT_OFF_FRAGMENT} missing or not disabling the bluez monitor")
        fail = True
    else:
        lines.append("PASS: system default disables the bluez monitor for every user")

    if system_alsa_off_body is None or "alsa_monitor.enabled = false" not in system_alsa_off_body:
        lines.append(f"FAIL: {_SYSTEM_ALSA_OFF_FRAGMENT} missing or not disabling the alsa monitor")
        fail = True
    else:
        lines.append("PASS: system default disables the alsa monitor for every user")

    if operator_bt_on_body is None or "bluez_monitor.enabled = true" not in operator_bt_on_body:
        lines.append(
            "FAIL: operator bluez owner-on fragment missing or not re-enabling the monitor"
        )
        fail = True
    elif '["bluez5.roles"] = "[ a2dp_source ]"' not in operator_bt_on_body:
        lines.append(
            "FAIL: operator bluez fragment does not drop HFP roles (AT-command wedge risk)"
        )
        fail = True
    else:
        lines.append(
            "PASS: operator is the sole bluez owner, restricted to a2dp_source (HFP dropped)"
        )

    if operator_alsa_on_body is None or "alsa_monitor.enabled = true" not in operator_alsa_on_body:
        lines.append(
            "FAIL: operator alsa owner-on fragment missing or not re-enabling the alsa monitor"
        )
        fail = True
    else:
        lines.append("PASS: operator re-enables the alsa monitor for itself (SP325 owner)")

    for stray in active_bt_strays:
        lines.append(
            "FAIL: non-operator owner-on fragment re-enables the bluez monitor "
            f"(competing A2DP owner): {stray}"
        )
        fail = True
    for stray in active_alsa_strays:
        lines.append(
            "FAIL: non-operator owner-on fragment re-enables the alsa monitor "
            f"(competing owner): {stray}"
        )
        fail = True
    for owner in live_non_operator_owners:
        lines.append(
            f"FAIL: non-operator user {owner!r} currently owns the GO3 bluez node "
            "(live competing owner); re-run provision / host-setup to evict"
        )
        fail = True

    if connected:
        if sink_present:
            lines.append("PASS: glasses connected with a live A2DP sink node")
        else:
            lines.append("WARN: glasses connected but no A2DP sink node yet")
    else:
        lines.append(
            "INFO: glasses disconnected (BlueZ cannot tell powered-off from "
            "out-of-range without discovery; sink check skipped)"
        )

    if fail:
        return "FAIL", lines
    if connected and not sink_present:
        return "WARN", lines
    return "PASS", lines


def format_connector_status(status: dict | None) -> str:
    """One-line human summary of the always-on A2DP connector's last status
    record (``glasses_display.read_glasses_audio_status``).

    Reports the last action, connected/sink state, any error class, and the next
    retry. Never asserts a power state: the record only reflects what BlueZ +
    PipeWire observed, and BlueZ cannot distinguish powered-off from
    out-of-range.
    """
    if not status:
        return "INFO: A2DP connector: no status recorded yet (loop not run since boot)"
    now = time.time()
    parts = [f"last action={status.get('action', '?')}"]
    parts.append("connected" if status.get("connected") else "disconnected")
    parts.append("sink-present" if status.get("sink_present") else "no-sink")
    err = status.get("error_class")
    if err:
        parts.append(f"error={err}")
    last = status.get("last_attempt_ts")
    if isinstance(last, (int, float)):
        parts.append(f"{max(0, int(now - last))}s ago")
    nxt = status.get("next_retry_ts")
    if isinstance(nxt, (int, float)):
        parts.append(f"next retry in {max(0, int(nxt - now))}s")
    return "INFO: A2DP connector: " + ", ".join(parts)


def _format_device_battery(label: str, entry: dict) -> str:
    if not entry["available"]:
        return f"{label} unavailable"
    pct = entry["pct"]
    if pct is None:
        return f"{label} unavailable"
    if entry["stale"]:
        age = int(entry["age_s"]) if entry["age_s"] is not None else 0
        return f"{label} {pct}% (last seen {age}s ago)"
    return f"{label} {pct}%"


def format_battery_status(status: dict | None) -> str:
    """One-line human summary of the sidecar-published glasses + ring battery
    telemetry (``sovereignsight_hub.battery_status.read_status``).

    Purely informational: never affects the PASS/WARN/FAIL verdict above, since
    a missing reading only means the sidecar has not drained a battery frame
    yet (e.g. no meeting has run since boot), not a fault in the audio path
    this command actually checks.
    """
    from sovereignsight_hub import battery_status

    status = status or {}
    glasses = battery_status.describe_device(status.get("glasses"))
    ring = battery_status.describe_device(status.get("ring"))
    return "INFO: battery: " + ", ".join(
        (_format_device_battery("glasses", glasses), _format_device_battery("ring", ring))
    )


@cli.group()
def doctor() -> None:
    """Diagnostic helpers (memory pressure, host health, glasses audio)."""


@doctor.command("watch-pressure")
@click.option("--interval", default=2.0, show_default=True, help="Seconds between samples.")
@click.option("--once", is_flag=True, help="Print one sample and exit. Useful for `watch -n 1`.")
def watch_pressure(interval: float, once: bool) -> None:
    """Tail /proc/pressure/memory with severity classification.

    PSI ``some`` is the early-warning channel (at least one task
    waiting on memory); ``full`` is the alarm channel (every runnable
    task stalled - kernel is one bad allocation away from OOM-killing
    something). Severity buckets here match the logged thresholds in
    ``mem_pressure_monitor`` so the human-readable view and the
    machine-watchable log agree.
    """
    if not PRESSURE_PATH.exists():
        raise click.ClickException(
            f"{PRESSURE_PATH} not available - kernel built without "
            "PSI support, or running in a container without it exposed."
        )

    def _line(snap) -> str:
        sev = snap.severity()
        color = {"ok": "green", "warn": "yellow", "crit": "red"}[sev]
        text = (
            f"[{time.strftime('%H:%M:%S')}] {sev.upper():4s}  "
            f"some avg10={snap.some_avg10:5.1f}% avg60={snap.some_avg60:5.1f}% "
            f"avg300={snap.some_avg300:5.1f}%  |  "
            f"full avg10={snap.full_avg10:5.1f}% avg60={snap.full_avg60:5.1f}%"
        )
        return click.style(text, fg=color)

    if once:
        snap = read_pressure_snapshot()
        if snap is None:
            raise click.ClickException("could not parse /proc/pressure/memory")
        click.echo(_line(snap))
        return

    click.echo(
        "Watching /proc/pressure/memory - Ctrl-C to stop. "
        "WARN ≥ some.avg10=10%; CRIT ≥ some.avg10=25% or full.avg10=5%."
    )
    try:
        while True:
            snap = read_pressure_snapshot()
            if snap is not None:
                click.echo(_line(snap))
            time.sleep(interval)
    except KeyboardInterrupt:
        pass


@doctor.command("glasses-audio")
def glasses_audio_cmd() -> None:
    """PASS/WARN/FAIL: operator's sole ownership of the glasses BT audio path.

    Read-only. Checks the WirePlumber owner-off (system, ``/etc``) and
    owner-on (operator, ``~/.config``) fragments that make the operator the
    sole bluez monitor owner with HFP dropped (see
    ``host_setup._install_glasses_bt_ownership`` and
    ``host_setup.install_glasses_audio_owner_fragments``), and - only when the
    glasses are currently BT-connected - whether PipeWire actually exposes
    their A2DP sink node. Never reconnects or restarts anything itself; that
    remediation lives in ``audio.glasses_audio_reconcile``, run automatically
    by the in-meeting glasses watchdog.

    Exit codes: 0 PASS, 2 WARN, 3 FAIL.
    """
    import asyncio

    from meeting_scribe.audio.glasses_audio_reconcile import _probe_glasses_audio
    from meeting_scribe.glasses_display import _resolve_glasses_mac, read_glasses_audio_status
    from sovereignsight_hub import battery_status

    system_bt_off = _read_fragment(_SYSTEM_BT_OFF_FRAGMENT)
    system_alsa_off = _read_fragment(_SYSTEM_ALSA_OFF_FRAGMENT)
    bt_on_path = _operator_bt_on_fragment_path()
    alsa_on_path = _operator_alsa_on_fragment_path()
    operator_bt_on = _read_fragment(bt_on_path) if bt_on_path else None
    operator_alsa_on = _read_fragment(alsa_on_path) if alsa_on_path else None
    active_bt_strays, active_alsa_strays = _enumerate_active_strays()

    mac = _resolve_glasses_mac()
    connected = sink_present = False
    live_owners: list[str] = []
    if mac:
        connected, sink_present, _sink_node = asyncio.run(_probe_glasses_audio(mac))
        live_owners = _live_non_operator_owners(mac)

    verdict, lines = evaluate_glasses_audio_ownership(
        system_bt_off_body=system_bt_off,
        system_alsa_off_body=system_alsa_off,
        operator_bt_on_body=operator_bt_on,
        operator_alsa_on_body=operator_alsa_on,
        connected=connected,
        sink_present=sink_present,
        active_bt_strays=active_bt_strays,
        active_alsa_strays=active_alsa_strays,
        live_non_operator_owners=live_owners,
    )
    color = {"PASS": "green", "WARN": "yellow", "FAIL": "red"}[verdict]
    click.secho(f"glasses-audio: {verdict}", fg=color, bold=True)
    for line in lines:
        click.echo(f"  {line}")
    click.echo(f"  {format_connector_status(read_glasses_audio_status())}")
    click.echo(f"  {format_battery_status(battery_status.read_status())}")
    sys.exit({"PASS": 0, "WARN": 2, "FAIL": 3}[verdict])
