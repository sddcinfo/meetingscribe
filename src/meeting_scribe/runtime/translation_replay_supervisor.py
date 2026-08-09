"""Live replay of FAILED translations after the backend recovers.

When the shared translate backend (the autosre 35B vLLM) goes down mid-meeting,
every segment fails with ``reason=None`` and the live queue drops it. The queue
now persists those retryable failures via ``translation.failed_backlog``; this
long-lived supervisor parks on that store's event, waits until the backend is
REALLY healthy, then replays each failure directly to the backend and updates
both the journal and any connected UIs.

"Really healthy" means a synthetic 1-token completion succeeds, NOT ``/health``:
the 2026-07-08 incident had a Running pod answering ``/health`` and
``/v1/models`` with 200 while a real completion hung past 60 s. That
wedged-while-Running signature is also what escalates from a scale-up (useless,
replicas are already 1) to a single ``kubectl rollout restart``.

Replay goes direct-to-backend (not re-enqueue) at ``priority=0`` so catch-up
traffic yields to any live segments, and broadcasts a DONE event only when the
replayed meeting is still the live one (never through the TTS/metrics path: no
room audio for minutes-old segments, no double counting).
"""

from __future__ import annotations

import asyncio
import logging
import subprocess
import time

import httpx

from meeting_scribe.backends.model_detect import resolve_served_model
from meeting_scribe.models import TranscriptEvent, TranslationStatus
from meeting_scribe.runtime import state
from meeting_scribe.runtime.gpu_admission import dev_no_backend_recovery
from meeting_scribe.runtime.synthetic_probe import translate_synthetic_probe
from meeting_scribe.runtime.translate_ready import _scale_translate_deploy_up
from meeting_scribe.runtime.translation_recovery import (
    _journal_translations,
    _regenerate_finalize_artifacts,
)
from meeting_scribe.server_support.broadcast import _broadcast
from meeting_scribe.translation import failed_backlog
from meeting_scribe.translation.queue_helpers import _translation_matches_target_language

logger = logging.getLogger(__name__)

POLL_INTERVAL_S = 5.0
POLL_INTERVAL_MAX_S = 30.0
DEBOUNCE_S = 3.0
SCALE_UP_AFTER_S = 90.0
WEDGE_RESTART_AFTER_S = 300.0
WEDGE_RESTART_COOLDOWN_S = 1800.0
POST_RECOVERY_GRACE_S = 2.0
REPLAY_ITEM_SPACING_S = 0.25

# The autosre translate deployment. A wedged backend already has replicas=1, so
# scale-up cannot help; a rollout restart is the only lever. Name/namespace
# mirror runtime/translate_ready.py (IP pinned in k3s._pins).
_AUTOSRE_NAMESPACE = "autosre"
_AUTOSRE_DEPLOY = "autosre-vllm-local"

# Global (cross-outage) cooldown clock for the wedge restart.
_last_wedge_restart_ts: float = 0.0


async def translation_replay_loop() -> None:
    """Long-lived supervisor: wait for failures, wait for health, replay.

    Started in ``runtime.lifespan`` and cancelled at shutdown. The first action
    is a disk scan (restart durability), then it parks on the failures event.
    """
    try:
        meetings_root = state.config.meetings_dir
        found = failed_backlog.scan_disk_for_outstanding(meetings_root)
        if found:
            logger.info("translation_replay: startup scan found outstanding failures for %s", found)
            failed_backlog.failures_event().set()
    except Exception:
        logger.exception("translation_replay: startup disk scan failed (non-fatal)")

    while True:
        try:
            await failed_backlog.failures_event().wait()
        except asyncio.CancelledError:
            raise

        try:
            if await _wait_until_translate_healthy():
                # Small grace so a just-recovered backend settles before the
                # replay burst (the probe passed, but the very next call can
                # still catch a mid-warm hiccup).
                await asyncio.sleep(POST_RECOVERY_GRACE_S)
                await _replay_outstanding()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("translation_replay: replay cycle failed; re-arming")
        finally:
            # Clear then re-arm iff anything is still outstanding (a partial
            # replay, or new failures that arrived during this cycle).
            failed_backlog.failures_event().clear()
            if failed_backlog.has_outstanding():
                failed_backlog.failures_event().set()


async def _wait_until_translate_healthy() -> bool:
    """Poll the translate synthetic probe until a real completion succeeds.

    Debounces first, then polls on a capped backoff. After ``SCALE_UP_AFTER_S``
    of failure it scales the deployment up once; after ``WEDGE_RESTART_AFTER_S``
    more, if the control plane still answers ``/v1/models`` with 200 (the
    wedged-while-Running signature), it issues one rollout restart per outage.
    Returns True once the probe passes.
    """
    await asyncio.sleep(DEBOUNCE_S)
    cfg = state.config
    translate_url = cfg.translate_vllm_url
    histogram = state.metrics.translate_request_rtt_ms
    started = time.monotonic()
    interval = POLL_INTERVAL_S
    scaled_up = False
    restarted = False

    while True:
        model = await resolve_served_model(translate_url) or ""
        if model:
            result = await translate_synthetic_probe(translate_url, model, histogram)
            if result.ok:
                logger.info(
                    "translation_replay: translate backend healthy after %.0fs",
                    time.monotonic() - started,
                )
                return True

        elapsed = time.monotonic() - started
        if not scaled_up and elapsed >= SCALE_UP_AFTER_S:
            logger.warning(
                "translation_replay: translate probe failing %.0fs; scaling deploy up", elapsed
            )
            await _scale_translate_deploy_up()
            scaled_up = True
        if not restarted and elapsed >= WEDGE_RESTART_AFTER_S:
            if await _v1_models_answers_200(translate_url):
                await _wedge_restart_autosre()
            restarted = True

        interval = min(POLL_INTERVAL_MAX_S, interval * 1.5)
        await asyncio.sleep(interval)


async def _v1_models_answers_200(base_url: str) -> bool:
    """True iff ``GET /v1/models`` returns 200 (control plane up, may be wedged)."""
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(f"{base_url.rstrip('/')}/v1/models")
        return resp.status_code == 200
    except Exception:
        return False


async def _wedge_restart_autosre() -> bool:
    """Rollout-restart the wedged autosre translate deployment.

    Gated on the dev no-backend-recovery opt-out (a dev sidecar must never bounce
    a shared pod) and a global cooldown so a long outage cannot storm restarts.
    Returns True iff a restart was actually issued.
    """
    global _last_wedge_restart_ts
    if dev_no_backend_recovery():
        logger.info("translation_replay: wedge restart suppressed (dev no-backend-recovery)")
        return False
    now = time.monotonic()
    if _last_wedge_restart_ts and (now - _last_wedge_restart_ts) < WEDGE_RESTART_COOLDOWN_S:
        logger.warning(
            "translation_replay: wedge restart suppressed by cooldown (%.0fs remaining)",
            WEDGE_RESTART_COOLDOWN_S - (now - _last_wedge_restart_ts),
        )
        return False
    _last_wedge_restart_ts = now
    logger.error(
        "translation_replay: translate backend WEDGED-while-Running; issuing "
        "kubectl rollout restart deployment/%s -n %s (replicas already 1, scale-up cannot help)",
        _AUTOSRE_DEPLOY,
        _AUTOSRE_NAMESPACE,
    )
    try:
        await asyncio.to_thread(_kubectl_rollout_restart, _AUTOSRE_NAMESPACE, _AUTOSRE_DEPLOY)
    except Exception:
        logger.exception("translation_replay: autosre rollout restart failed")
        return False
    return True


def _kubectl_rollout_restart(namespace: str, deploy: str, *, timeout: int = 90) -> None:
    """``kubectl rollout restart`` the given deployment (same seam as k3s_ops)."""
    from meeting_scribe.k3s._core import _env_for_kubeconfig, _sudo_if_needed

    cmd = _sudo_if_needed(
        ["kubectl", "rollout", "restart", f"deployment/{deploy}", "-n", namespace]
    )
    subprocess.run(  # noqa: S603
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=True,
        env=_env_for_kubeconfig(),
    )


async def _replay_outstanding() -> None:
    """Replay every meeting that currently carries outstanding failures."""
    for meeting_id in failed_backlog.outstanding_meeting_ids():
        try:
            await _replay_meeting_failures(meeting_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("translation_replay: meeting=%s replay failed", meeting_id)


async def _replay_meeting_failures(meeting_id: str) -> None:
    """Direct-to-backend replay of one meeting's outstanding failures.

    Concurrency 1 with spacing between items so the burst stays polite on the
    shared GPU. Each item, under its replay claim: skip if already journaled,
    translate at ``priority=0``, validate script (wrong script counts as a failed
    attempt), persist a DONE event, and broadcast only when the meeting is live.
    Exhausted records (``attempt_count >= MAX_REPLAY_ATTEMPTS``) are dead-lettered.

    The cycle takes a snapshot up front and commits at the end via a MERGE
    (``commit_replay_results``), never a wholesale rewrite: only the keys this
    cycle actually consumed are dropped, so failures a live worker records
    mid-cycle stay outstanding for the next cycle.
    """
    records = await failed_backlog.load_records(meeting_id)
    if not records:
        # Merge-commit with nothing consumed: deregisters only if the store is
        # STILL empty at commit time (a just-arrived record survives).
        await failed_backlog.commit_replay_results(meeting_id, [], set())
        return

    backend = _resolve_backend()
    if backend is None:
        logger.warning("translation_replay: no translate backend; deferring meeting=%s", meeting_id)
        return

    journal_path = _journal_path(meeting_id)
    furigana_backend = state.furigana_backend

    survivors: list[dict] = []
    dead: list[dict] = []
    consumed: set[tuple[str, str]] = set()
    appended_any = False
    replayed_any = False

    for rec in records:
        seg = rec.get("segment_id") or ""
        target = rec.get("target_lang") or ""
        source_text = rec.get("source_text") or ""
        source_lang = rec.get("source_lang") or ""
        if not (seg and target):
            continue  # key-less malformed record: the merge itself drops these
        # Every keyed record this cycle handles is consumed: the commit drops
        # the stale on-disk copy and the survivors list re-adds bumped versions.
        consumed.add((seg, target))
        if not source_text:
            continue  # nothing to translate; consuming it drops it for good

        async with failed_backlog.replay_claim(meeting_id, seg, target):
            already = _journal_translations(journal_path) if journal_path else set()
            if (seg, target) in already:
                continue  # finalize-time replay (or a prior cycle) already did it

            try:
                translated = await backend.translate(
                    source_text,
                    source_language=source_lang,
                    target_language=target,
                    priority=0,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _bump_attempt(rec, meeting_id, seg, target, type(exc).__name__, survivors, dead)
                continue

            if not (translated and _translation_matches_target_language(translated, target)):
                _bump_attempt(rec, meeting_id, seg, target, "wrong_script", survivors, dead)
                continue

            event = await _build_done_event(
                seg, source_text, source_lang, target, translated, furigana_backend
            )
            if state.storage is not None:
                try:
                    state.storage.append_event(meeting_id, event)
                    appended_any = True
                except Exception:
                    logger.exception(
                        "translation_replay: journal append failed meeting=%s seg=%s",
                        meeting_id,
                        seg,
                    )
            replayed_any = True
            state.metrics.translations_replayed += 1
            if _current_meeting_id() == meeting_id:
                # Late WS update only: never _broadcast_translation (no TTS for
                # minutes-old segments, no double metrics).
                await _broadcast(event)

        await asyncio.sleep(REPLAY_ITEM_SPACING_S)

    if appended_any and state.storage is not None:
        try:
            state.storage.flush_journal(meeting_id)
        except Exception:
            logger.exception("translation_replay: journal flush failed meeting=%s", meeting_id)

    # Ended-meeting replay refreshes the summary so it reflects the now-complete
    # translations; a live meeting regenerates its own artifacts at finalize.
    if replayed_any and _current_meeting_id() != meeting_id:
        meeting_dir = failed_backlog._meeting_dir(meeting_id)
        if meeting_dir is not None:
            try:
                await _regenerate_finalize_artifacts(meeting_dir)
            except Exception:
                logger.warning("translation_replay: artifact regen failed meeting=%s", meeting_id)

    if dead:
        await failed_backlog.dead_letter(meeting_id, dead)
        state.metrics.translations_replay_exhausted += len(dead)
        logger.error(
            "translation_replay: dead-lettered %d exhausted record(s) meeting=%s",
            len(dead),
            meeting_id,
        )
    await failed_backlog.commit_replay_results(meeting_id, survivors, consumed)


def _bump_attempt(
    rec: dict,
    meeting_id: str,
    seg: str,
    target: str,
    reason: str,
    survivors: list[dict],
    dead: list[dict],
) -> None:
    """Increment a record's attempt count and route it to survive or die."""
    rec["attempt_count"] = int(rec.get("attempt_count", 0)) + 1
    logger.warning(
        "translation_replay.item_failed meeting=%s seg=%s target=%s reason=%s attempt=%d",
        meeting_id,
        seg,
        target,
        reason,
        rec["attempt_count"],
    )
    if rec["attempt_count"] >= failed_backlog.MAX_REPLAY_ATTEMPTS:
        dead.append(rec)
    else:
        survivors.append(rec)


async def _build_done_event(
    seg: str,
    source_text: str,
    source_lang: str,
    target: str,
    translated: str,
    furigana_backend,
) -> TranscriptEvent:
    """Build the DONE event exactly as the finalize-time replay does.

    Furigana-annotates a Japanese target when the backend exists; degrades to no
    ruby on any annotation failure so replay is never blocked by furigana.
    """
    furigana_html = None
    if furigana_backend is not None:
        try:
            furigana_html = await furigana_backend.annotate_for_target(translated, target)
        except Exception:
            furigana_html = None
    base = TranscriptEvent(
        segment_id=seg,
        is_final=True,
        language=source_lang,
        text=source_text,
    )
    return base.with_translation(
        TranslationStatus.DONE,
        text=translated,
        target_language=target,
        furigana_html=furigana_html,
    )


def _resolve_backend():
    """The live queue's backend when bound, else the process translate backend.

    The queue can be unbound once a meeting ends, so a replay that lands after
    finalize still has ``state.translate_backend`` to translate through.
    """
    queue = state.translation_queue
    backend = getattr(queue, "_backend", None) if queue is not None else None
    return backend if backend is not None else state.translate_backend


def _current_meeting_id() -> str | None:
    cm = state.current_meeting
    return cm.meeting_id if cm is not None else None


def _journal_path(meeting_id: str):
    meeting_dir = failed_backlog._meeting_dir(meeting_id)
    return (meeting_dir / "journal.jsonl") if meeting_dir is not None else None


def _reset_for_tests() -> None:
    """Test hook: clear the cross-outage wedge cooldown clock."""
    global _last_wedge_restart_ts
    _last_wedge_restart_ts = 0.0
