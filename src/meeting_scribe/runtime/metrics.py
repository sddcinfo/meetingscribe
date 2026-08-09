"""Per-meeting metrics + the TTS health evaluator background loop.

Two pieces:

* ``Metrics`` - server-wide counters and rolling-window latency
  histograms. Reset per meeting via ``Metrics.reset()`` (called from
  ``/api/meeting/start`` so a fresh meeting starts at zero). The class
  inspects ``state.tts_*`` for queue depth / in-flight counts and the
  pipeline-level config constants (``state.TTS_*``) for
  ``queue_maxsize`` / ``workers_total`` / ``container_concurrency``.

* ``tts_health_evaluator`` - long-lived background loop that runs at
  500 ms cadence and mutates ``state.metrics.tts_health_state`` with
  hysteresis between ``healthy`` / ``degraded`` / ``stalled``.

Pulled out of ``server.py`` once the TTS pipeline runtime handles
moved into ``runtime.state`` - both modules now read from a single
canonical state surface, which is the precondition for this
extraction.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque

from meeting_scribe.runtime import state
from meeting_scribe.server_support.crash_tracking import _sanitised_crash_state
from meeting_scribe.server_support.metrics_helpers import (
    _percentile,
    _percentile_dict,
)

logger = logging.getLogger(__name__)


# ── Real-time metrics ──────────────────────────────────────────


class Metrics:
    """Server-wide performance metrics, reset per meeting."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.meeting_start: float = 0.0
        self.audio_chunks: int = 0
        self.audio_seconds: float = 0.0
        self.asr_events: int = 0
        self.asr_partials: int = 0
        self.asr_finals: int = 0
        self.asr_finals_filler_dropped: int = 0
        self.asr_finals_deduped: int = 0
        self.translations_submitted: int = 0
        self.translations_completed: int = 0
        self.translations_failed: int = 0
        # Retryable failures the replay supervisor re-drove to DONE after the
        # backend recovered; exhausted = dead-lettered past MAX_REPLAY_ATTEMPTS.
        self.translations_replayed: int = 0
        self.translations_replay_exhausted: int = 0
        self.translation_total_ms: float = 0.0
        self.last_asr_event_time: float = 0.0
        self.translate_warmup_ms: float = 0.0
        self.asr_load_ms: float = 0.0
        self.asr_warmup_ms: float = 0.0
        self.tts_warmup_ms: float = 0.0

        # ── TTS counters ────────────────────────────────────────
        self.tts_submitted: int = 0
        self.tts_delivered: int = 0
        self.tts_dropped_filler: int = 0
        self.tts_dropped_stale_producer: int = 0
        self.tts_dropped_stale_worker: int = 0
        self.tts_dropped_pre_synth: int = 0
        self.tts_dropped_post_synth: int = 0
        self.tts_dropped_queue_full: int = 0
        self.tts_dropped_missing_origin: int = 0
        self.tts_dropped_translator_meta: int = 0
        self.tts_dropped_recovery_flush: int = 0
        self.local_tts_echo_suppressed_chunks: int = 0
        # Soft input-mute: count of audio chunks dropped at the input
        # boundary while ``state.mic_input_muted`` was True. Surfaces in
        # /api/status so an operator can prove the privacy pause held.
        self.mic_muted_chunks_dropped: int = 0
        self.tts_synth_timeouts: int = 0
        self.last_delivery_at: float = 0.0
        self.tts_synth_ms_p95: float | None = None

        # ── TTS latency histograms (256-sample rolling windows) ─
        self.tts_synth_ms: deque[float] = deque(maxlen=256)
        self.upstream_lag_ms: deque[float] = deque(maxlen=256)
        self.tts_post_translation_lag_ms: deque[float] = deque(maxlen=256)
        self.end_to_end_lag_ms: deque[float] = deque(maxlen=256)

        # ── Listener transport metrics (per send_bytes) [P1-5-i2] ─
        self.listener_send_ms: deque[float] = deque(maxlen=256)
        self.listener_deliveries: int = 0
        self.listener_send_failed: int = 0
        self.listener_removed_on_send_error: int = 0

        # ── Event-loop lag monitor ──────────────────────────────
        self.loop_lag_ms: deque[float] = deque(maxlen=256)

        # ── TTS health state (mutated by tts_health_evaluator) ─
        self.tts_health_state: str = "healthy"
        self.tts_health_since: float = 0.0

        # ── ASR health state (mutated by asr_health_evaluator) ─────
        # Surfaces a dead or recovering ASR backend to the operator.
        # The 2026-06-17 incident: the ASR pod crashed mid-meeting, the
        # backend went silent, and nothing told the operator for 14
        # minutes. "stalled" = ASR is down or producing nothing while
        # speech is live; "degraded" = recovering/replaying or a recent
        # watchdog fire.
        self.asr_health_state: str = "healthy"
        self.asr_health_since: float = 0.0

        # ── Backend RTT histograms [W5 - reliability dashboard] ────
        # Per-request round-trip time (request build → response received)
        # for each model backend. Distinct from `tts_synth_ms` (TTS-only,
        # end-to-end audio latency) and `end_to_end_lag_ms` (live-path
        # listener latency). These RTT histograms drive (a) the W4
        # adaptive-timeout logic for synthetic probes, and (b) the W5
        # dashboard tile "ASR RTT p95".
        self.asr_request_rtt_ms: deque[float] = deque(maxlen=256)
        self.translate_request_rtt_ms: deque[float] = deque(maxlen=256)
        self.diarize_request_rtt_ms: deque[float] = deque(maxlen=256)

        # ── Watchdog fire counters [W5 - every fire, plus escalations] ──
        # `watchdog_fires_total` is incremented on EVERY ASR watchdog
        # fire (W6b will wire the increment in `backends/asr_vllm.py`).
        # `_watchdog_fire_timestamps` powers the per-minute rate tile.
        # `watchdog_escalations_total` separately counts the >=3
        # consecutive-fires transition into RECOVERY_PENDING (W6b).
        self.watchdog_fires_total: int = 0
        self._watchdog_fire_timestamps: deque[float] = deque(maxlen=256)
        self.watchdog_escalations_total: int = 0

        # ── ASR final-event metrics [W5 - final-latency tile] ──────
        # `utterance_end_to_final_ms` samples the latency from the last
        # audio chunk of an utterance to the moment the ASR final
        # transcript is emitted. `last_final_ts` powers the
        # "Time Since Final" staleness tile.
        self.utterance_end_to_final_ms: deque[float] = deque(maxlen=256)
        self.last_final_ts: float = 0.0

    @property
    def elapsed_seconds(self) -> float:
        if self.meeting_start == 0:
            return 0.0
        return time.monotonic() - self.meeting_start

    @property
    def asr_events_per_second(self) -> float:
        elapsed = self.elapsed_seconds
        return self.asr_events / elapsed if elapsed > 0 else 0.0

    @property
    def avg_translation_ms(self) -> float:
        if self.translations_completed == 0:
            return 0.0
        return self.translation_total_ms / self.translations_completed

    def to_dict(self) -> dict:
        tts_block = {
            "queue_depth": state.tts_queue.qsize() if state.tts_queue else 0,
            "queue_maxsize": state.TTS_QUEUE_MAXSIZE,
            "workers_busy": state.tts_in_flight,
            "workers_total": state.TTS_WORKER_COUNT,
            "container_concurrency": state.TTS_CONTAINER_MAX_CONCURRENCY,
            "submitted": self.tts_submitted,
            "delivered": self.tts_delivered,
            "drops": {
                "filler": self.tts_dropped_filler,
                "stale_producer": self.tts_dropped_stale_producer,
                "stale_worker": self.tts_dropped_stale_worker,
                "pre_synth": self.tts_dropped_pre_synth,
                "post_synth": self.tts_dropped_post_synth,
                "queue_full": self.tts_dropped_queue_full,
                "missing_origin": self.tts_dropped_missing_origin,
                "translator_meta": self.tts_dropped_translator_meta,
                "recovery_flush": self.tts_dropped_recovery_flush,
            },
            "timeouts": self.tts_synth_timeouts,
            "local_echo_suppressed_chunks": self.local_tts_echo_suppressed_chunks,
            "synth_ms": _percentile_dict(self.tts_synth_ms),
            "upstream_lag_ms": _percentile_dict(self.upstream_lag_ms),
            "tts_post_translation_lag_ms": _percentile_dict(self.tts_post_translation_lag_ms),
            "end_to_end_lag_ms": _percentile_dict(self.end_to_end_lag_ms),
            "oldest_inflight_age_ms": (
                int((time.monotonic() - min(state.tts_inflight_started.values())) * 1000)
                if state.tts_inflight_started
                else 0
            ),
            "last_delivery_age_ms": (
                int((time.monotonic() - self.last_delivery_at) * 1000)
                if self.last_delivery_at
                else None
            ),
            "health": self.tts_health_state,
            "health_since": round(self.tts_health_since, 2),
        }
        listener_block = {
            "connected": len(state._audio_out_clients),
            "deliveries": self.listener_deliveries,
            "send_failed": self.listener_send_failed,
            "removed_on_send_error": self.listener_removed_on_send_error,
            "send_ms": _percentile_dict(self.listener_send_ms),
        }
        # ── W5 - derived reliability fields ───────────────────────
        now = time.monotonic()
        # Watchdog fires per minute: count timestamps within the last 60s
        # (the deque is bounded at 256, so this is at most a 256-element
        # filter - cheap).
        watchdog_fires_per_min = sum(1 for ts in self._watchdog_fire_timestamps if now - ts < 60.0)
        # Time since the most recent ASR final, in seconds. None if no
        # final has been emitted yet (fresh meeting / boot).
        time_since_last_final_s: float | None = None
        if self.last_final_ts > 0:
            time_since_last_final_s = round(now - self.last_final_ts, 1)

        return {
            "elapsed_s": round(self.elapsed_seconds, 1),
            "audio_chunks": self.audio_chunks,
            "audio_s": round(self.audio_seconds, 1),
            "asr_events": self.asr_events,
            "asr_partials": self.asr_partials,
            "asr_finals": self.asr_finals,
            "asr_eps": round(self.asr_events_per_second, 1),
            "translations_submitted": self.translations_submitted,
            "translations_completed": self.translations_completed,
            "translations_failed": self.translations_failed,
            "translations_replayed": self.translations_replayed,
            "translations_replay_exhausted": self.translations_replay_exhausted,
            "avg_translation_ms": round(self.avg_translation_ms),
            "translate_warmup_ms": round(self.translate_warmup_ms),
            "asr_load_ms": round(self.asr_load_ms),
            "asr_warmup_ms": round(self.asr_warmup_ms),
            "tts_warmup_ms": round(self.tts_warmup_ms),
            "tts": tts_block,
            "listener": listener_block,
            "loop_lag_ms": _percentile_dict(self.loop_lag_ms),
            "asr_request_rtt_ms": _percentile_dict(self.asr_request_rtt_ms),
            "translate_request_rtt_ms": _percentile_dict(self.translate_request_rtt_ms),
            "diarize_request_rtt_ms": _percentile_dict(self.diarize_request_rtt_ms),
            "utterance_end_to_final_ms": _percentile_dict(self.utterance_end_to_final_ms),
            "watchdog_fires_total": self.watchdog_fires_total,
            "watchdog_fires_per_min": watchdog_fires_per_min,
            "watchdog_escalations_total": self.watchdog_escalations_total,
            "time_since_last_final_s": time_since_last_final_s,
            "asr_health": self.asr_health_state,
            "asr_health_since": round(self.asr_health_since, 2),
            "crash": _sanitised_crash_state(),
        }


# ── Health hysteresis (shared by the TTS and ASR evaluators) ──────

_HEALTH_SEVERITY = {"healthy": 0, "degraded": 1, "stalled": 2}
_HEALTH_BY_SEVERITY = {0: "healthy", 1: "degraded", 2: "stalled"}


def _next_health_state(
    *,
    current_state: str,
    stall_condition: bool,
    degraded_condition: bool,
    now: float,
    candidate_severity: int | None,
    candidate_since: float | None,
    stall_dwell_s: float,
    degraded_dwell_s: float,
    recover_dwell_s: float,
) -> tuple[str | None, int | None, float | None]:
    """Decide the next health state to commit, with symmetric hysteresis.

    A latency hovering right around a threshold flips the raw severity
    every tick. Gating only the worsening direction (the original
    behaviour) let a single good sample undo an accumulated bad run, so
    the badge flapped in lockstep with the jitter. Worsening (the raw
    condition is more severe than the committed state) keeps the
    original fast dwell, so a genuinely failing pipeline still reaches
    ``stalled`` promptly. Improving (raw is less severe than committed)
    must hold for ``recover_dwell_s`` - wider than either worsening dwell
    - before the badge demotes, so one good sample can't cancel a real
    problem.

    Returns ``(state_to_commit, next_candidate_severity,
    next_candidate_since)``. ``state_to_commit`` is ``None`` when nothing
    should be committed this tick; the caller always stores the returned
    candidate pair back into its module globals, committed or not.
    """
    raw = 2 if stall_condition else (1 if degraded_condition else 0)
    current = _HEALTH_SEVERITY[current_state]

    if raw == current:
        return None, None, None

    if candidate_severity != raw:
        candidate_severity, candidate_since = raw, now

    if raw == 2:
        dwell = stall_dwell_s
    elif raw > current:
        dwell = degraded_dwell_s
    else:
        dwell = recover_dwell_s

    if candidate_since is not None and now - candidate_since >= dwell:
        return _HEALTH_BY_SEVERITY[raw], None, None
    return None, candidate_severity, candidate_since


# ── TTS health evaluator ──────────────────────────────────────────

_TTS_NO_PROGRESS_STALL_S = 8.0
_TTS_STALL_DWELL_S = 3.0
_TTS_DEGRADED_DWELL_S = 1.5
# Recovery (stalled/degraded → healthy) dwells longer than either
# worsening dwell above, so an end-to-end latency oscillating around a
# threshold settles into one state instead of flapping the badge.
_TTS_RECOVER_DWELL_S = 5.0

# Hysteresis candidate - module-level so a server restart (which
# re-imports this module) starts from a clean slate but a transient
# flap can finish dwelling within the lifetime of a single process.
_tts_health_candidate_severity: int | None = None
_tts_health_candidate_since: float | None = None


def _commit_tts_health(new_state: str, now: float) -> None:
    if new_state != state.metrics.tts_health_state:
        logger.warning("TTS health: %s → %s", state.metrics.tts_health_state, new_state)
        state.metrics.tts_health_state = new_state
        state.metrics.tts_health_since = now


async def tts_health_evaluator() -> None:
    """Background state machine for TTS health [P1-3-i2 + P1-4-i2].

    Runs every 500 ms and mutates ``state.metrics.tts_health_state``.
    Delegates the dwell/hysteresis decision to ``_next_health_state``
    (shared with the ASR evaluator) so worsening and recovery are gated
    symmetrically (the "committed since" timestamp is NOT used for
    dwell). Reads progress-based signals (last_delivery_at,
    state.tts_inflight_started) as well as percentile and saturation
    signals so a no-progress hang is caught even when percentiles
    stop moving.
    """
    global _tts_health_candidate_severity, _tts_health_candidate_since
    while True:
        try:
            await asyncio.sleep(0.5)
            now = time.monotonic()

            qsize = state.tts_queue.qsize() if state.tts_queue else 0
            in_flight = state.tts_in_flight
            queue_saturated = (
                in_flight >= state.TTS_CONTAINER_MAX_CONCURRENCY
                and qsize >= state.TTS_QUEUE_MAXSIZE
            )

            e2e_p95 = _percentile(sorted(state.metrics.end_to_end_lag_ms), 0.95)

            no_progress_stall = (
                in_flight > 0
                and state.metrics.last_delivery_at > 0
                and (now - state.metrics.last_delivery_at) > _TTS_NO_PROGRESS_STALL_S
            )
            oldest_inflight_age = 0.0
            if state.tts_inflight_started:
                oldest_inflight_age = now - min(state.tts_inflight_started.values())
            expected = max(
                state.TTS_EXPECTED_SYNTH_DEFAULT_S,
                (state.metrics.tts_synth_ms_p95 or 0) / 1000.0,
            )
            stuck_request = oldest_inflight_age > (expected + 2.0)

            backend_degraded = bool(
                state.tts_backend and getattr(state.tts_backend, "degraded", False)
            )

            stall_condition = (
                backend_degraded or no_progress_stall or (e2e_p95 is not None and e2e_p95 > 6000)
            )
            degraded_condition = (
                queue_saturated or stuck_request or (e2e_p95 is not None and e2e_p95 > 3500)
            )

            new_state, _tts_health_candidate_severity, _tts_health_candidate_since = (
                _next_health_state(
                    current_state=state.metrics.tts_health_state,
                    stall_condition=stall_condition,
                    degraded_condition=degraded_condition,
                    now=now,
                    candidate_severity=_tts_health_candidate_severity,
                    candidate_since=_tts_health_candidate_since,
                    stall_dwell_s=_TTS_STALL_DWELL_S,
                    degraded_dwell_s=_TTS_DEGRADED_DWELL_S,
                    recover_dwell_s=_TTS_RECOVER_DWELL_S,
                )
            )
            if new_state is not None:
                _commit_tts_health(new_state, now)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.exception("TTS health evaluator crashed: %s", e)


# ── ASR health evaluator ──────────────────────────────────────────

# "ASR down" (red badge) is driven by the ASR recovery state machine, not mic
# energy. A genuine failure now enters RECOVERY_PENDING (a terminal submit
# failure or a watchdog escalation); only a SUSTAINED pending past this grace
# (the supervisor cannot clear it quickly, i.e. a real outage) turns the badge
# red. A self-healing recovery that replays within the grace reads as
# "recovering" (amber), never "down". The old mic-RMS "no final while speaking"
# heuristic was removed: RMS proxied for speech and false-alarmed on room tone
# during silence (2026-07-17).
_ASR_RECOVERY_PENDING_GRACE_S = 20.0
_ASR_WATCHDOG_RECENT_S = 30.0
_ASR_STALL_DWELL_S = 3.0
_ASR_DEGRADED_DWELL_S = 1.5
# Same anti-flap rationale as the TTS pair above: recovery needs a
# longer sustained-good dwell than either worsening entry, or a
# borderline signal (e.g. a watchdog fire rate hugging the threshold)
# flaps the badge.
_ASR_RECOVER_DWELL_S = 5.0

# Hysteresis candidate, same rationale as the TTS pair.
_asr_health_candidate_severity: int | None = None
_asr_health_candidate_since: float | None = None
# Monotonic time the backend was first observed in RECOVERY_PENDING this episode
# (0.0 = not pending). Maintained by the evaluator loop; the red badge requires
# it sustained past _ASR_RECOVERY_PENDING_GRACE_S.
_asr_recovery_pending_since: float = 0.0


def _commit_asr_health(new_state: str, now: float) -> None:
    if new_state != state.metrics.asr_health_state:
        logger.warning("ASR health: %s → %s", state.metrics.asr_health_state, new_state)
        state.metrics.asr_health_state = new_state
        state.metrics.asr_health_since = now


def _asr_health_conditions(now: float, recovery_pending_since: float = 0.0) -> tuple[bool, bool]:
    """Pure evaluation of ``(stall, degraded)`` for ASR health, driven by the ASR
    recovery state machine rather than raw mic energy.

    A genuine ASR failure now enters the recovery FSM: a terminal submit failure
    routes into ``RECOVERY_PENDING`` and a hang trips the watchdog into it, so the
    FSM is the truthful signal. ``stall`` (red "ASR down") requires the backend to
    stay in ``RECOVERY_PENDING`` past ``_ASR_RECOVERY_PENDING_GRACE_S`` (a real
    outage the supervisor cannot clear quickly); a self-healing recovery that
    replays within the grace shows only ``degraded`` (amber "recovering").
    ``degraded``: mid-recovery (``RECOVERY_PENDING``/``REPLAYING``) or a watchdog
    fire within ``_ASR_WATCHDOG_RECENT_S``. Deliberately does NOT use mic RMS /
    "no final while speaking": RMS energy proxied for speech and false-alarmed on
    room tone during silence. ``recovery_pending_since`` is the loop-tracked start
    of the current pending episode (0.0 when not pending). Kept pure so the unit
    tests can drive it without awaiting the loop; all reads are guarded.
    """
    recovery_state = getattr(state.asr_backend, "_recovery_state", "NORMAL")

    fire_timestamps = getattr(state.metrics, "_watchdog_fire_timestamps", ())
    recent_watchdog_fire = any(now - ts < _ASR_WATCHDOG_RECENT_S for ts in fire_timestamps)

    pending_sustained = (
        recovery_state == "RECOVERY_PENDING"
        and recovery_pending_since > 0
        and (now - recovery_pending_since) > _ASR_RECOVERY_PENDING_GRACE_S
    )
    stall = pending_sustained
    degraded = recovery_state in ("RECOVERY_PENDING", "REPLAYING") or recent_watchdog_fire
    return stall, degraded


async def asr_health_evaluator() -> None:
    """Background state machine for ASR health.

    Mirrors ``tts_health_evaluator``: runs every 500 ms, mutates
    ``state.metrics.asr_health_state`` via the same shared
    ``_next_health_state`` hysteresis so a brief blip does not flip the
    operator badge, and a latency hovering on a threshold settles
    instead of flapping. Exists because a crashed ASR backend used to
    go silent with no operator signal (the 2026-06-17 incident); the
    badge now turns red within the dwell window while the recovery
    supervisor restarts the backend.
    """
    global _asr_health_candidate_severity, _asr_health_candidate_since, _asr_recovery_pending_since
    while True:
        try:
            await asyncio.sleep(0.5)
            now = time.monotonic()
            # Track how long the backend has been RECOVERY_PENDING this episode so
            # a self-healing recovery reads as amber, not a red "ASR down".
            recovery_state = getattr(state.asr_backend, "_recovery_state", "NORMAL")
            if recovery_state == "RECOVERY_PENDING":
                if _asr_recovery_pending_since == 0.0:
                    _asr_recovery_pending_since = now
            else:
                _asr_recovery_pending_since = 0.0
            stall_condition, degraded_condition = _asr_health_conditions(
                now, _asr_recovery_pending_since
            )

            new_state, _asr_health_candidate_severity, _asr_health_candidate_since = (
                _next_health_state(
                    current_state=state.metrics.asr_health_state,
                    stall_condition=stall_condition,
                    degraded_condition=degraded_condition,
                    now=now,
                    candidate_severity=_asr_health_candidate_severity,
                    candidate_since=_asr_health_candidate_since,
                    stall_dwell_s=_ASR_STALL_DWELL_S,
                    degraded_dwell_s=_ASR_DEGRADED_DWELL_S,
                    recover_dwell_s=_ASR_RECOVER_DWELL_S,
                )
            )
            if new_state is not None:
                _commit_asr_health(new_state, now)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.exception("ASR health evaluator crashed: %s", e)
