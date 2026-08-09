"""FastAPI lifespan - boots backends + background tasks for the whole process.

Single entry point ``lifespan`` (an ``asynccontextmanager`` consumed
by ``FastAPI(..., lifespan=lifespan)``). On startup, in order:

  1. Construct ``state.config`` / ``state.storage`` / ``state.resampler``
     and recover any interrupted meeting.
  2. Wire diagnostics sinks (ring buffer + rotating server.log).
  3. Validate + persist the regulatory domain.
  4. Auto-bring-up the WiFi AP if the persisted ``wifi_mode != "off"``.
  5. Run all backend init helpers concurrently
     (``runtime.init.init_asr/init_tts/init_diarization``,
     translation + queue, name extractor, furigana).
  6. Install crash hooks; spawn the retry loop, loop-lag monitor, TTS
     health evaluator, and silence watchdog.
  7. Dev-mode auto-resume of a recently-interrupted meeting.
  8. Slide translation worker (if LibreOffice is available).
  9. Post-ready bookkeeping (preflight) + systemd READY notification.
 10. Tmux orphan-client cleanup + terminal ticket store sweep task.

On shutdown: cancel background tasks, stop every backend handle, and
close all active terminal PTYs.

Pulled out of ``server.py`` once every dependency was on a stable
extracted surface.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI

from meeting_scribe import diagnostics as _diag
from meeting_scribe import paths
from meeting_scribe.audio.resample import Resampler
from meeting_scribe.config import ServerConfig
from meeting_scribe.runtime import state
from meeting_scribe.runtime.net import _notify_systemd
from meeting_scribe.server_support.active_meeting import _get_interrupted_meeting
from meeting_scribe.server_support.broadcast import _broadcast_json
from meeting_scribe.server_support.crash_tracking import _install_crash_hooks
from meeting_scribe.server_support.regdomain import (
    _current_regdomain,
    _ensure_regdomain,
    _ensure_regdomain_persistent,
)
from meeting_scribe.server_support.settings_store import (
    _effective_regdomain,
)
from meeting_scribe.storage import MeetingStorage

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    # Pin HF_HOME (iff unset) to the canonical cache so host-side huggingface_hub
    # lands in the same dir the k3s pods mount - no split-brain double-download.
    paths.ensure_hf_home_env()
    state.config = ServerConfig.from_env()

    # Relocate any legacy in-repo DATA (meetings/diagnostics) onto the durable
    # root and stamp it BEFORE storage opens the tree. No-op on R1/dev or an
    # unprovisioned durable root (see storage_migration.run_startup_self_heal).
    from meeting_scribe.server_support import storage_migration

    storage_migration.run_startup_self_heal()
    # Project the persisted runtime-config diarization truth onto the live
    # config BEFORE any boot wiring captures state.config.diarize_* (notably the
    # GPU-abort registration below). The web Settings toggle is authoritative
    # and persists to runtime-config.json; without this projection a toggle
    # would not survive a restart until the next SIGHUP.
    from meeting_scribe.runtime import init as _init

    _init.project_diarize_runtime_config(state.config)
    state.storage = MeetingStorage(state.config)
    state.resampler = Resampler()

    # Privacy Mode: clear any ephemeral-meeting scratch tree left behind by a
    # crash mid-meeting, so no transient meeting-derived files survive a
    # restart. The durable meetings tree is untouched.
    from meeting_scribe.runtime.ephemeral import wipe_all_scratch

    wipe_all_scratch()

    # Clear any lens preview frames a crashed prior sidecar left in the
    # memory-backed runtime dir, so a fresh boot never serves a stale frame.
    from sovereignsight_hub import lens_store

    lens_store.wipe_root(lens_store.runtime_root())

    # Allocate the per-process identity stamped into Phase B progress
    # sidecars. The boot sweep below rewrites any sidecar from a
    # different session_uuid (i.e. a crashed prior process) as a
    # failure-terminal "interrupted" so the API never serves ambiguous
    # in-flight state from a process that no longer exists.
    import uuid as _uuid

    state.session_uuid = _uuid.uuid4().hex

    _recover_result = state.storage.recover_interrupted()
    _orphan_phase_b = state.storage.sweep_orphan_phase_b_sidecars(state.session_uuid)
    if _orphan_phase_b:
        logger.info(
            "phase_b: marked %d orphan sidecar(s) as interrupted at boot: %s",
            len(_orphan_phase_b),
            ", ".join(_orphan_phase_b),
        )
    state.storage.cleanup_retention()

    # Wire the GPU lease's per-backend abort URL builders so Phase B's
    # preempt path can hit /abort/{request_id} on the right service.
    # These are best-effort - backends that don't yet expose /abort
    # return 404/500 and the lease records `_phase_b_backend_dirty`
    # so the operator knows GPU contention is possible.
    try:
        from meeting_scribe.backends.protocol import abort_url
        from meeting_scribe.runtime.gpu_lease import gpu_lease

        _lease = gpu_lease()
        _lease.register_backend(
            "asr",
            lambda rid: abort_url(state.config.asr_vllm_url, rid),
        )
        _lease.register_backend(
            "translate",
            lambda rid: abort_url(state.config.translate_vllm_url, rid),
        )
        _lease.register_backend(
            "diarize",
            lambda rid: abort_url(state.config.diarize_url, rid),
        )
        _lease.register_backend(
            "summary",
            lambda rid: abort_url(state.config.translate_vllm_url, rid),
        )
    except Exception:
        logger.exception("gpu_lease backend registration failed")

    # WARP autoconnect-drift watchdog (NetworkManager modify). Only meaningful
    # on a host that owns the AP/WAN; a headless linux-server has no NM WARP to
    # tend, so skip it rather than fire doomed nmcli calls into the journal.
    from meeting_scribe.host_profile import Cap, get_host_profile

    if get_host_profile().has(Cap.WIFI_AP) and get_host_profile().has(Cap.NETWORKMANAGER):

        async def _wgcf_watchdog() -> None:
            from meeting_scribe.net_daemon.reconciler import wgcf_watchdog_once

            await wgcf_watchdog_once()

        asyncio.create_task(_wgcf_watchdog(), name="wgcf-autoconnect-watchdog")

    # Resume Phase B for any meetings caught mid-finalize on the prior
    # crash, and sweep leftover finalize artifacts on COMPLETE meetings.
    # Spawned as a fire-and-forget task so the server starts fast even
    # with a backlog of pending finalizes.
    if _recover_result.finalizing_ids or _recover_result.cleanup_ids:
        from meeting_scribe.runtime.finalize_recovery import replay_pending_finalize

        asyncio.create_task(
            replay_pending_finalize(
                _recover_result.finalizing_ids,
                _recover_result.cleanup_ids,
            ),
            name="finalize-recovery",
        )

    # Wire diagnostics sinks (ring buffer + rotating server.log) so
    # the web Diagnostics view can show issues + tail logs without a
    # terminal.
    _diag.setup_diagnostics_logging(state.config.meetings_dir.parent)

    # Sidecar opt-out (dev only). When ``SCRIBE_DEV_NO_DEVICE_TOUCH=1``
    # is set, skip every block below that mutates shared hardware state -
    # the regulatory domain, the WiFi AP, BT card profile, and the
    # PipeWire mic capture. A dev instance running alongside production
    # needs this so the two processes don't fight over the radio / mic;
    # production keeps owning those, and the dev sidecar serves UI only.
    # Production never sets the var.
    #
    # NOTE: this flag is read BEFORE the regdomain block - the regdomain
    # reconcile (`sudo iw reg set JP` + a `/etc/modprobe.d` write via
    # sudo tee) is itself a shared-hardware mutation, and two instances
    # racing on it at boot is exactly the class of conflict this flag
    # exists to prevent. (Was previously read after the regdomain block,
    # leaving that one path un-gated.)
    # Device-touch is fenced by the dev flag OR by host capability: a host
    # with no WiFi AP (headless linux-server, macOS) must never run regdomain /
    # AP-reconcile / captive setup, which only spam the journal there. The
    # per-block gates below use has_wifi_ap / has_pipewire / has_bluez / has_mdns
    # via the same _no_device_touch short-circuit.
    _profile = get_host_profile()
    _no_device_touch = os.environ.get("SCRIBE_DEV_NO_DEVICE_TOUCH") == "1" or not _profile.has(
        Cap.WIFI_AP
    )
    if _no_device_touch:
        logger.info(
            "device-touch fenced (dev flag or no-WiFi-AP profile %s): skipping "
            "regdomain/WiFi/captive boot reconciliation",
            _profile.name,
        )

    # Regulatory domain must be JP before any WiFi AP work happens.
    # We enforce + verify at startup so a cold boot doesn't produce an
    # AP that phones can't connect to (country 00 caps 5 GHz TX power).
    # We ALSO install the persistent modprobe file so cfg80211 starts
    # in JP on the next reboot without any runtime sudo.
    if not _no_device_touch:
        try:
            loop = asyncio.get_event_loop()
            persistent_ok = await loop.run_in_executor(None, _ensure_regdomain_persistent)
            if not persistent_ok:
                logger.warning(
                    "could not install persistent /etc/modprobe.d/cfg80211-jp.conf - "
                    "regdomain will still be set at runtime but may revert on reboot",
                )
            runtime_ok = await loop.run_in_executor(None, _ensure_regdomain)
            target_regdomain = _effective_regdomain()
            if runtime_ok:
                logger.info(
                    "regulatory domain validated at startup: country=%s",
                    target_regdomain,
                )
            else:
                logger.error(
                    "STARTUP CHECK FAILED: regulatory domain is %r (expected %s) - "
                    "WiFi hotspot will not work until this is fixed. Try: "
                    "sudo iw reg set %s && sudo modprobe -r cfg80211 && sudo modprobe cfg80211",
                    _current_regdomain(),
                    target_regdomain,
                    target_regdomain,
                )
        except Exception as exc:
            logger.error("regdomain startup check raised: %s", exc)

    # Boot WiFi reconciliation: delegated to
    # ``net_daemon.reconciler.boot_reconcile()``. The same function is
    # called by ``meeting-scribe-net.service`` at its own startup, so
    # whichever fires first wins; the second hits the idempotent
    # fast-paths in ``_bring_up_ap`` and is a no-op. When the daemon
    # isn't installed (dev sidecar, fresh install pre-net-service),
    # this is the ONLY caller - same behaviour as before the split.
    # Sidecar mode skips this block entirely.
    if not _no_device_touch:
        try:
            from meeting_scribe.net_daemon.reconciler import boot_reconcile

            await boot_reconcile()
        except Exception as exc:
            logger.error("WiFi auto-bring-up failed: %s", exc)

    # Backend init helpers + the post-startup retry loop live in
    # ``meeting_scribe.runtime.init``. The staged warmup that consumes the
    # translate/TTS bring-up helpers lives in ``runtime.warmup``.
    from meeting_scribe.runtime import init as _init

    async def _init_name_extractor():
        if (
            state.config.name_extraction_backend not in ("llm", "auto")
            or state.config.translate_backend != "vllm"
        ):
            return
        try:
            from meeting_scribe.speaker.name_llm import LLMNameExtractor

            extractor = LLMNameExtractor(base_url=state.config.translate_vllm_url)
            await extractor.start()
            if extractor.available:
                state.name_extractor = extractor
        except Exception as e:
            logger.info("LLM name extraction disabled: %s", e)

    async def _init_furigana():
        """Start the furigana backend. pykakasi is a hard dep - if it
        fails to load we raise so lifespan aborts and the operator
        sees the problem immediately instead of discovering mid-meeting
        that Japanese segments have no ruby text."""
        from meeting_scribe.backends.furigana import FuriganaBackend

        state.furigana_backend = FuriganaBackend()
        await state.furigana_backend.start()
        logger.info("Furigana backend ready")

    from meeting_scribe.languages import parse_languages

    default_pair = parse_languages(state.config.default_language_pair)

    # Auth-plane-first boot. The backends (ASR/TTS/translate/diarize) take
    # minutes to warm, but the AUTH + management plane (routes, admin signer,
    # AP, captive) does not need them. Warm the backends in the BACKGROUND so
    # the lifespan reaches ``yield`` (and systemd READY) in seconds and the
    # server serves /auth + /api/admin/authorize + /api/auth/guest-pin
    # immediately while models load. The ``init_*`` helpers are idempotent
    # (no-op once the backend is set) and ``retry_failed_backends`` sleeps
    # before acting, so the monitors/retry started below are safe to launch
    # before warmup completes.
    async def _warm_backends() -> None:
        # Staged warmup (ASR first, translate + enrichment next, TTS last and
        # only when desired) lives in runtime.warmup so the ordering is
        # unit-testable. Each stage is internally guarded, so this call never
        # raises; the retry loop heals whatever did not come up.
        from meeting_scribe.runtime.warmup import warm_backends_staged

        await warm_backends_staged(default_pair, _init_name_extractor, _init_furigana)
        # The boot audio reconcile below runs before warmup (auth-first), so the
        # local-sink TTS listener / server mic may have no-op'd without a live
        # backend. Re-reconcile now that the backends exist.
        if not _no_device_touch:
            try:
                from meeting_scribe.audio.audio_routing import (
                    reconcile_audio_routing as _rar_post,
                )

                await _rar_post()
            except Exception:
                logger.exception("post-warmup audio re-reconcile failed (non-fatal)")
        _notify_systemd("STATUS=backends ready")

    _warmup_task = asyncio.create_task(_warm_backends(), name="backend-warmup")
    _notify_systemd("STATUS=auth plane up, backends warming")

    _install_crash_hooks()

    _retry_task = asyncio.create_task(
        _init.retry_failed_backends(default_pair),
        name="retry-failed-backends",
    )

    # Phase 2: event-loop lag monitor + TTS health evaluator run for
    # the whole process lifetime (not just until backends are ready).
    # The lag monitor + silence watchdog live in
    # ``runtime.health_monitors`` and the TTS health evaluator in
    # ``runtime.metrics``.
    from meeting_scribe.runtime import health_monitors as _health_monitors
    from meeting_scribe.runtime import metrics as _metrics

    _loop_lag_task = asyncio.create_task(
        _health_monitors.loop_lag_monitor(), name="loop-lag-monitor"
    )
    _health_eval_task = asyncio.create_task(
        _metrics.tts_health_evaluator(), name="tts-health-evaluator"
    )
    _asr_health_eval_task = asyncio.create_task(
        _metrics.asr_health_evaluator(), name="asr-health-evaluator"
    )
    _silence_watchdog_task = asyncio.create_task(
        _health_monitors.silence_watchdog_loop(), name="silence-watchdog"
    )
    # Memory-pressure canary - added 2026-05-01 after the 2026-04-30
    # OOM that killed scribe with no in-process warning. PSI samples
    # surface host swap thrash before the kernel global-OOMs.
    _mem_pressure_task = asyncio.create_task(
        _health_monitors.mem_pressure_monitor(), name="mem-pressure-monitor"
    )
    # Opt-in deep heap walk (SCRIBE_MEMDIAG=1) for in-process leak hunting.
    # No-op unless the env var is set, so it's free to leave wired in.
    _heap_diag_task = asyncio.create_task(
        _health_monitors.heap_diag_monitor(), name="heap-diag-monitor"
    )

    # W6b: ASR recovery supervisor. Awaits backend's
    # `_recovery_requested` event (set by the watchdog escalation
    # at consecutive_fires>=3) and drives the state machine through
    # probe-poll → optional k3s pod restart → replay. See
    # `runtime/recovery_supervisor.py` for the full design.
    from meeting_scribe.runtime.gpu_admission import dev_no_backend_recovery
    from meeting_scribe.runtime.recovery_supervisor import asr_recovery_loop

    # A0d: the ASR recovery supervisor exists to restart the shared vLLM-ASR
    # pod. A dev sidecar must never bounce shared backends, so it is not
    # launched there; dev keeps passive health observation + local client
    # re-init only.
    _asr_recovery_task = None
    if not dev_no_backend_recovery():
        _asr_recovery_task = asyncio.create_task(
            asr_recovery_loop(), name="asr-recovery-supervisor"
        )

    try:
        from meeting_scribe.bt import bt_status_monitor_loop

        _bt_status_monitor_task = asyncio.create_task(
            bt_status_monitor_loop(),
            name="bt-status-monitor",
        )
    except Exception:
        logger.exception("bt status monitor failed to start")
        _bt_status_monitor_task = None

    # A4: replay any pending_translations.jsonl backlogs left by a
    # prior crash / partial finalize. Runs as a background task so the
    # main lifespan completes immediately; the recovery work blocks
    # only itself.
    from meeting_scribe.runtime.translation_recovery import (
        replay_pending_translations,
    )

    _translation_recovery_task = asyncio.create_task(
        replay_pending_translations(), name="translation-recovery"
    )

    # Live replay of FAILED translations: when the translate backend recovers
    # after a mid-meeting outage, re-drive the retryable failures the queue
    # persisted (durable + idempotent, shares the finalize-time replay claim).
    from meeting_scribe.runtime.translation_replay_supervisor import translation_replay_loop

    _translation_replay_task = asyncio.create_task(
        translation_replay_loop(), name="translation-replay-supervisor"
    )

    # Durable, isolated post-stop ASR back-fill: when a meeting was stopped (or
    # the app restarted) while ASR was still down, drain the on-disk obligation
    # once ASR recovers so the stopped transcript never keeps a silent gap. The
    # loop's first action is a disk scan, so a restart mid-obligation resumes.
    from meeting_scribe.runtime.asr_backfill_supervisor import asr_backfill_loop

    _asr_backfill_task = asyncio.create_task(asr_backfill_loop(), name="asr-backfill-supervisor")

    # Audio routing - register the local-sink listener (TTS → local
    # PipeWire sink) and the server-side mic capture (USB / ALSA / BT
    # source → ASR pipeline) according to the operator's persisted
    # selections in ``audio_meeting_*_node`` /
    # ``audio_meeting_mic_active``. Both are no-ops on a freshly
    # provisioned box that hasn't been configured yet. Sidecar mode
    # (SCRIBE_DEV_NO_DEVICE_TOUCH=1) keeps the read-only routing-setting
    # query but skips the three calls inside that mutate hardware state
    # (BT card profile, PipeWire local-sink listener, pw-record mic).
    _local_sink_listeners = []
    _glasses_a2dp_connector_task: asyncio.Task[None] | None = None
    try:
        from meeting_scribe.audio.audio_routing import (
            get_routing_settings as _get_routing_settings,
        )
        from meeting_scribe.audio.audio_routing import (
            reconcile_audio_routing as _reconcile_audio_routing,
        )
        from meeting_scribe.audio.interpretation_buffer import InterpretationBuffer
        from meeting_scribe.audio.local_sink import (
            LocalSinkListener,
            ensure_local_sink_listener_registered,
            should_enable_local_sink,
        )
        from meeting_scribe.server_support import admin_notifications as _admin_notifications
        from meeting_scribe.server_support.settings_store import (
            _effective_interpretation_enabled,
            _effective_interpretation_idle_drain_ms,
            _effective_interpretation_pause_flush_ms,
        )
        from meeting_scribe.server_support.settings_store import (
            _load_settings_override as _routing_settings,
        )

        # Prime the in-memory mirror of persisted admin notifications so
        # any banners that survived the prior process are visible from
        # the first /api/status poll.
        _admin_notifications.load_into_state()

        _routing = _get_routing_settings(_routing_settings())
        if _effective_interpretation_enabled():
            state.interpretation_buffer = InterpretationBuffer(
                pause_flush_ms=_effective_interpretation_pause_flush_ms(),
                idle_drain_ms=_effective_interpretation_idle_drain_ms(),
            )

        if should_enable_local_sink() and not _no_device_touch:
            # If the operator's still using the legacy BT-input toggle
            # (no audio_meeting_mic_node configured yet), reconcile the
            # BT card profile to HFP-mSBC so the BT headset's mic +
            # speaker are both live. Falls through silently when no BT
            # device is connected.
            if not _routing["mic_node"]:
                from meeting_scribe.bt import apply_bt_input_state

                try:
                    bt_reconcile = await apply_bt_input_state(active=True)
                    if bt_reconcile["updated"]:
                        logger.info("bt-input boot reconcile: %s", bt_reconcile["updated"])
                    if bt_reconcile["skipped"]:
                        logger.info("bt-input boot skipped: %s", bt_reconcile["skipped"])
                except Exception:
                    logger.exception("bt-input boot reconciliation failed (non-fatal)")
            ensure_local_sink_listener_registered()
            _local_sink_listeners = [
                c for c in state._audio_out_clients if isinstance(c, LocalSinkListener)
            ]

        # Server-side mic capture takes precedence over the
        # browser-mic WS once started - the ws.audio_input handler
        # drops binary frames while ``state.server_mic_active`` is
        # True. Boot reconciliation matches the persisted selection;
        # the admin /api/admin/audio/route endpoint reapplies
        # mid-process. Sidecar mode skips this so production keeps
        # ownership of the mic.
        #
        # Going through ``reconcile_audio_routing()`` (rather than
        # calling ``reconcile_server_mic`` directly) wires up the
        # Phase-1 auto-rebind: a stale persisted ``mic_node`` will
        # be looked up by its persisted ``stable_id`` against the
        # current PipeWire enumeration and rebound if it resolves to
        # exactly one source. Failure paths (ambiguous / unresolved /
        # capture_failed) set ``state.audio_route_status`` so Phase 5
        # meeting-start preflight can refuse to start meetings on a
        # broken mic.
        if not _no_device_touch:
            # Zero-touch: a reimaged box has no route configured (the
            # first-touch wizard that seeded it was removed). Auto-select
            # the detected USB speakerphone (the Dell SP325) as mic +
            # room speaker. Idempotent + non-destructive - no-ops when a
            # route is already persisted, so it never clobbers an
            # operator's choice. Runs BEFORE reconcile so the freshly
            # seeded route is applied live this same boot.
            try:
                from meeting_scribe.audio.audio_routing import (
                    auto_select_speakerphone_route as _auto_select_speakerphone_route,
                )

                _auto = await _auto_select_speakerphone_route()
                if _auto["applied"]:
                    logger.info(
                        "audio auto-select: %s (mic=%s room=%s)",
                        _auto["reason"],
                        _auto["mic_node"],
                        _auto["room_sink_node"],
                    )
            except Exception:
                logger.exception("audio auto-select failed (non-fatal)")
            try:
                await _reconcile_audio_routing()
            except Exception:
                logger.exception("audio-routing boot reconciliation failed (non-fatal)")

            # Glasses lens display: no meeting is recording at boot, so this
            # always resolves to "stop" - but it also self-heals a unit left
            # running across an unclean restart (e.g. the server crashed
            # mid-meeting). Gated inside the same _no_device_touch block as
            # the routing reconcile above: BlueZ is device-touch, dev never
            # owns it.
            try:
                from meeting_scribe.glasses_display import (
                    ensure_glasses_display_registered,
                )

                await ensure_glasses_display_registered()
            except Exception:
                logger.exception("glasses display boot reconciliation failed (non-fatal)")

            # Always-on A2DP connector: bring a disconnected GO3's audio sink up
            # and keep it up, independent of the meeting lifecycle (a GO3 off at
            # boot or powered on between meetings must still reconnect). NOT
            # meeting-gated by design; its own dev/splat/mac gates keep it a
            # no-op otherwise. Spawned here inside the device-touch fence so the
            # dev sidecar never drives the real device.
            try:
                from meeting_scribe.glasses_display import glasses_audio_connector_loop

                _glasses_a2dp_connector_task = asyncio.create_task(
                    glasses_audio_connector_loop(), name="glasses-a2dp-connector"
                )
            except Exception:
                logger.exception("glasses a2dp connector startup failed (non-fatal)")
    except Exception:
        logger.exception("audio routing boot setup failed")

    logger.info("Meeting Scribe ready on port %d", state.config.port)

    # Interrupted-meeting handling: any recovered meeting from the prior
    # process stays in the meetings list for the operator to manually
    # resume or finalize. The previous dev-mode auto-resume path was
    # removed alongside the rest of the dev_mode plumbing - its only
    # caller was development workflows that no longer exist.
    interrupted = _get_interrupted_meeting()
    if interrupted:
        logger.info(
            "interrupted meeting %s left for manual resume/finalize",
            interrupted,
        )

    # ── Slide translation worker ──────────────────────────────
    try:
        from meeting_scribe.slides.job import SlideJobRunner
        from meeting_scribe.slides.worker import check_worker_available

        worker_ok = await check_worker_available()
        if worker_ok:

            async def _slide_translate_fn(
                text: str,
                source_lang: str,
                target_lang: str,
                system_prompt: str = "",
                max_tokens: int = 128,
            ) -> str | None:
                """Translate slide text via shared vLLM with lower priority.

                Reads ``slide_translate_url`` from runtime-config per
                call so a hot-reload of the translate endpoint flips
                the slide pipeline alongside live translation. Falls
                back to ``translate_vllm_url`` when the runtime knob
                is unset.
                """
                if state.translate_backend is None:
                    return None

                from meeting_scribe import runtime_config as _rc

                client = getattr(state.translate_backend, "_client", None)
                model = getattr(state.translate_backend, "_model", None)
                if client is None or model is None:
                    return None
                base_url = _rc.get("slide_translate_url", state.config.translate_vllm_url)
                try:
                    resp = await client.post(
                        f"{base_url.rstrip('/')}/v1/chat/completions",
                        json={
                            "model": model,
                            "messages": [
                                {"role": "system", "content": system_prompt},
                                {"role": "user", "content": text},
                            ],
                            "temperature": 0.3,
                            "max_tokens": max_tokens,
                            "stream": False,
                            "chat_template_kwargs": {"enable_thinking": False},
                            # Same priority as coding agent (10) -
                            # lower than live transcript (-10) under
                            # vLLM's priority scheduler
                            "priority": 10,
                        },
                    )
                    resp.raise_for_status()
                    return resp.json()["choices"][0]["message"]["content"].strip()
                except Exception as exc:
                    logger.warning("Slide translation failed: %s", exc)
                    return None

            state.slide_job_runner = SlideJobRunner(
                meetings_dir=state.storage._meetings_dir,
                translate_fn=_slide_translate_fn,
                broadcast_fn=_broadcast_json,
            )
            state.slides_enabled = True
            logger.info("Slide translation enabled (worker image found)")
        else:
            logger.info("Slide translation disabled (LibreOffice not found)")
    except Exception as exc:
        logger.warning("Slide translation init failed: %s", exc)

    # Inline post-ready bookkeeping: write `last-good-boot`, clear any
    # stale `BOOT_BLOCKED` marker, and tell systemd we're ready. Doing
    # this in-process (rather than via a separate ExecStartPost hook)
    # guarantees we only record "boot is healthy" *after* every backend
    # has actually initialised, because if the lifespan coroutine
    # hadn't run to this point we wouldn't reach these calls.
    try:
        from meeting_scribe import preflight as _pf

        _pf.write_post_ready()
    except Exception as e:
        logger.warning("post-ready bookkeeping failed (non-fatal): %r", e)

    _notify_systemd("READY=1")

    # Clean up tmux clients that were orphaned by a previous
    # meeting-scribe process. Only runs ONCE per startup - after this
    # the socket belongs to us and any future clients are ours.
    try:
        from meeting_scribe.terminal.tmux_helper import detach_orphan_clients

        orphans = await detach_orphan_clients()
        if orphans:
            logger.info("tmux: detached %d orphan client(s) at startup", orphans)
    except Exception:
        logger.exception("tmux orphan-client cleanup failed (non-fatal)")

    _terminal_sweep_task = asyncio.create_task(state._terminal_ticket_store.sweep())

    # ── mDNS alias publication ─────────────────────────────────
    # The HTTPS leaf cert carries SAN entries for ``meeting-scribe-<pin>
    # .local`` and ``meeting-<pin>.local`` (both the 4-digit pin printed
    # in the SSID and on the chassis sticker). Avahi-daemon
    # only advertises the system hostname by default, so we publish
    # the per-device aliases as a side process bound to the lifespan.
    # mDNS per-device aliases (avahi). Appliance-only: a headless linux-server
    # has no avahi and no per-device SSID/chassis identity, so skip rather than
    # spawn doomed avahi-publish-address processes that just log failures.
    _mdns_publishers: list[asyncio.subprocess.Process] = []
    if _profile.has(Cap.MDNS):
        try:
            from meeting_scribe.cli._common import _required_leaf_dns_sans
            from meeting_scribe.server_support.mdns import publish_aliases

            _mdns_publishers = await publish_aliases(_required_leaf_dns_sans())
            if _mdns_publishers:
                logger.info(
                    "mdns: published %d alias(es) via avahi-publish-address",
                    len(_mdns_publishers),
                )
        except Exception:
            logger.exception("mdns alias publication failed (non-fatal)")

    # ── Captive-gateway idle GC ────────────────────────────────
    # Every 5 minutes, prune ipset entries whose AP-side IP no longer
    # holds a dnsmasq lease. Trusted clients (admin / guest) that
    # disconnect without explicit logout get cleaned up automatically;
    # explicit logout already removes the entry synchronously. The
    # task swallows per-tick failures so a transient lease-file read
    # error doesn't kill the GC.
    _captive_gc_task: asyncio.Task[None] | None = None
    try:
        from meeting_scribe.server_support import firewall_allowlist

        _captive_gc_task = asyncio.create_task(
            firewall_allowlist.gc_loop(),
            name="captive-allowlist-gc",
        )
    except Exception:
        logger.exception("captive gc startup failed (non-fatal)")

    # ── UDS internal speakerphone listener ─────────────────────
    # Separate ASGI app bound to ${XDG_RUNTIME_DIR}/meeting-scribe.sock
    # (0600, user-owned). Holds *only* the internal speakerphone router,
    # so the daemon-facing namespace is unreachable from the public TCP
    # listener by construction. Off-switch:
    # MEETING_SCRIBE_DISABLE_SPEAKERPHONE_UDS=1 (skip entirely; used by
    # the test harness when binding a tmpdir socket inline).
    _speakerphone_uds_stop: asyncio.Event | None = None
    _speakerphone_uds_task: asyncio.Task[None] | None = None
    if os.environ.get("MEETING_SCRIBE_DISABLE_SPEAKERPHONE_UDS") != "1":
        try:
            from meeting_scribe.speakerphone.uds import serve as _serve_uds

            _speakerphone_uds_stop = asyncio.Event()
            _speakerphone_uds_task = asyncio.create_task(
                _serve_uds(stop_event=_speakerphone_uds_stop),
                name="speakerphone-uds",
            )
        except Exception:
            logger.exception(
                "speakerphone UDS startup failed (non-fatal - daemon will retry)",
            )

    yield

    _notify_systemd("STOPPING=1")

    if _speakerphone_uds_stop is not None:
        _speakerphone_uds_stop.set()
    if _speakerphone_uds_task is not None:
        try:
            await asyncio.wait_for(_speakerphone_uds_task, timeout=15)
        except TimeoutError:
            logger.warning("speakerphone UDS shutdown timed out; cancelling")
            _speakerphone_uds_task.cancel()
            with suppress(asyncio.CancelledError):
                await _speakerphone_uds_task

    if _captive_gc_task is not None and not _captive_gc_task.done():
        _captive_gc_task.cancel()
        with suppress(asyncio.CancelledError):
            await _captive_gc_task

    if _mdns_publishers:
        try:
            from meeting_scribe.server_support.mdns import stop_aliases

            await stop_aliases(_mdns_publishers)
        except Exception:
            logger.exception("mdns alias teardown failed (non-fatal)")

    if state.server_mic is not None:
        try:
            await state.server_mic.stop()
        except Exception:
            logger.exception("server-mic teardown failed")
        state.server_mic = None

    if _local_sink_listeners:
        try:
            if state.interpretation_buffer is not None:
                await state.interpretation_buffer.drain_for_stop()
            from meeting_scribe.audio.local_sink import unregister_local_sink_listener

            for listener in list(_local_sink_listeners):
                unregister_local_sink_listener(listener)
        except Exception:
            logger.exception("local-sink listener teardown failed")
        finally:
            state.interpretation_buffer = None

    _terminal_sweep_task.cancel()
    with suppress(asyncio.CancelledError):
        await _terminal_sweep_task
    # Close all active terminal PTYs on shutdown. We intentionally do
    # NOT kill the tmux server - its sessions persist across restarts,
    # which is exactly the feature.
    try:
        await state._terminal_registry.close_all(reason="shutdown")
    except Exception:
        logger.exception("terminal_registry.close_all failed")

    for _t in (
        _warmup_task,
        _retry_task,
        _loop_lag_task,
        _health_eval_task,
        _silence_watchdog_task,
        _mem_pressure_task,
        _heap_diag_task,
        _bt_status_monitor_task,
        _translation_replay_task,
        _asr_backfill_task,
        _glasses_a2dp_connector_task,
    ):
        if _t is None:
            continue
        _t.cancel()
    for _t in (
        _warmup_task,
        _retry_task,
        _loop_lag_task,
        _health_eval_task,
        _silence_watchdog_task,
        _mem_pressure_task,
        _heap_diag_task,
        _bt_status_monitor_task,
        _translation_replay_task,
        _asr_backfill_task,
        _glasses_a2dp_connector_task,
    ):
        if _t is None:
            continue
        try:
            await _t
        except asyncio.CancelledError:
            pass

    # Shutdown
    if state.name_extractor:
        await state.name_extractor.stop()
    if state.diarize_backend:
        await state.diarize_backend.stop()
    if state.translation_queue:
        await state.translation_queue.stop()
    if state.tts_backend:
        await state.tts_backend.stop()
    if state.asr_backend:
        await state.asr_backend.stop()
    if state.translate_backend:
        await state.translate_backend.stop()
