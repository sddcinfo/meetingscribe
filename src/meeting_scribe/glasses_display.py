"""INMO GO3 glasses lens-display reconcile: meeting-triggered, splat-safe.

Starts/stops the ``meeting-scribe-glasses.service`` systemd unit (the
``sovereignsight_hub`` display sidecar, which streams completed EN/JA
translation lines to the lens over ch5 Bluetooth) in step with the meeting
lifecycle. The unit is installed DORMANT - no ``[Install] WantedBy=``, see
``cli/install_service.py:_render_glasses_unit`` - this reconcile is the sole
start/stop control.

Desired-running requires ALL of:
  * the operator opted in (``glasses_display_enabled`` setting)
  * a meeting is actively recording (``state.current_meeting`` is set)
  * splatfarm does not own the shared MT7925 radio (field-capture mode is a
    posture the glasses display has no business intruding on)
  * a glasses MAC is resolvable (configured sink, ``$INMO_MAC``, or the
    vendored driver default - see :func:`_resolve_glasses_mac`)

Best-effort throughout: a glasses hiccup must never break meeting start/stop
or the admin toggle, so every entry point catches broadly and logs.

``cmd_glasses_precondition`` (the unit's ExecCondition) lives here rather
than beside ``cmd_net_precondition`` in ``meeting_scribe.preflight`` because
that file is already at the 1000-line ceiling - the same constraint that
keeps this module's settings accessor out of ``settings_store.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import tempfile
import time
from pathlib import Path

from meeting_scribe.server_support.settings_store import (
    _effective_glasses_lens_brightness,
    _effective_glasses_lens_display_mode,
    _effective_glasses_lens_volume,
    _load_settings_override,
    _save_settings_override,
)

logger = logging.getLogger(__name__)

SETTINGS_GLASSES_DISPLAY_ENABLED = "glasses_display_enabled"
SETTINGS_GLASSES_LENS_DISPLAY_MODE = "glasses_lens_display_mode"
SETTINGS_GLASSES_LENS_BRIGHTNESS = "glasses_lens_brightness"
SETTINGS_GLASSES_LENS_VOLUME = "glasses_lens_volume"
GLASSES_UNIT = "meeting-scribe-glasses.service"

# Presentation mode: an operator-wide "we're presenting slides, not chatting"
# toggle. Not glasses-specific, but co-located here per this module's
# constant-beside-accessor convention rather than growing settings_store.py.
# ``SETTINGS_PRESENTATION_VERSION`` is a monotonic counter bumped on every
# SET (see routes/admin_audio_glasses_controls.py), so a reconnecting client
# can tell an out-of-order broadcast apart from the current value.
SETTINGS_PRESENTATION_MODE = "presentation_mode"
SETTINGS_PRESENTATION_VERSION = "presentation_version"

# The lens display filter (display-only): show both language columns, or a
# single language. Shared by the setter's validation and the admin endpoint.
_LENS_DISPLAY_MODES: tuple[str, ...] = ("both", "en", "ja")

# bluez sink nodes are named ``bluez_output.<MAC_with_underscores>.1`` (see
# bt.py's ``_bluez_sink_node_for_mac``); this is the reverse mapping.
_MAC_UNDERSCORE_RE = re.compile(r"([0-9A-Fa-f]{2}_){5}[0-9A-Fa-f]{2}")


def _effective_glasses_display_enabled() -> bool:
    """Operator opt-in for the glasses lens display; default off."""
    override = _load_settings_override().get(SETTINGS_GLASSES_DISPLAY_ENABLED)
    return override if isinstance(override, bool) else False


def _effective_presentation_mode() -> bool:
    """Operator presentation-mode toggle; default off."""
    override = _load_settings_override().get(SETTINGS_PRESENTATION_MODE)
    return override if isinstance(override, bool) else False


def _effective_presentation_version() -> int:
    """Monotonic counter bumped on every presentation-mode SET; default 0."""
    override = _load_settings_override().get(SETTINGS_PRESENTATION_VERSION)
    if isinstance(override, int) and not isinstance(override, bool):
        return override
    return 0


# Serializes SET /api/admin/audio/glasses/presentation end to end: persist
# both keys, bump the version, and broadcast, as one critical section. This
# is a single server process, so this asyncio.Lock is what stops two
# opposing concurrent requests (enabled=True racing enabled=False) from
# persisting one value while broadcasting the other's, and is what makes the
# version counter strictly increasing under concurrency. Unlike the lens
# display mode / brightness / volume setters below, presentation mode is a
# pure explicit SET - there is no read-then-write of the boolean itself, only
# the version's read-increment-write needs the lock.
_PRESENTATION_MODE_LOCK = asyncio.Lock()


async def set_presentation_mode(enabled: bool) -> dict:
    """Persist presentation mode + bump its version, then broadcast.

    Returns ``{"presentation_mode": enabled, "version": new_version}``, the
    same shape as the admin endpoint's response. Idempotent in value (setting
    the same ``enabled`` twice persists true both times) but never in
    version: every call bumps it, so a client can always tell a fresher
    broadcast from a stale one.
    """
    async with _PRESENTATION_MODE_LOCK:
        new_version = _effective_presentation_version() + 1
        _save_settings_override(
            {
                SETTINGS_PRESENTATION_MODE: enabled,
                SETTINGS_PRESENTATION_VERSION: new_version,
            }
        )

        from meeting_scribe.runtime import state

        payload = {
            "type": "presentation_mode_changed",
            "presentation_mode": enabled,
            "version": new_version,
            "meeting_id": state.current_meeting.meeting_id if state.current_meeting else None,
        }
        try:
            from meeting_scribe.server_support.broadcast import _broadcast_json

            await _broadcast_json(payload)
        except Exception:
            logger.exception("presentation mode broadcast failed (best-effort, not raised)")

        return {"presentation_mode": enabled, "version": new_version}


async def set_lens_display_mode(mode: str) -> str:
    """Validate, persist, and broadcast a lens display-mode change. Returns the
    applied mode.

    The single canonical core for a display-only lens filter, shared by the
    admin endpoint and (later) the GO-button action so every path emits the
    same live update:

      1. ``mode`` must be one of ``both``/``en``/``ja`` (anything else raises
         ``ValueError``, which callers map to a 400).
      2. When a meeting is active and ``mode`` is a single language, that
         language must be in the meeting pair (a lens showing only a language
         nobody is translating to would be blank).
      3. Persist via ``_save_settings_override``.
      4. IMMEDIATELY broadcast the ``lens_display_mode_changed`` control frame so
         attached sidecars re-render at once. A broadcast failure is logged, not
         raised: the persisted setting plus the per-connection ``meeting_meta``
         snapshot are the source of truth and self-heal on the sidecar's next
         connect.

    Deliberately does NOT reconcile audio routing or restart the display unit:
    a display-only change must not fail on an unrelated audio-routing error.
    """
    if mode not in _LENS_DISPLAY_MODES:
        raise ValueError(f"mode must be one of {list(_LENS_DISPLAY_MODES)}, got {mode!r}")

    if mode != "both":
        from meeting_scribe.runtime import state

        meeting = state.current_meeting
        if meeting is not None:
            pair = [
                str(code).strip().lower()
                for code in (getattr(meeting, "language_pair", None) or [])
                if str(code).strip()
            ]
            if pair and mode not in pair:
                raise ValueError(f"language {mode!r} is not in the active meeting pair {pair}")

    _save_settings_override({SETTINGS_GLASSES_LENS_DISPLAY_MODE: mode})

    try:
        from meeting_scribe.server_support.broadcast import _broadcast_json

        await _broadcast_json({"type": "lens_display_mode_changed", "mode": mode})
    except Exception:
        logger.exception("lens display mode broadcast failed (best-effort, not raised)")

    return mode


async def cycle_lens_display_mode() -> str:
    """Advance the lens display mode to the next value and return it applied.

    The canonical core for the GO-button "cycle display mode" action: reads
    the current persisted mode, then tries each following entry in
    ``_LENS_DISPLAY_MODES`` in order (wrapping past the end), applying the
    first one :func:`set_lens_display_mode` accepts. That reuses the exact
    same pair-validation rather than duplicating it, so a single language
    invalid for the active meeting pair is skipped in favor of the next
    candidate. ``"both"`` is unconditionally valid (see
    :func:`set_lens_display_mode`), so this always lands on a value within
    one full lap even when a meeting pair excludes both single languages.

    The read and the write happen inside this one call: a glasses button
    dispatcher calling the admin endpoint never races a concurrent admin
    change the way a client-side read-then-write across two requests would.
    """
    current = _effective_glasses_lens_display_mode()
    start = _LENS_DISPLAY_MODES.index(current)
    last_error: ValueError | None = None
    for step in range(1, len(_LENS_DISPLAY_MODES) + 1):
        candidate = _LENS_DISPLAY_MODES[(start + step) % len(_LENS_DISPLAY_MODES)]
        try:
            return await set_lens_display_mode(candidate)
        except ValueError as exc:
            last_error = exc
    raise last_error  # pragma: no cover - "both" always validates, see above


def _validate_glasses_control_level(level: int) -> None:
    """Shared 0-100 integer validation for brightness/volume. Raises ``ValueError``."""
    if isinstance(level, bool) or not isinstance(level, int) or not 0 <= level <= 100:
        raise ValueError(f"level must be an integer between 0 and 100, got {level!r}")


async def set_glasses_brightness(level: int) -> int:
    """Validate, persist, and broadcast a lens brightness change. Returns the
    applied level.

    Mirrors :func:`set_lens_display_mode`'s shape for a plain 0-100 integer
    control rather than a display-mode enum:

      1. ``level`` must be a real int (booleans rejected) in 0-100 (anything
         else raises ``ValueError``, which callers map to a 400).
      2. Persist via ``_save_settings_override``. This is write-only device
         seeding for the UI slider on next load, NOT a value the glasses
         report back: the setting persists in the lens hardware itself, so it
         is never re-read and reissued (unlike the display mode, there is no
         reconnect self-heal here).
      3. IMMEDIATELY broadcast the ``glasses_brightness_changed`` control frame
         so an attached sidecar applies it at once. A broadcast failure is
         logged, not raised: a hiccup here must never fail the request.
    """
    _validate_glasses_control_level(level)

    _save_settings_override({SETTINGS_GLASSES_LENS_BRIGHTNESS: level})

    try:
        from meeting_scribe.server_support.broadcast import _broadcast_json

        await _broadcast_json({"type": "glasses_brightness_changed", "brightness": level})
    except Exception:
        logger.exception("glasses brightness broadcast failed (best-effort, not raised)")

    return level


async def set_glasses_volume(level: int) -> int:
    """Validate, persist, and broadcast a lens volume change. Returns the
    applied level. See :func:`set_glasses_brightness`."""
    _validate_glasses_control_level(level)

    _save_settings_override({SETTINGS_GLASSES_LENS_VOLUME: level})

    try:
        from meeting_scribe.server_support.broadcast import _broadcast_json

        await _broadcast_json({"type": "glasses_volume_changed", "volume": level})
    except Exception:
        logger.exception("glasses volume broadcast failed (best-effort, not raised)")

    return level


# Server-owned step for the brightness/volume nudge controls (glasses-button
# dispatcher, admin +/- buttons). Shares the 0-100 scale the absolute
# set_glasses_brightness/set_glasses_volume controls already use; ten steps
# across the full range keeps one press feeling like a real change without
# needing many presses to cross it.
_GLASSES_LENS_ADJUST_STEP = 10


def _clamp_glasses_control_level(level: int) -> int:
    return max(0, min(100, level))


async def adjust_glasses_brightness(direction: str) -> int:
    """Nudge the lens brightness one server-owned step; returns the
    authoritative new level.

    The read (current persisted level), the compute (clamp(cur +/- step)),
    and the write happen inside this single call, so a glasses button
    dispatcher never has to read-then-write across two requests and race a
    concurrent admin change. Applies the result through the exact same
    :func:`set_glasses_brightness` core the absolute-set endpoint uses (same
    persist + broadcast), so the two controls never diverge.
    """
    if direction not in ("up", "down"):
        raise ValueError(f"direction must be 'up' or 'down', got {direction!r}")

    step = _GLASSES_LENS_ADJUST_STEP if direction == "up" else -_GLASSES_LENS_ADJUST_STEP
    current = _effective_glasses_lens_brightness()
    return await set_glasses_brightness(_clamp_glasses_control_level(current + step))


async def adjust_glasses_volume(direction: str) -> int:
    """Nudge the lens volume one server-owned step. See
    :func:`adjust_glasses_brightness`; same shape for volume."""
    if direction not in ("up", "down"):
        raise ValueError(f"direction must be 'up' or 'down', got {direction!r}")

    step = _GLASSES_LENS_ADJUST_STEP if direction == "up" else -_GLASSES_LENS_ADJUST_STEP
    current = _effective_glasses_lens_volume()
    return await set_glasses_volume(_clamp_glasses_control_level(current + step))


def _mac_from_configured_sink() -> str | None:
    """Glasses MAC embedded in the configured A2DP TTS sink node, if any.

    Used both as :func:`_resolve_glasses_mac`'s first preference and by unit
    install (``_render_glasses_unit``) to decide whether to pin
    ``Environment=INMO_MAC=`` - only when a sink is actually configured, so
    an unconfigured box doesn't bake a stale MAC into the unit at install
    time.
    """
    from meeting_scribe.audio.audio_routing import SETTINGS_AUDIO_GLASSES_TTS_SINK_NODE

    sink_node = str(_load_settings_override().get(SETTINGS_AUDIO_GLASSES_TTS_SINK_NODE, "") or "")
    match = _MAC_UNDERSCORE_RE.search(sink_node)
    return match.group(0).replace("_", ":").upper() if match else None


def _resolve_glasses_mac() -> str | None:
    """Configured sink, then ``$INMO_MAC``, then the vendored driver default."""
    mac = _mac_from_configured_sink()
    if mac:
        return mac
    env = os.environ.get("INMO_MAC")
    if env:
        return env.upper()
    try:
        from inmo_go3 import DEFAULT_MAC
    except Exception:
        return None
    return DEFAULT_MAC


def wipe_lens_frames(meeting_id: str) -> None:
    """Remove a meeting's memory-backed lens preview frames (best-effort).

    Called from the stop + cancel paths so an ended meeting's frames are gone
    even if the sidecar unit lingers before systemd tears its RuntimeDirectory
    down. Idempotent and never raises into the caller's lifecycle.
    """
    try:
        from sovereignsight_hub import lens_store

        lens_store.wipe_dir(lens_store.lens_dir(lens_store.runtime_root(), meeting_id))
    except Exception:
        logger.exception("lens frame wipe failed (best-effort, not raised)")


def _regenerate_glasses_unit() -> None:
    """Rewrite the glasses unit so a changed ``INMO_MAC`` takes effect.

    The unit bakes ``Environment=INMO_MAC=`` from the configured A2DP sink at
    render time (``install_service._render_glasses_unit``), so after an admin
    device/sink change the running unit is still pinned to the stale MAC: a
    ``daemon-reload`` re-reads the file but never restarts the process, and the
    sidecar keeps dialing the old glasses. So regenerate the unit on every
    reconcile (the atomic write is a no-op when the body is unchanged), and when
    the body actually changed and the unit is active, restart it so the fresh MAC
    reaches the sidecar process. Sync (file IO + systemctl); the async reconcile
    runs it in a thread. Best-effort inside its caller's try/except.
    """
    from meeting_scribe.cli.install_service import (
        _render_unit,
        _systemctl_user,
        _user_unit_dir,
        ensure_glasses_display_installed,
    )

    unit_path = _user_unit_dir() / GLASSES_UNIT
    desired_body = _render_unit(kind="glasses")
    existing_body = unit_path.read_text() if unit_path.exists() else None
    changed = existing_body != desired_body

    # Reuse the install helper (atomic rewrite iff changed, then daemon-reload)
    # rather than duplicating the write mechanism here.
    ensure_glasses_display_installed(quiet=True)

    if not changed:
        return
    _, active, _ = _systemctl_user("is-active", GLASSES_UNIT)
    if active.strip() == "active":
        logger.info("glasses display: INMO_MAC changed, restarting %s", GLASSES_UNIT)
        _systemctl_user("restart", GLASSES_UNIT)


async def ensure_glasses_display_registered() -> None:
    """Start/stop the glasses display unit to match the desired-running state.

    Called from meeting start, meeting stop, the boot audio-routing
    reconcile, and the admin display toggle. Idempotent - ``systemctl``
    start/stop are no-ops when already in the target state - and
    best-effort: every exception is caught and logged here, never raised,
    so a glasses hiccup can never break a caller's own lifecycle.
    """
    try:
        from meeting_scribe import radio_claim
        from meeting_scribe.cli.install_service import _systemctl_user
        from meeting_scribe.runtime import state

        # Regenerate the unit first so a changed glasses MAC is baked into the
        # file (and a running unit restarted onto it) before the start/stop below.
        await asyncio.to_thread(_regenerate_glasses_unit)

        if radio_claim.splat_owns_radio():
            logger.info(
                "glasses display: splatfarm owns the shared radio; standing down (%s)",
                GLASSES_UNIT,
            )
            await asyncio.to_thread(_systemctl_user, "stop", GLASSES_UNIT)
            return

        desired = (
            _effective_glasses_display_enabled()
            and state.current_meeting is not None
            and _resolve_glasses_mac() is not None
        )
        action = "start" if desired else "stop"
        rc, _out, err = await asyncio.to_thread(_systemctl_user, action, GLASSES_UNIT)
        if rc != 0:
            logger.warning(
                "glasses display: systemctl --user %s %s failed: %s", action, GLASSES_UNIT, err
            )
    except Exception:
        logger.exception("glasses display reconcile failed (best-effort, not raised)")


# How often the in-meeting watchdog reconciles the unit's running state. The
# unit is BindsTo=+PartOf= its parent with Restart=on-failure, but a parent
# bounce, an exhausted crash-loop, or a manual mid-meeting ``systemctl stop``
# takes it down with nothing to restart it until the next meeting lifecycle
# event. ~25s bounds that dark window without churning systemd every tick.
_GLASSES_WATCHDOG_INTERVAL_S = 25.0


def _glasses_watchdog_enabled() -> bool:
    """Production-only gate for the in-meeting watchdog.

    The dev sidecar shares the operator's systemd user bus with prod, so a
    dev-side start/stop would drive the REAL glasses unit. Reuse the identical
    ``SCRIBE_DEV_NO_DEVICE_TOUCH`` gate that already fences the boot glasses
    reconcile in ``runtime/lifespan.py`` so the two never diverge.
    """
    return os.environ.get("SCRIBE_DEV_NO_DEVICE_TOUCH") != "1"


async def ensure_glasses_display_running() -> None:
    """Cheap full reconcile of the glasses unit's running state.

    The SAME desired predicate as :func:`ensure_glasses_display_registered`
    (enabled AND a meeting is recording AND a MAC resolves AND splatfarm does
    not own the shared radio), decided against a single ``systemctl --user
    is-active`` probe: start only when desired-and-inactive, stop only when
    active-and-not-desired, otherwise nothing. Deliberately skips
    :func:`_regenerate_glasses_unit` (the unit rewrite + ``daemon-reload``) so a
    ~25s watchdog tick never churns systemd. A changed sink MAC is an admin
    action that already runs the full ``ensure_glasses_display_registered``
    reconcile, so the watchdog does not need to re-bake it.

    Best-effort: catches + logs, never raises (mirrors the registered path).
    """
    try:
        from meeting_scribe import radio_claim
        from meeting_scribe.cli.install_service import _systemctl_user
        from meeting_scribe.runtime import state

        # Audio-sink self-heal is deliberately NOT reconciled here. The
        # always-on glasses_audio_connector_loop owns the A2DP sink end to end
        # (boot connect + periodic re-probe + backoff), so it stays the single
        # owner: folding the sink reconcile back into this meeting-gated
        # watchdog would double-drive ConnectProfile / WirePlumber from two
        # loops. This watchdog now manages only the lens DISPLAY unit.

        desired = (
            _effective_glasses_display_enabled()
            and state.current_meeting is not None
            and _resolve_glasses_mac() is not None
            and not radio_claim.splat_owns_radio()
        )
        _rc, out, _err = await asyncio.to_thread(_systemctl_user, "is-active", GLASSES_UNIT)
        active = out.strip() == "active"

        if desired and not active:
            action = "start"
        elif active and not desired:
            action = "stop"
        else:
            return

        rc, _out, err = await asyncio.to_thread(_systemctl_user, action, GLASSES_UNIT)
        if rc != 0:
            logger.warning(
                "glasses display watchdog: systemctl --user %s %s failed: %s",
                action,
                GLASSES_UNIT,
                err,
            )
    except Exception:
        logger.exception("glasses display watchdog reconcile failed (best-effort, not raised)")


async def glasses_watchdog_loop() -> None:
    """Reconcile the glasses unit every ~25s until cancelled.

    Owned by the meeting lifecycle (started at meeting start, cancelled at
    meeting stop) so it only runs while a meeting is live, the exact window
    where a silently-dead lens matters. No-op in the dev instance so the dev
    front-end never drives the prod glasses unit.
    """
    if not _glasses_watchdog_enabled():
        logger.info("glasses display watchdog: dev instance, not starting")
        return
    logger.info("glasses display watchdog: started (interval=%.0fs)", _GLASSES_WATCHDOG_INTERVAL_S)
    try:
        while True:
            await ensure_glasses_display_running()
            await asyncio.sleep(_GLASSES_WATCHDOG_INTERVAL_S)
    except asyncio.CancelledError:
        logger.info("glasses display watchdog: stopped")
        raise


def start_glasses_watchdog() -> None:
    """Start the in-meeting lens watchdog, tracking its handle on runtime state.

    Idempotent: a still-running watchdog is left in place (it reads live state,
    so it already serves the new meeting too). Called from the meeting-start
    path. In the dev instance the task self-terminates at once via the loop's
    own gate, so this stays a no-op reconcile there.
    """
    from meeting_scribe.runtime import state

    existing = state._glasses_watchdog_task
    if existing is not None and not existing.done():
        return
    state._glasses_watchdog_task = asyncio.create_task(
        glasses_watchdog_loop(), name="glasses-watchdog"
    )


async def stop_glasses_watchdog() -> None:
    """Cancel + await the in-meeting lens watchdog and clear its handle.

    Idempotent (a double-stop finds no handle) and swallows the task's
    ``CancelledError``. Called from the meeting-stop path.
    """
    from meeting_scribe.runtime import state

    task = state._glasses_watchdog_task
    state._glasses_watchdog_task = None
    if task is None:
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


# How often the always-on connector re-runs the A2DP reconcile. Same ~25s
# cadence as the display watchdog: fast enough to catch a GO3 powered on
# between meetings, slow enough not to churn bluetoothctl/pw-dump.
_GLASSES_AUDIO_CONNECTOR_INTERVAL_S = 25.0

# Runtime status record leaf. Same ``$XDG_RUNTIME_DIR`` (/run/user/<uid>) tmpfs
# convention the lens sidecar uses (see sovereignsight_hub.lens_store), so the
# record lives beside the box's other per-user runtime state and is wiped on
# reboot rather than persisting stale connector state on durable disk.
_GLASSES_AUDIO_STATUS_SUBDIR = "meeting-scribe-glasses"
_GLASSES_AUDIO_STATUS_FILE = "audio-connector-status.json"


def _glasses_audio_status_path() -> Path:
    """Runtime path for the A2DP connector status record.

    Prefers ``$XDG_RUNTIME_DIR`` (set for every ``systemctl --user`` service,
    the tmpfs ``/run/user/<uid>``); falls back to ``/run/user/<uid>`` derived
    from the uid, then the system temp dir for a manual/dev run with neither.
    Documented default under a user unit:
    ``$XDG_RUNTIME_DIR/meeting-scribe-glasses/audio-connector-status.json``.
    """
    base = os.environ.get("XDG_RUNTIME_DIR")
    if base:
        root = Path(base)
    else:
        candidate = Path(f"/run/user/{os.getuid()}")
        root = candidate if candidate.is_dir() else Path(tempfile.gettempdir())
    return root / _GLASSES_AUDIO_STATUS_SUBDIR / _GLASSES_AUDIO_STATUS_FILE


def _write_glasses_audio_status(record: dict) -> None:
    """Atomically persist the connector status record (temp file + ``os.replace``).

    Best-effort: a runtime-write failure must never break the connector loop,
    so every OSError is swallowed and logged.
    """
    try:
        path = _glasses_audio_status_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(record), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        logger.exception("glasses a2dp connector: status write failed (best-effort, not raised)")


def read_glasses_audio_status() -> dict | None:
    """Read the last A2DP connector status record, or None when absent/unreadable.

    Consumed by ``meeting-scribe doctor glasses-audio`` to report the connector's
    last action/result/next-retry. Never raises.
    """
    try:
        loaded = json.loads(_glasses_audio_status_path().read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    return loaded if isinstance(loaded, dict) else None


async def _glasses_audio_connector_tick() -> None:
    """One connector pass: run the A2DP reconcile and persist a status record.

    Best-effort. ``ensure_glasses_audio_sink`` is itself best-effort (it reports
    ``action="error"`` rather than raising), but this wraps the call too so a
    surprise never escapes into the supervised loop and a status record is
    always written.
    """
    from meeting_scribe.audio.glasses_audio_reconcile import ensure_glasses_audio_sink

    error_class: str | None = None
    result = None
    try:
        result = await ensure_glasses_audio_sink()
    except Exception as exc:
        error_class = type(exc).__name__
        logger.exception("glasses a2dp connector tick failed (best-effort, not raised)")

    now = time.time()
    if result is None:
        action, connected, sink_present = "error", False, False
        error_class = error_class or "error"
    else:
        action, connected, sink_present = result.action, result.connected, result.sink_present
        if result.action == "error":
            error_class = error_class or "error"
    _write_glasses_audio_status(
        {
            "last_attempt_ts": now,
            "action": action,
            "connected": connected,
            "sink_present": sink_present,
            "error_class": error_class,
            "next_retry_ts": now + _GLASSES_AUDIO_CONNECTOR_INTERVAL_S,
        }
    )


async def glasses_audio_connector_loop() -> None:
    """Always-on A2DP connector: bring the GO3 sink up and keep it up.

    Ticks immediately on start (the boot connect that wakes a GO3 powered on
    before the box) then every ~25s. Deliberately NOT meeting-gated: the whole
    point is to reconnect a GO3 that was off at boot or dropped between
    meetings, so the sink is already live when the next meeting starts. The
    reconcile's own dev/splat/mac gates keep each tick a safe no-op otherwise.
    Production-only (the same ``SCRIBE_DEV_NO_DEVICE_TOUCH`` gate as the display
    watchdog, so the dev sidecar never drives the real device); best-effort,
    never raises except to propagate cancellation.
    """
    if not _glasses_watchdog_enabled():
        logger.info("glasses a2dp connector: dev instance, not starting")
        return
    logger.info(
        "glasses a2dp connector: started (interval=%.0fs)",
        _GLASSES_AUDIO_CONNECTOR_INTERVAL_S,
    )
    try:
        while True:
            await _glasses_audio_connector_tick()
            await asyncio.sleep(_GLASSES_AUDIO_CONNECTOR_INTERVAL_S)
    except asyncio.CancelledError:
        logger.info("glasses a2dp connector: stopped")
        raise


def cmd_glasses_precondition() -> int:
    """ExecCondition for ``meeting-scribe-glasses.service``.

    Reuses preflight's radio stand-down gate so every unit (main, net,
    glasses) observes the identical splat-mode contract.
    """
    from meeting_scribe.preflight import EXIT_OK, _stand_down_for_splatfarm

    skip = _stand_down_for_splatfarm(GLASSES_UNIT)
    if skip is not None:
        return skip
    return EXIT_OK
