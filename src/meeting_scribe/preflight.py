"""Boot-time and shutdown-time preflight checks for meeting-scribe.

This module exposes a three-phase check runner that proves the system
can run cleanly *before* we try to start (or reboot into) it.

The checks are split by blast radius and retry semantics:

* **Phase 0 - hard gates** (filesystem-only, cheap, non-retriable).
  Things that can't be fixed by waiting: the unit file is broken,
  required CLI binaries (k3s, ip, curl, systemctl) are missing, the HF
  model cache has a dangling symlink. If any of these fail, the next
  boot would fail for the same reason no matter how many times systemd
  restarted us, so we exit with a reserved non-retriable code.

* **Phase 1 - config readiness** (filesystem-only, retriable). Empty
  today: backend endpoints are chart-pinned ClusterIP constants
  (``cluster_ips.py``) that cannot be unconfigured. The phase slot stays
  for future filesystem-level config gates. The appliance is k3s-only;
  there is no Docker daemon or docker-compose step.

* **Phase 2 - live readiness** (I/O, concurrent, retriable). All four
  backend health endpoints polled concurrently against a single shared
  wall-clock deadline so a 420s budget is a total budget, not per-check.

The runner is invoked from three entry points:

* ``meeting-scribe preflight --precondition`` → Phase 0 only.
  Used by systemd ``ExecCondition``. Exit 64 → non-retriable fail,
  65 → ``BOOT_BLOCKED`` present. Both go into
  ``RestartPreventExitStatus`` so we don't thrash.
* ``meeting-scribe preflight --boot --wait N`` → Phase 1 + Phase 2.
  Used by systemd ``ExecStartPre``. Exit 1 → soft retriable failure.
* ``meeting-scribe preflight --manual`` → all three phases, prints a
  human-readable report. Operator health check; also the documented
  recovery path (clears ``BOOT_BLOCKED`` on all-green).
* ``meeting-scribe preflight --shutdown`` → static-only subset, called
  from ``ExecStopPost`` for an audit trail during real shutdowns.

See ``docs/preflight.md`` (WIP) for the full design; the short version:
Phase 0 proves the binaries + filesystem are sane, Phase 1 is the (empty)
config-readiness slot, and Phase 2 proves the pinned backend endpoints
answer ``/health``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from meeting_scribe.host_profile import GB10, LINUX_SERVER, MACOS, Cap, get_host_profile
from meeting_scribe.preflight_data_root import _check_data_root_durable, _check_lens_ocr_langs

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Reserved exit codes
# ---------------------------------------------------------------------------

EXIT_OK = 0
EXIT_SOFT_FAIL = 1  # Phase 1/2 retriable failure (e.g. Docker late).
EXIT_SKIP = 2  # ExecCondition: condition NOT met (clean skip, not a failure).
# Used when splatfarm owns the shared MT7925 radio: meeting-scribe stands down by
# design (splatfarm owns the AP + captive :80, and the splat viewer owns :443), so
# the unit must show condition-skipped rather than crash-loop to 'failed' fighting
# for the ports. systemd treats any non-zero ExecCondition in 1..254 as condition-
# not-met: the unit is not started and is NOT logged as failed.
EXIT_HARD_FAIL = 64  # Phase 0 failure other than blocker marker.
EXIT_BLOCKED = 65  # BOOT_BLOCKED file present. Non-retriable.

# ---------------------------------------------------------------------------
# State locations
# ---------------------------------------------------------------------------


def _state_dir() -> Path:
    """Return the persistent preflight state directory.

    Honours ``$XDG_STATE_HOME``; defaults to ``~/.local/state/meeting-scribe``.
    Created lazily on first write.
    """
    xdg = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(xdg) if xdg else Path.home() / ".local" / "state"
    return base / "meeting-scribe"


def boot_blocked_path() -> Path:
    return _state_dir() / "BOOT_BLOCKED"


def last_good_boot_path() -> Path:
    return _state_dir() / "last-good-boot.json"


def preflight_audit_path() -> Path:
    return _state_dir() / "preflight-shutdown.json"


# ---------------------------------------------------------------------------
# Check dataclasses
# ---------------------------------------------------------------------------


@dataclass
class CheckResult:
    name: str
    passed: bool
    detail: str
    phase: int
    duration_ms: int
    warn_only: bool = False
    # Phase-6 demo gate - true when the check requires real hardware
    # (SP325 USB speakerphone, the GB10's wifi radio, the configured
    # mic actively capturing). ``--skip-hardware`` short-circuits these
    # to passed=True with a "skipped" detail so the same gate can run
    # in CI without a connected device.
    hardware_required: bool = False


@dataclass
class CheckContext:
    """Shared state passed to every check during a single preflight run."""

    repo_root: Path
    env_file: Path
    deadline: float  # monotonic time at which the whole run must finish

    def remaining(self) -> float:
        return max(0.0, self.deadline - time.monotonic())


# ---------------------------------------------------------------------------
# Phase 0 - hard gates (filesystem-only, cheap, non-retriable)
# ---------------------------------------------------------------------------


def _check_no_boot_blocker(ctx: CheckContext) -> CheckResult:
    t0 = time.monotonic()
    path = boot_blocked_path()
    if path.exists():
        reasons = path.read_text(errors="replace").strip()
        return CheckResult(
            name="no_boot_blocker",
            passed=False,
            detail=f"{path} exists: {reasons or '(no reason recorded)'}",
            phase=0,
            duration_ms=int((time.monotonic() - t0) * 1000),
        )
    return CheckResult(
        name="no_boot_blocker",
        passed=True,
        detail="no blocker marker",
        phase=0,
        duration_ms=int((time.monotonic() - t0) * 1000),
    )


def _endpoints_from_config() -> dict[str, str]:
    """Backend health-check URLs, resolved exactly as the running app does.

    Endpoints default to the chart-pinned ClusterIP constants
    (:mod:`meeting_scribe.cluster_ips`) and honor explicit env/.env manual
    overrides, so preflight probes exactly what the app dials. Diarization is
    included only when enabled (authoritative runtime-config knob, config
    fallback). Returns backend name -> full /health URL.
    """
    from meeting_scribe import endpoints as _endpoints

    urls: dict[str, str] = {
        "asr": _endpoints.resolve_asr_url(),
        "tts": _endpoints.resolve_tts_url(),
        "translation": _endpoints.resolve_translate_url(),
    }
    diarize_url = _endpoints.resolve_diarize_url()
    if diarize_url:
        urls["diarization"] = diarize_url
    return {name: url.rstrip("/") + "/health" for name, url in urls.items() if url}


def _binaries_result(name: str, required: tuple[str, ...], t0: float) -> CheckResult:
    """Shared PATH-presence check body for the required-binary gates."""
    missing = [b for b in required if shutil.which(b) is None]
    return CheckResult(
        name=name,
        passed=not missing,
        detail=(
            f"missing on $PATH: {', '.join(missing)}"
            if missing
            else f"found: {', '.join(required)}"
        ),
        phase=0,
        duration_ms=int((time.monotonic() - t0) * 1000),
    )


# Backend-runtime binaries by profile. gb10 and linux-server both serve via k3s
# (Docker was eradicated); macos serves native MLX, so it needs neither k3s nor
# systemctl (launchd owns services there). ip/curl are the shared floor.
_REQUIRED_BINARIES: dict[str, tuple[str, ...]] = {
    GB10: ("k3s", "ip", "curl", "systemctl"),
    LINUX_SERVER: ("k3s", "ip", "curl", "systemctl"),
    MACOS: ("curl",),
}


def _check_required_binaries(ctx: CheckContext) -> CheckResult:
    t0 = time.monotonic()
    required = _REQUIRED_BINARIES.get(get_host_profile().name, _REQUIRED_BINARIES[GB10])
    return _binaries_result("required_binaries_on_path", required, t0)


# ---------------------------------------------------------------------------
# Phase 2 - live readiness
# ---------------------------------------------------------------------------


async def _probe_one(url: str, timeout: float) -> tuple[bool, str]:
    import httpx

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            r = await client.get(url)
            return r.status_code == 200, f"HTTP {r.status_code}"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


async def _check_backends_healthy(ctx: CheckContext) -> CheckResult:
    """Run all backend ``/health`` probes concurrently against the
    shared deadline. A single slow backend no longer eats the whole
    budget - per-check timeout is clamped to ``min(per_check, remaining)``.

    Backends are k3s pods at chart-pinned ClusterIPs; probes the same
    endpoints the app resolves. The 720s shared budget is unchanged.
    (Docker/localhost was eradicated - k3s is the only backend runtime.)
    """
    t0 = time.monotonic()
    endpoints = _endpoints_from_config()
    per_check = min(5.0, ctx.remaining())

    results = await asyncio.gather(
        *(_probe_one(url, per_check) for url in endpoints.values()),
        return_exceptions=False,
    )

    details = []
    failed = []
    for (name, url), (ok, info) in zip(endpoints.items(), results):
        if ok:
            details.append(f"{name}=ok")
        else:
            failed.append(f"{name}({info})")

    if failed:
        return CheckResult(
            name="backends_healthy",
            passed=False,
            detail=f"unhealthy: {', '.join(failed)}; healthy: {', '.join(details) or 'none'}",
            phase=2,
            duration_ms=int((time.monotonic() - t0) * 1000),
        )
    return CheckResult(
        name="backends_healthy",
        passed=True,
        detail=", ".join(details),
        phase=2,
        duration_ms=int((time.monotonic() - t0) * 1000),
    )


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------

PHASE_0_CHECKS: list = [
    _check_no_boot_blocker,
    _check_required_binaries,
    _check_data_root_durable,
]


def _check_net_required_binaries(ctx: CheckContext) -> CheckResult:
    """Net-daemon variant: the WiFi/AP toolchain only (nmcli/iw/ip via the same
    sudo path as wifi.py; a missing one fails at first AP touch). Applies only
    to a WIFI_AP host; cmd_net_precondition EXIT_SKIPs off-appliance so this
    never runs where nmcli is legitimately absent."""
    t0 = time.monotonic()
    return _binaries_result(
        "net_required_binaries_on_path", ("nmcli", "iw", "ip", "sudo", "systemctl"), t0
    )


# Net-daemon precondition: minimal subset of Phase 0. No compose parse,
# no Docker/k3s presence checks - the daemon never touches the backend
# stack. Used by ``meeting-scribe-net.service``'s ExecCondition.
NET_PRECONDITION_CHECKS: list = [
    _check_no_boot_blocker,
    _check_net_required_binaries,
]


# Phase 1 used to assert the .env carried the backend ClusterIP URLs; the
# endpoints are now chart-pinned constants that cannot be missing, so the
# phase is empty and boot goes straight to the live Phase 2 probes.
PHASE_1_CHECKS: list = []

PHASE_2_CHECKS: list = [
    # Phase 2 entries are async - called separately in run_live_phases.
    _check_backends_healthy,
]


def _default_repo_root() -> Path:
    # preflight.py lives at src/meeting_scribe/preflight.py - three parents up
    return Path(__file__).resolve().parents[2]


def make_context(wait_seconds: float) -> CheckContext:
    repo = _default_repo_root()
    return CheckContext(
        repo_root=repo,
        env_file=repo / ".env.gb10",
        deadline=time.monotonic() + wait_seconds,
    )


def run_phase_0(ctx: CheckContext) -> list[CheckResult]:
    return [check(ctx) for check in PHASE_0_CHECKS]


def run_phase_1(ctx: CheckContext) -> list[CheckResult]:
    # k3s is the only backend runtime - Phase 1 verifies the ClusterIP wiring.
    return [check(ctx) for check in PHASE_1_CHECKS]


async def run_phase_2(ctx: CheckContext) -> list[CheckResult]:
    """Poll every Phase 2 check against the shared wall-clock deadline.

    Each check is retried every ``_PHASE2_POLL_INTERVAL`` seconds until it
    passes or ``ctx.remaining()`` hits zero. The final (worst) result per
    check is what we return - so ``--wait 420`` becomes a real 7-minute
    budget for the backend stack to come up, not a per-probe timeout.
    """
    results: list[CheckResult] = []
    for check in PHASE_2_CHECKS:
        res = await check(ctx)
        while not res.passed and ctx.remaining() > 0:
            await asyncio.sleep(min(_PHASE2_POLL_INTERVAL, ctx.remaining()))
            if ctx.remaining() <= 0:
                break
            res = await check(ctx)
        results.append(res)
    return results


_PHASE2_POLL_INTERVAL = 5.0


def classify_exit(results: list[CheckResult]) -> int:
    """Map a list of check results to a reserved exit code.

    ``BOOT_BLOCKED`` present → 65. Any Phase 0 hard failure → 64.
    Phase 1/2 failures → 1 (soft, retriable). Otherwise 0.
    """
    if any((not r.passed) and r.name == "no_boot_blocker" for r in results):
        return EXIT_BLOCKED
    if any((not r.passed) and r.phase == 0 and not r.warn_only for r in results):
        return EXIT_HARD_FAIL
    if any((not r.passed) and not r.warn_only for r in results):
        return EXIT_SOFT_FAIL
    return EXIT_OK


def format_report(results: list[CheckResult]) -> str:
    lines = []
    for r in results:
        status = "PASS" if r.passed else ("WARN" if r.warn_only else "FAIL")
        lines.append(f"  [{status}] phase{r.phase} {r.name} ({r.duration_ms}ms): {r.detail}")
    return "\n".join(lines)


async def run_all(
    ctx: CheckContext, *, skip_blocker: bool = False, skip_backends: bool = False
) -> list[CheckResult]:
    """Run every phase in order, short-circuiting on a hard Phase 0 failure.

    ``skip_blocker=True`` omits ``no_boot_blocker`` from Phase 0 (the documented
    ``--manual`` / ``--seed`` / ``unblock`` recovery paths *from* a blocker state
    must not be blocked by the marker they clear). ``skip_backends=True`` omits
    the Phase 2 live-backend probes (mirrors ``skip_hardware`` for the pre-push
    gate) so the pipeline can be checked without a running stack.
    """
    checks = PHASE_0_CHECKS
    if skip_blocker:
        checks = [c for c in PHASE_0_CHECKS if c is not _check_no_boot_blocker]
    results = [c(ctx) for c in checks]
    if any(not r.passed and r.phase == 0 and not r.warn_only for r in results):
        return results
    results += run_phase_1(ctx)
    # If Phase 1 hard-failed (e.g. docker_daemon), skip the live probes.
    if any(not r.passed and not r.warn_only for r in results if r.phase == 1):
        return results
    if not skip_backends:
        results += await run_phase_2(ctx)
    return results


def write_post_ready() -> None:
    """Called from the server lifespan immediately before sd_notify('READY=1').

    Writes a small ``last-good-boot`` audit record and clears any stale
    ``BOOT_BLOCKED`` marker. Safe to call multiple times.
    """
    d = _state_dir()
    d.mkdir(parents=True, exist_ok=True)
    payload = {
        "ts": time.time(),
        "pid": os.getpid(),
    }
    tmp = d / "last-good-boot.json.tmp"
    final = d / "last-good-boot.json"
    tmp.write_text(json.dumps(payload))
    os.replace(tmp, final)
    blocker = boot_blocked_path()
    if blocker.exists():
        try:
            blocker.unlink()
            logger.info("Cleared stale BOOT_BLOCKED marker after successful boot")
        except OSError as e:
            logger.warning("Failed to clear BOOT_BLOCKED marker: %s", e)


def write_audit(results: list[CheckResult], *, mode: str) -> None:
    """Write a preflight-run snapshot to the state dir for later inspection."""
    d = _state_dir()
    d.mkdir(parents=True, exist_ok=True)
    payload = {
        "ts": time.time(),
        "mode": mode,
        "results": [
            {
                "name": r.name,
                "phase": r.phase,
                "passed": r.passed,
                "warn_only": r.warn_only,
                "detail": r.detail,
                "duration_ms": r.duration_ms,
            }
            for r in results
        ],
    }
    tmp = preflight_audit_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2))
    os.replace(tmp, preflight_audit_path())


def write_boot_blocked(reason: str) -> None:
    d = _state_dir()
    d.mkdir(parents=True, exist_ok=True)
    boot_blocked_path().write_text(f"{time.ctime()}: {reason}\n")


# ---------------------------------------------------------------------------
# CLI entry points (invoked from cli.py)
# ---------------------------------------------------------------------------


def cmd_manual(wait_seconds: float) -> int:
    """Run every phase live. Human-readable report. Operator tool.

    Skips the ``no_boot_blocker`` check so an existing ``BOOT_BLOCKED``
    marker doesn't fail the check that's supposed to *clear* it. On
    all-green, the marker is removed as the documented recovery path.

    Exit 0 on all-green, non-zero on any hard failure. Intentionally
    tolerant of warnings.
    """
    ctx = make_context(wait_seconds)
    results = asyncio.run(run_all(ctx, skip_blocker=True))
    print("meeting-scribe preflight (manual)")
    print(format_report(results))
    code = classify_exit(results)
    write_audit(results, mode="manual")
    if code == EXIT_OK:
        print("Result: GREEN")
        blocker = boot_blocked_path()
        if blocker.exists():
            blocker.unlink(missing_ok=True)
            print(f"Cleared {blocker}")
    else:
        print(f"Result: FAIL (exit {code})")
    return code


def _stand_down_for_splatfarm(unit_label: str) -> int | None:
    """Radio mutual-exclusivity gate shared by both ExecCondition entry points.

    The MT7925 is single-radio: when splatfarm has claimed it (field-capture
    mode, ``/run/splatfarm/radio-claimed``), splatfarm owns the AP + captive
    ``:80`` and the splat viewer owns ``:443``, so meeting-scribe MUST stand
    down. Returning ``EXIT_SKIP`` makes systemd report the unit as
    condition-skipped (clean) instead of letting ExecStart crash-loop to
    ``failed`` fighting for the ports. Returns ``None`` when meeting-scribe
    legitimately owns the radio (normal modes), so boot proceeds.
    """
    from meeting_scribe import radio_claim

    if radio_claim.splat_owns_radio():
        print(
            f"[SKIP] {unit_label}: splatfarm owns the shared radio "
            "(field-capture mode); standing down by design",
            file=sys.stderr,
        )
        return EXIT_SKIP
    return None


def cmd_precondition() -> int:
    """Phase 0 only. Used by systemd ExecCondition. Reserved exit codes."""
    skip = _stand_down_for_splatfarm("meeting-scribe.service")
    if skip is not None:
        return skip
    ctx = make_context(wait_seconds=10.0)
    results = run_phase_0(ctx)
    code = classify_exit(results)
    # Short, single-line output per check so journalctl shows the state
    # of the gate without spamming the journal.
    for r in results:
        tag = "PASS" if r.passed else ("WARN" if r.warn_only else "FAIL")
        print(f"[{tag}] {r.name}: {r.detail}", file=sys.stderr)
    return code


def cmd_net_precondition() -> int:
    """Net-daemon Phase 0. Used by ``meeting-scribe-net.service``'s
    ExecCondition. Intentionally narrower than ``cmd_precondition``:
    no Docker / k3s / compose checks - the daemon doesn't touch those.

    Runs in well under 2 s. Returns the same reserved exit codes as
    the main precondition so the unit file can share the
    ``RestartPreventExitStatus=64 65`` semantics.
    """
    if not get_host_profile().has(Cap.WIFI_AP):
        # No AP radio off the appliance (linux-server/macos): the net daemon has
        # nothing to own, so condition-skip instead of failing on absent nmcli/iw.
        print("[SKIP] meeting-scribe-net.service: no WiFi AP capability", file=sys.stderr)
        return EXIT_SKIP
    skip = _stand_down_for_splatfarm("meeting-scribe-net.service")
    if skip is not None:
        return skip
    ctx = make_context(wait_seconds=10.0)
    results = [check(ctx) for check in NET_PRECONDITION_CHECKS]
    code = classify_exit(results)
    for r in results:
        tag = "PASS" if r.passed else ("WARN" if r.warn_only else "FAIL")
        print(f"[{tag}] {r.name}: {r.detail}", file=sys.stderr)
    return code


def cmd_boot(wait_seconds: float) -> int:
    """Phase 1 + Phase 2. Used by systemd ExecStartPre."""
    ctx = make_context(wait_seconds)
    results = run_phase_1(ctx)
    if not any(not r.passed and not r.warn_only for r in results):
        results += asyncio.run(run_phase_2(ctx))
    for r in results:
        tag = "PASS" if r.passed else ("WARN" if r.warn_only else "FAIL")
        print(f"[{tag}] phase{r.phase} {r.name}: {r.detail}", file=sys.stderr)
    return EXIT_OK if all(r.passed or r.warn_only for r in results) else EXIT_SOFT_FAIL


# ---------------------------------------------------------------------------
# Phase 6 - `preflight --mode=demo` checks
#
# These run AFTER Phase 0 + Phase 1 + Phase 2 (so the inference stack is
# known-healthy). They cover the hardware-attached pieces the operator
# cares about for a customer demo: mic actually capturing, SP325 wideband
# compliance, AP profile rotatable, hotspot live.
#
# Each carries ``hardware_required=True`` so ``--skip-hardware`` can
# short-circuit them for CI runs that don't have the GB10 connected.
# ---------------------------------------------------------------------------


async def _check_mic_bound_and_live(_ctx: CheckContext) -> CheckResult:
    """Mic liveness check for the demo gate.

    The CLI's preflight subcommand runs in a separate Python process
    from the meeting-scribe server, so the in-process
    ``state.server_mic_active`` / ``state.last_nonzero_audio_ts``
    primitives reflect an empty CLI state, not the running daemon.
    Query ``/api/status`` instead so the demo gate sees the actual
    audio pipeline state. Phase 5's in-server preflight uses the
    direct ``probe_mic_liveness`` helper; the contract is the same
    (probe-local epoch, non-zero sample required) - just observed
    through different surfaces.
    """
    t0 = time.monotonic()
    try:
        from meeting_scribe.cli._common import (
            UnauthenticatedRedirect,
            _api_request,
        )

        try:
            data = _api_request("/api/status")
        except UnauthenticatedRedirect as exc:
            return CheckResult(
                name="mic_bound_and_live",
                passed=False,
                detail=(
                    f"/api/status redirected to {exc.suffix} - admin auth "
                    "required for demo-gate mic check"
                ),
                phase=2,
                duration_ms=int((time.monotonic() - t0) * 1000),
                hardware_required=True,
            )
        if not isinstance(data, dict):
            return CheckResult(
                name="mic_bound_and_live",
                passed=False,
                detail="could not reach /api/status - is the server running?",
                phase=2,
                duration_ms=int((time.monotonic() - t0) * 1000),
                hardware_required=True,
            )

        route_status = data.get("audio_route_status") or "ok"
        if route_status != "ok":
            return CheckResult(
                name="mic_bound_and_live",
                passed=False,
                detail=(
                    f"audio_route_status='{route_status}' - resolve the "
                    "admin-notifications banner before the demo"
                ),
                phase=2,
                duration_ms=int((time.monotonic() - t0) * 1000),
                hardware_required=True,
            )

        server_mic_live = bool(data.get("server_mic_active_live"))
        if not server_mic_live:
            return CheckResult(
                name="mic_bound_and_live",
                passed=False,
                detail=(
                    "server-side mic capture is not running - enable "
                    "mic_active in the audio routing admin panel"
                ),
                phase=2,
                duration_ms=int((time.monotonic() - t0) * 1000),
                hardware_required=True,
            )

        # Capture is bound + flagged live. Check that the audio_chunks
        # metric is moving - two reads, short interval. A stuck capture
        # process (subprocess hung, ALSA buffer wedged) shows up here
        # as a frozen counter even though server_mic_active_live=True.
        chunks0 = data.get("metrics", {}).get("audio_chunks")
        await asyncio.sleep(0.6)
        data2 = _api_request("/api/status") or {}
        chunks1 = data2.get("metrics", {}).get("audio_chunks")
        advanced = isinstance(chunks0, int) and isinstance(chunks1, int) and chunks1 > chunks0
        if not advanced:
            return CheckResult(
                name="mic_bound_and_live",
                passed=False,
                detail=(
                    f"audio capture stuck - audio_chunks frozen at {chunks0!r} "
                    "across consecutive reads (capture subprocess may be hung)"
                ),
                phase=2,
                duration_ms=int((time.monotonic() - t0) * 1000),
                hardware_required=True,
            )

        return CheckResult(
            name="mic_bound_and_live",
            passed=True,
            detail=(
                f"server_mic_active_live=true, audio_chunks advanced "
                f"{chunks1 - chunks0} between reads"
            ),
            phase=2,
            duration_ms=int((time.monotonic() - t0) * 1000),
            hardware_required=True,
        )
    except Exception as exc:
        return CheckResult(
            name="mic_bound_and_live",
            passed=False,
            detail=f"probe raised: {exc!s}",
            phase=2,
            duration_ms=int((time.monotonic() - t0) * 1000),
            hardware_required=True,
        )


async def _check_sp325_compliance(_ctx: CheckContext) -> CheckResult:
    """SP325 wideband-mode compliance check.

    PASS on ``pass``, pass-with-warn on ``warn`` (recordable but thin
    audio - NR toggles on via Dell Peripheral Manager), FAIL on
    ``fail``. Wraps ``speakerphone.compliance.probe_device`` so the
    gate uses the same code path as the on-box CLI
    (``meeting-scribe speakerphone compliance``).
    """
    t0 = time.monotonic()
    try:
        from meeting_scribe.audio.audio_routing import (
            SETTINGS_AUDIO_MEETING_MIC_NODE,
        )
        from meeting_scribe.server_support.settings_store import _load_settings_override
        from meeting_scribe.speakerphone import compliance as _comp

        mic_node = str(_load_settings_override().get(SETTINGS_AUDIO_MEETING_MIC_NODE) or "").strip()
        if not mic_node:
            return CheckResult(
                name="sp325_compliance_ok",
                passed=False,
                detail="no mic configured - can't probe SP325 wideband state",
                phase=2,
                duration_ms=int((time.monotonic() - t0) * 1000),
                hardware_required=True,
            )
        report = _comp.probe_device(mic_node)
    except Exception as exc:
        return CheckResult(
            name="sp325_compliance_ok",
            passed=False,
            detail=f"compliance probe raised: {exc!s}",
            phase=2,
            duration_ms=int((time.monotonic() - t0) * 1000),
            hardware_required=True,
        )
    # ``probe_device`` returns a ``ComplianceResult`` dataclass; status is
    # one of "pass" / "warn" / "fail".
    status = getattr(report, "status", "fail")
    passed = status in {"pass", "warn"}
    return CheckResult(
        name="sp325_compliance_ok",
        passed=passed,
        detail=f"compliance status={status}: {getattr(report, 'reason', '') or 'see report'}",
        phase=2,
        duration_ms=int((time.monotonic() - t0) * 1000),
        warn_only=(status == "warn"),
        hardware_required=True,
    )


async def _check_ap_profile_valid(_ctx: CheckContext) -> CheckResult:
    """The DellDemo-AP profile's security must be a state nmcli can modify.

    The open admin AP has NO wireless-security section by design (the
    fresh add omits wifi-sec args); sae carries ``key-mgmt=sae``. The
    broken state is a section that EXISTS with an empty key-mgmt - nmcli
    then refuses later modifies (the 2026-05-14 demo failure)."""
    t0 = time.monotonic()
    try:
        from meeting_scribe import wifi as _wifi

        proc = subprocess.run(  # noqa: S603
            [  # noqa: S607
                "sudo",
                "nmcli",
                "-t",
                "-f",
                "802-11-wireless-security.key-mgmt",
                "con",
                "show",
                _wifi.AP_CON_NAME,
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception as exc:
        return CheckResult(
            name="ap_profile_valid",
            passed=False,
            detail=f"nmcli probe raised: {exc!s}",
            phase=2,
            duration_ms=int((time.monotonic() - t0) * 1000),
            hardware_required=True,
        )
    out = (proc.stdout or "").strip()
    # ``-t`` terse output is ``field:value``; no line at all means the
    # security section is absent, the healthy open-AP state.
    key_mgmt = ""
    section_present = False
    for line in out.splitlines():
        if line.startswith("802-11-wireless-security.key-mgmt:"):
            section_present = True
            key_mgmt = line.split(":", 1)[1].strip()
            break
    passed = (not section_present) or key_mgmt in ("owe", "sae")
    return CheckResult(
        name="ap_profile_valid",
        passed=passed,
        detail=(
            f"key-mgmt={key_mgmt or 'absent (open AP, healthy)'}"
            if passed
            else "wireless-security section present but key-mgmt is empty - "
            "inconsistent profile; the next wifi bring-up delete-recreates it"
        ),
        phase=2,
        duration_ms=int((time.monotonic() - t0) * 1000),
        hardware_required=True,
    )


async def _check_hotspot_up(_ctx: CheckContext) -> CheckResult:
    """AP active (live nmcli probe).

    Post-meeting-mode-strip: the AP is brought up once at boot via
    ``runtime.lifespan`` and never rotates per-meeting, so this check
    is a simple ``nmcli con show --active`` probe.
    """
    t0 = time.monotonic()
    try:
        from meeting_scribe import wifi as _wifi

        active = _wifi._nmcli_ap_is_active(bypass_cache=True)
    except Exception as exc:
        return CheckResult(
            name="hotspot_up",
            passed=False,
            detail=f"nmcli probe raised: {exc!s}",
            phase=2,
            duration_ms=int((time.monotonic() - t0) * 1000),
            hardware_required=True,
        )
    return CheckResult(
        name="hotspot_up",
        passed=bool(active),
        detail="AP active" if active else "AP not active",
        phase=2,
        duration_ms=int((time.monotonic() - t0) * 1000),
        hardware_required=True,
    )


async def _check_baseline_compliance(_ctx: CheckContext) -> CheckResult:
    """Firmware + apt baseline compliance (advisory WARN, never blocks).

    Flags when the appliance's host firmware (fwupd/LVFS) or Debian packages
    have drifted below the committed baseline. Wraps ``sddc gb10 compliance
    --json`` so the gate uses the exact same verdict as the on-box CLI
    (``sddc gb10 firmware status`` / ``sddc gb10 apt ensure``). Any inability to
    evaluate (sddc absent, no baseline shipped, timeout) is treated as a skip -
    a baseline probe must never be what fails a demo gate.
    """
    t0 = time.monotonic()
    name = "baseline_compliance_ok"

    def _result(passed, detail, *, warn_only=False):
        return CheckResult(
            name=name,
            passed=passed,
            detail=detail,
            phase=2,
            duration_ms=int((time.monotonic() - t0) * 1000),
            warn_only=warn_only,
            hardware_required=True,
        )

    sddc_bin = shutil.which("sddc")
    if sddc_bin is None:
        fallback = Path.home() / ".local" / "bin" / "sddc"
        sddc_bin = str(fallback) if fallback.exists() else None
    if sddc_bin is None:
        return _result(True, "sddc CLI not found - baseline check skipped", warn_only=True)

    try:
        proc = await asyncio.create_subprocess_exec(
            sddc_bin,
            "gb10",
            "compliance",
            "--json",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        raw, _ = await asyncio.wait_for(proc.communicate(), timeout=120)
        verdict = json.loads(raw.decode() or "{}")
    except (TimeoutError, OSError, ValueError) as exc:
        return _result(True, f"baseline check unavailable ({exc!s}) - skipped", warn_only=True)

    if verdict.get("error"):
        return _result(True, f"baseline check error: {verdict['error']} - skipped", warn_only=True)
    if verdict.get("ok"):
        return _result(True, "firmware + apt at committed baseline")

    parts: list[str] = []
    fw = verdict.get("firmware") or {}
    apt = verdict.get("apt") or {}
    if fw and not fw.get("ok"):
        parts.append(f"{fw.get('pending', 0)} firmware update(s) pending")
    if apt and not apt.get("ok"):
        parts.append(
            f"{apt.get('below', 0)} apt package(s) below baseline ({apt.get('baseline_from', '?')})"
        )
    detail = "BASELINE DRIFT: " + ("; ".join(parts) or "below committed baseline")
    detail += " - run `sddc gb10 firmware apply` / `sddc gb10 apt ensure --apply`"
    return _result(False, detail, warn_only=True)


DEMO_CHECKS = (
    _check_mic_bound_and_live,
    _check_sp325_compliance,
    _check_ap_profile_valid,
    _check_hotspot_up,
    _check_baseline_compliance,
    _check_lens_ocr_langs,
)


async def run_demo_checks(ctx: CheckContext, *, skip_hardware: bool) -> list[CheckResult]:
    """Run the Phase 6 demo gate. Every demo check needs appliance hardware
    (USB mic, SP325, AP radio, lens), so it short-circuits to ``passed=True``
    when ``skip_hardware=True`` (the CI / pre-push flag) OR the host profile has
    no WiFi AP (linux-server / macos): green by profile, not a device failure.
    """
    profile = get_host_profile()
    reason = "--skip-hardware" if skip_hardware else f"not applicable to {profile.name}"
    results: list[CheckResult] = []
    for check in DEMO_CHECKS:
        if skip_hardware or not profile.has(Cap.WIFI_AP):
            results.append(
                CheckResult(
                    name=check.__name__.lstrip("_").removeprefix("check_"),
                    passed=True,
                    detail=f"skipped ({reason})",
                    phase=2,
                    duration_ms=0,
                    hardware_required=True,
                )
            )
            continue
        results.append(await check(ctx))
    return results


def cmd_demo(
    wait_seconds: float, *, skip_hardware: bool = False, skip_backends: bool = False
) -> int:
    """``preflight --mode=demo`` - comprehensive pre-demo gate.

    Runs the regular preflight (Phase 0-2) plus the Phase 6 hardware checks
    (mic, SP325, AP profile, hotspot). ``meeting-scribe demo-smoke`` runs the
    full gate; ``scripts/ci_local.py`` passes ``--skip-hardware
    --skip-backends`` (no GB10 or running backends needed).
    """
    ctx = make_context(wait_seconds)
    results = asyncio.run(run_all(ctx, skip_blocker=True, skip_backends=skip_backends))
    # If the regular preflight failed, demo can't possibly pass. Append
    # placeholders so the operator sees the demo checks were skipped
    # downstream of the regular failure.
    if not any((not r.passed) and not r.warn_only for r in results):
        results += asyncio.run(run_demo_checks(ctx, skip_hardware=skip_hardware))
    print("meeting-scribe preflight (demo)")
    print(format_report(results))
    code = classify_exit(results)
    write_audit(results, mode="demo")
    if code == EXIT_OK:
        print("Result: GREEN - ready for customer demo")
    else:
        print(f"Result: FAIL (exit {code}) - fix the above before starting a demo")
    return code


def cmd_shutdown() -> int:
    """Static-only subset. Called by ExecStopPost during real shutdowns.

    Runs Phase 0 checks that don't depend on Docker/network/user-session
    state. Writes the audit JSON but never blocks shutdown itself.
    """
    ctx = make_context(wait_seconds=10.0)
    # Skip no_boot_blocker - we're writing, not reading, the blocker.
    results = [c(ctx) for c in PHASE_0_CHECKS if c is not _check_no_boot_blocker]
    write_audit(results, mode="shutdown")
    for r in results:
        tag = "PASS" if r.passed else ("WARN" if r.warn_only else "FAIL")
        print(f"[{tag}] {r.name}: {r.detail}", file=sys.stderr)
    if any(not r.passed and not r.warn_only for r in results):
        write_boot_blocked(
            "static preflight failed at shutdown: "
            + "; ".join(r.detail for r in results if not r.passed)
        )
    return EXIT_OK  # never block shutdown
