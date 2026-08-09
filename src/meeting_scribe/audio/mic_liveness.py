"""Microphone liveness probe shared by meeting-start preflight + demo gate.

This module plugs two subtle holes:

1. A timestamp set BEFORE the probe started (prior session, background
   room noise from a different meeting) must not count as proof the mic
   is alive right now. The probe-local epoch contract is: reset
   ``state.last_nonzero_audio_ts = 0.0`` at the top of the probe, then
   require strict ``last_nonzero_audio_ts > probe_epoch_ts`` to pass.

2. ``state.server_mic_active = True`` alone is NOT proof. That flag
   means "the pw-record reader task is running", which says nothing
   about the audio it's pulling. A flapping USB connection, a kernel
   ALSA buffer hang, a mic with hardware mute on - all of these leave
   the capture happy while the data is all-zero. Always require fresh
   evidence of non-zero samples.

The probe is reused by:
  * ``routes/meeting_lifecycle._meeting_start_preflight`` (Phase 5)
  * ``preflight.run(mode="demo")`` (Phase 6 - the comprehensive
    pre-demo gate)

Sharing one helper means the contract cannot drift between the two
surfaces.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Literal

from meeting_scribe.runtime import state

logger = logging.getLogger(__name__)


# Floor matches ``ws.audio_input._AUDIO_LIVENESS_FLOOR`` so the
# liveness contract is symmetric: the inbound bumper and the probe
# read agree on what "non-zero sample" means. Lowered to ~1 int16 LSB
# 2026-05-29 so an aggressive-NR speakerphone (Dell SL525, ~2-LSB idle
# floor) registers as alive without the operator having to speak; exact
# digital zero (muted/dead mic) still fails. See the bumper's comment.
_LIVENESS_FLOOR = 3e-5

# Time the probe will wait for the running capture to produce a
# non-zero frame. 250 ms is too short for
# cold USB; 1.5 s covers the device-warmup variance on the USB speakerphone
# 20-M without making the preflight feel sluggish.
_PROBE_WAIT_S = 1.5

# Polling cadence inside the wait loop. Short enough to early-exit on
# the first frame; not so short the loop is CPU-busy.
_PROBE_POLL_S = 0.05


_LivenessKind = Literal[
    "no_mic_configured",
    "unresolved_route",
    "node_missing",
    "samples_all_zero",
    "capture_probe_timed_out",
    "ok",
    # Browser-mic mode: mic_node="" is the operator's deliberate
    # choice for laptop/browser mic capture. The browser audio WS
    # connects AFTER /api/meeting/start returns, so the server cannot
    # probe live frames here. The preflight returns ok with this
    # reason; the WS layer handles actual capture failures.
    "browser_mic_mode",
]


@dataclass
class LivenessResult:
    """Outcome of a single mic-readiness probe.

    ``ok=True`` means the probe observed a non-zero sample in the
    wait window. Anything else carries an actionable ``reason`` and a
    short ``detail`` the UI can render verbatim.
    """

    ok: bool
    reason: _LivenessKind
    detail: str
    probe_epoch_ts: float
    observed_at: float | None


def _fmt_node_for_human(node: str) -> str:
    """Trim long PipeWire node names to a recognizable tail for UI text."""
    if not node:
        return "(unconfigured)"
    if len(node) <= 72:
        return node
    return node[:32] + "…" + node[-32:]


async def probe_mic_liveness(*, timeout_s: float = _PROBE_WAIT_S) -> LivenessResult:
    """Run a probe-local epoch liveness check against the configured mic.

    Contract:

    1. ``mic_node`` is the configuration source-of-truth:
       - non-empty string: a server-side PipeWire source (e.g.
         SP325). Liveness is verified by the
         ``state.server_mic_active`` + ``last_nonzero_audio_ts`` path
         below.
       - empty string ("``"): the operator deliberately picked
         **Browser microphone** in the wizard. The browser audio
         WebSocket connects AFTER the meeting starts (no in-process
         source exists at start-handshake time), so this preflight
         returns ok with ``reason="browser_mic_mode"``; downstream
         WS-layer plumbing (``ws/audio_input``) is responsible for
         surfacing any actual capture failure once the browser
         connects. Pre-Phase-1 this path was falsely reported as
         ``no_mic_configured`` and blocked the start.
    2. ``state.audio_route_status`` must be ``"ok"``. The mic
       reconcile sets ``ambiguous`` / ``unresolved`` / ``capture_failed``
       on the failure paths; the meeting-start preflight refuses to
       start until reconcile clears them. (Browser-mic mode skips this
       check too - there's no PipeWire route to reconcile.)
    3. Reset ``state.last_nonzero_audio_ts = 0.0`` and capture
       ``probe_epoch_ts = monotonic()``. Pre-reset values, no matter
       how recent, never count.
    4. If ``state.server_mic_active`` is True, wait up to ``timeout_s``
       for the running capture to bump ``last_nonzero_audio_ts`` to a
       value strictly greater than ``probe_epoch_ts``. The bumper in
       ``ws/audio_input._handle_audio`` only fires on frames with
       ``peak > _LIVENESS_FLOOR``.
    5. Server mic NOT active (and we're not in browser-mic mode):
       there's no in-process source to wait on; return
       ``samples_all_zero`` immediately (the operator is expected to
       enable mic_active first; the preflight will re-run on retry).

    Returns :class:`LivenessResult`; never raises on the happy path.
    """
    mic_node = ""
    settings_route_status = "ok"
    try:
        # Lazy import - settings/state can be imported at module load
        # but reading them touches the file system.
        from meeting_scribe.audio.audio_routing import (
            SETTINGS_AUDIO_MEETING_MIC_NODE,
        )
        from meeting_scribe.server_support.settings_store import _load_settings_override

        settings = _load_settings_override()
        mic_node = str(settings.get(SETTINGS_AUDIO_MEETING_MIC_NODE) or "").strip()
    except Exception:
        logger.exception("probe_mic_liveness: failed to read mic settings")

    settings_route_status = getattr(state, "audio_route_status", "ok")
    probe_epoch_ts = time.monotonic()

    if not mic_node:
        # Browser-microphone mode. admin-audio-card.js:41-49 documents
        # that empty mic_node is the operator's deliberate choice for
        # this path. The browser audio WS connects AFTER start returns,
        # so we cannot check live frames here. Return ok; let the WS
        # layer surface any actual capture failure.
        return LivenessResult(
            ok=True,
            reason="browser_mic_mode",
            detail=(
                "Browser microphone selected (mic_node=''). Liveness will be "
                "verified by the audio WebSocket once the browser connects."
            ),
            probe_epoch_ts=probe_epoch_ts,
            observed_at=None,
        )

    if settings_route_status in {"ambiguous", "unresolved", "capture_failed"}:
        return LivenessResult(
            ok=False,
            reason="unresolved_route",
            detail=(
                f"Microphone routing status is '{settings_route_status}'. "
                "Resolve the audio-routing notification before starting a meeting."
            ),
            probe_epoch_ts=probe_epoch_ts,
            observed_at=None,
        )

    # Probe-local epoch - pre-reset values never count.
    state.last_nonzero_audio_ts = 0.0

    server_mic_active = bool(getattr(state, "server_mic_active", False))
    if not server_mic_active:
        return LivenessResult(
            ok=False,
            reason="samples_all_zero",
            detail=(
                f"Server-side mic capture is not running (target={_fmt_node_for_human(mic_node)}). "
                "Enable mic_active in the audio routing admin panel."
            ),
            probe_epoch_ts=probe_epoch_ts,
            observed_at=None,
        )

    deadline = probe_epoch_ts + timeout_s
    while True:
        observed = float(getattr(state, "last_nonzero_audio_ts", 0.0))
        if observed > probe_epoch_ts:
            return LivenessResult(
                ok=True,
                reason="ok",
                detail="mic delivered a non-zero frame inside the probe window",
                probe_epoch_ts=probe_epoch_ts,
                observed_at=observed,
            )
        if time.monotonic() >= deadline:
            return LivenessResult(
                ok=False,
                reason="samples_all_zero",
                detail=(
                    f"Mic capture is running on {_fmt_node_for_human(mic_node)} "
                    "but every sample in the last "
                    f"{timeout_s:.1f}s was zero. Check the device cable, "
                    "gain, and hardware mute."
                ),
                probe_epoch_ts=probe_epoch_ts,
                observed_at=None,
            )
        await asyncio.sleep(_PROBE_POLL_S)
