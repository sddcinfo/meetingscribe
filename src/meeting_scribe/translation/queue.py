"""Async translation queue with merge gate and backpressure.

Flow: is_final=True events -> Merge Gate -> AsyncQueue -> Workers -> Callback

The merge gate combines adjacent single-speaker segments before translation
when all conditions are satisfied. The queue enforces bounded size, per-segment
cancellation on revision updates, and configurable concurrency.

Monolingual meetings (``len(languages) == 1``): no translation requests are
ever enqueued and no translation events are ever emitted. Client code must
treat ``translation`` as an optional field on ``TranscriptEvent`` / WebSocket
payloads, not a guaranteed one - bilingual meetings also have the absent case
during the pre-translation window.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING

from meeting_scribe.backends.translate_vllm import SourceLanguageMismatch
from meeting_scribe.models import TranscriptEvent, TranslationStatus
from meeting_scribe.util.atomic_io import atomic_append_jsonl, read_jsonl

if TYPE_CHECKING:
    from meeting_scribe.backends.base import TranslateBackend

logger = logging.getLogger(__name__)

# Demand-driven multi-target fan-out. Default ON as of 2026-04 after
# the TranscriptEvent consumer audit + fixes landed:
# - storage.read_journal_raw now dedups by (segment_id, target_language)
# so replay streams one line per target.
# - export._load_events_with_corrections merges per-target translations
# into a `translations` dict and deduplicates source text.
# - static/js/segment-store.js accumulates translations[target_lang]
# while keeping the flat .translation slot populated for legacy
# render paths.
# Set MEETING_SCRIBE_MULTI_TARGET=0 to temporarily disable (single-
# target legacy path still compiles and tests pass).
_MULTI_TARGET_ENV = os.environ.get("MEETING_SCRIBE_MULTI_TARGET", "").lower()
MULTI_TARGET_ENABLED: bool = _MULTI_TARGET_ENV not in ("0", "false", "no", "off")

from meeting_scribe.translation.queue_binding import _QueueMixin
from meeting_scribe.translation.queue_helpers import (  # noqa: F401
    _MERGE_MAX_GAP_MS,
    QuiesceResult,
    _can_merge,
    _merge_events,
    _parse_context_directions,
    _translation_matches_target_language,
    _WorkItem,
)


class TranslationQueue(_QueueMixin):
    """Bounded async queue that feeds a pool of translation workers.

    Usage::

        queue = TranslationQueue(
            maxsize=50,
            concurrency=2,
            timeout=10.0,
            on_result=my_callback,
        )
        await queue.start(backend)
        ...
        await queue.submit(event)       # from ASR pipeline
        queue.cancel("segment-xyz")     # segment got a new revision
        ...
        await queue.stop()

    Output is callback-based: each completed (or failed/skipped) translation
    invokes *on_result* with the updated ``TranscriptEvent``.
    """

    def __init__(
        self,
        *,
        maxsize: int = 50,
        concurrency: int = 2,
        timeout: float = 10.0,
        on_result: Callable[[TranscriptEvent], Awaitable[None]] | None = None,
        languages: list[str] | tuple[str, ...] = ("en", "ja"),
    ) -> None:
        self._maxsize = maxsize
        self._concurrency = concurrency
        self._timeout = timeout
        self._on_result = on_result
        self._languages: list[str] = list(languages)

        # Active meeting id - set by ``bind_meeting`` (or its alias
        # ``set_active_meeting_id``) from the server's meeting lifecycle
        # hooks. Used to (a) attribute log rows to the right meeting
        # for the validation harness, and (b) anchor meeting-scoped
        # context history. ``None`` when no meeting is bound (startup,
        # between meetings, stopped).
        self._active_meeting_id: str | None = None

        # Monotonic generation token. Incremented on EVERY
        # ``bind_meeting`` / ``clear_meeting`` call - including
        # ``dev_reset``'s bind-to-None-first-then-rebind-same-id flow
        # where ``_active_meeting_id`` does not actually change.
        # Every ``_WorkItem`` is stamped with the current epoch at
        # enqueue time; ``_translate_one`` drops items whose
        # ``bind_epoch`` does not match the current value. This is
        # the correctness invariant that prevents cross-meeting or
        # cross-reset history leakage.
        self._bind_epoch: int = 0

        # Meeting-scoped rolling history for the live JA→EN translate
        # path. Keyed by meeting_id first, then by ``(source_lang,
        # target_lang)`` direction. Keyed-by-meeting structure makes
        # accidental cross-meeting reads structurally impossible -
        # there is no shared dict to leak across. Each inner deque
        # is bounded by ``ServerConfig.live_translate_context_window_ja_en``.
        from collections import deque as _deque  # local import; dataclass doesn't need it

        self._live_history: dict[str, dict[tuple[str, str], _deque]] = {}
        self._live_history_maxlen: int = 0  # Set by ``bind_meeting`` caller
        # Fragment-gated: when True, ``prior_context`` only attaches
        # to utterances that look fragmentary. Default False; gets
        # flipped on per meeting via
        # ``bind_meeting(fragment_gated=True)``.
        self._fragment_gated: bool = False
        self._live_context_directions: set[tuple[str, str]] = {("ja", "en")}

        self._queue: asyncio.Queue[_WorkItem] = asyncio.Queue(maxsize=0)
        # We manage logical capacity ourselves so we can drop oldest non-started.
        self._items: list[_WorkItem] = []
        self._lock = asyncio.Lock()

        self._workers: list[asyncio.Task[None]] = []
        self._backend: TranslateBackend | None = None
        self._running = False

        # Merge gate: hold the last final event + its demand snapshot to
        # check for adjacent merge. None when empty; otherwise
        # ``(event, baseline_targets, optional_targets)``.
        self._pending_merge: tuple[TranscriptEvent, frozenset[str], frozenset[str]] | None = None
        self._fire_and_forget: set[asyncio.Task] = set()  # prevent GC

        # Intake gate: when paused, ``submit()`` drops incoming final events
        # without enqueuing. Operator-toggled by ``meeting-scribe
        # pause-translation`` / ``resume-translation`` around model-swap
        # windows (a drain alone doesn't prevent NEW work arriving while
        # the old model is still unloading). Does NOT affect already-queued
        # work - those drain normally.
        self._paused: bool = False

        # ── Quiesce state (A4) ────────────────────────────────────
        # Once ``_quiesce_active[meeting_id]`` is True, every
        # ``submit()`` for that meeting persists directly to the
        # on-disk ``pending_translations.jsonl`` BEFORE returning,
        # then drops out without entering the live queue. The file
        # is the authoritative store for any not-yet-translated
        # work; in-memory state is never the source of truth once
        # quiesce starts.
        #
        # Quiesce stays active for a meeting forever - by the time
        # ``quiesce_meeting()`` returns, finalize is in progress and
        # any further hypothetical late submits should still go
        # durable. New meetings get fresh entries via the existing
        # ``bind_meeting()`` flow.
        self._quiesce_active: dict[str, bool] = {}
        self._backlog_path: dict[str, Path] = {}
        self._deferred_count: dict[str, int] = {}

        # Lightweight per-stage counters for observability (process-lifetime,
        # not per-meeting). They answer "where did lines go" when the lens or a
        # viewer is missing content: queued at intake, dropped whole by
        # backpressure, baseline targets rescued to the durable backlog before a
        # drop, and retryable failures recorded. Surfaced via ``stats()``.
        self._stat_enqueued: int = 0
        self._stat_dropped: int = 0
        self._stat_baseline_persisted: int = 0
        self._stat_retried: int = 0

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self, backend: TranslateBackend) -> None:
        """Start worker tasks consuming from the queue."""
        if self._running:
            return
        self._backend = backend
        self._running = True
        for i in range(self._concurrency):
            task = asyncio.create_task(self._worker(i), name=f"translate-worker-{i}")
            self._workers.append(task)
        logger.info(
            "Translation queue started: maxsize=%d concurrency=%d timeout=%.1fs",
            self._maxsize,
            self._concurrency,
            self._timeout,
        )

    async def stop(self) -> None:
        """Flush the pending merge event, drain the queue, and stop workers."""
        if not self._running:
            return
        self._running = False

        # Flush any held merge candidate.
        await self._flush_pending_merge()

        # Signal workers to exit via sentinel None values.
        for _ in self._workers:
            await self._queue.put(None)  # type: ignore[arg-type]

        await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()
        logger.info("Translation queue stopped")

    # ------------------------------------------------------------------
    # Submit / cancel
    # ------------------------------------------------------------------

    async def submit(
        self,
        event: TranscriptEvent,
        *,
        baseline_targets: frozenset[str] | None = None,
        optional_targets: frozenset[str] | None = None,
    ) -> None:
        """Submit a final transcript event for translation.

        The merge gate holds each final event briefly: if the next
        submitted event satisfies merge conditions, they are combined
        before entering the queue. Otherwise the held event is queued
        individually.

        Non-final events are ignored.

        Under multi-target fan-out (``MULTI_TARGET_ENABLED``), callers
        pass a demand snapshot. ``baseline_targets`` are mandatory
        (journal/captions); ``optional_targets`` come from live listener
        prefs and are droppable under backpressure. When omitted the
        queue derives a single baseline target from ``languages`` for
        backwards-compat with the legacy single-target path.
        """
        if not event.is_final:
            return

        if self._paused:
            # Operator-gated intake - used during model-swap windows so
            # new ASR output doesn't pile up while the translation
            # backend is unloading. Drop silently; the transcript
            # still lands in the journal via its own path.
            logger.debug(
                "Translation queue paused; dropping segment_id=%s",
                event.segment_id,
            )
            return

        if baseline_targets is None and optional_targets is None:
            baseline_targets, optional_targets = self._derive_targets(event)
        baseline_targets = baseline_targets or frozenset()
        optional_targets = (optional_targets or frozenset()) - baseline_targets

        # ── Quiesce hot-path (A4): persist inline before returning ──
        # If this meeting has started finalize, the queue is no longer
        # the source of truth - pending_translations.jsonl is. Persist
        # the work directly under the lock so a process crash between
        # this return and finalize completion still preserves the
        # backlog. The file IS the durable store; we never enter the
        # live queue for quiesced work.
        active_mid = self._active_meeting_id or ""
        if active_mid and self._quiesce_active.get(active_mid):
            async with self._lock:
                if self._quiesce_active.get(active_mid):
                    self._persist_to_backlog(
                        meeting_id=active_mid,
                        event=event,
                        baseline_targets=baseline_targets,
                        optional_targets=optional_targets,
                    )
                    self._deferred_count[active_mid] = self._deferred_count.get(active_mid, 0) + 1
                    logger.info(
                        "translation.persisted_to_backlog meeting=%s seg=%s targets=%d",
                        active_mid,
                        event.segment_id,
                        len(baseline_targets) + len(optional_targets),
                    )
                    return

        async with self._lock:
            if self._pending_merge is not None:
                prev_event, prev_base, prev_opt = self._pending_merge
                if _can_merge(prev_event, event):
                    merged = _merge_events(prev_event, event)
                    self._pending_merge = None
                    # Union demand across merged segments - whichever
                    # listener set was live at either submit still wants
                    # the merged segment's translation.
                    await self._enqueue(
                        merged,
                        baseline_targets=prev_base | baseline_targets,
                        optional_targets=(prev_opt | optional_targets)
                        - (prev_base | baseline_targets),
                    )
                    return
                else:
                    # Queue the held event individually.
                    self._pending_merge = None
                    await self._enqueue(
                        prev_event,
                        baseline_targets=prev_base,
                        optional_targets=prev_opt,
                    )

            # Hold the new event as the next merge candidate.
            self._pending_merge = (event, baseline_targets, optional_targets)

    def _derive_targets(self, event: TranscriptEvent) -> tuple[frozenset[str], frozenset[str]]:
        """Derive a baseline target set from the meeting's languages.

        Used as the default when the caller did not pass an explicit
        demand snapshot. Preserves legacy single-target behavior.
        Monolingual meetings short-circuit here: no request is ever
        enqueued.
        """
        if len(self._languages) == 1:
            return frozenset(), frozenset()
        from meeting_scribe.languages import get_translation_target

        target = get_translation_target(event.language, self._languages)
        if target is None:
            return frozenset(), frozenset()
        return frozenset({target}), frozenset()

    async def flush_merge_gate(self) -> None:
        """Force-flush any event held by the merge gate.

        Useful at end-of-stream or when latency matters more than merging.
        """
        async with self._lock:
            await self._flush_pending_merge()

    def set_languages(self, languages: list[str] | tuple[str, ...]) -> None:
        """Update the meeting's languages (1 = monolingual, 2 = bilingual pair).

        Called at meeting start so live translations honor the meeting's
        configuration instead of the process-wide default loaded at
        server startup. For a monolingual meeting, no translation
        requests will ever be enqueued after this is set.
        """
        self._languages = list(languages)
        logger.info("Translation queue languages set to %s", self._languages)

    async def _flush_pending_merge(self) -> None:
        """Enqueue any held merge-candidate event (caller must hold _lock)."""
        if self._pending_merge is not None:
            ev, base, opt = self._pending_merge
            self._pending_merge = None
            await self._enqueue(ev, baseline_targets=base, optional_targets=opt)

    async def _enqueue(
        self,
        event: TranscriptEvent,
        *,
        baseline_targets: frozenset[str] = frozenset(),
        optional_targets: frozenset[str] = frozenset(),
    ) -> None:
        """Add a work item, enforcing maxsize by dropping oldest non-started."""
        # Cancel any existing pending items for the same segment_id (revision update).
        for item in self._items:
            if item.segment_id == event.segment_id and not item.started:
                item.cancelled = True

        item = _WorkItem(
            event=event,
            segment_id=event.segment_id,
            revision_id=event.revision,
            baseline_targets=baseline_targets,
            optional_targets=optional_targets,
            # Stamp with the current bind generation so _translate_one
            # can detect stale items after stop/start or dev_reset.
            meeting_id=self._active_meeting_id or "",
            bind_epoch=self._bind_epoch,
        )

        # Enforce logical capacity. Under multi-target mode, first
        # shed optional targets from pending items (baseline-safe);
        # only drop whole items if still over capacity.
        if MULTI_TARGET_ENABLED and self._logical_size() >= self._maxsize:
            while self._logical_size() >= self._maxsize and self._trim_optional_targets():
                pass
        while self._logical_size() >= self._maxsize:
            dropped = self._drop_oldest_non_started()
            if dropped is None:
                logger.warning(
                    "Queue full (%d items, all started) - forced to exceed maxsize",
                    len(self._items),
                )
                break
            self._stat_dropped += 1
            if dropped.baseline_targets:
                # Baseline translation (journal/captions) is content the meeting
                # record must not lose, so before letting backpressure drop it we
                # persist each baseline target to the SAME durable failed-backlog
                # the replay supervisor drains. Optional (live-listener) targets
                # are the only thing truly shed by a drop; they were already bled
                # off first by _trim_optional_targets above. The item still emits
                # SKIPPED live (via _drop_oldest_non_started) so viewers see the
                # gap immediately, but replay refills the baseline afterward.
                for target in sorted(dropped.baseline_targets):
                    await self._record_retryable_failure(dropped, target, "backpressure")
                    self._stat_baseline_persisted += 1
                logger.warning(
                    "Translation backpressure shed segment_id=%s baseline=%s "
                    "optional=%s - baseline persisted to failed-backlog for replay",
                    dropped.segment_id,
                    sorted(dropped.baseline_targets),
                    sorted(dropped.optional_targets),
                )

        self._items.append(item)
        self._stat_enqueued += 1
        await self._queue.put(item)

    def _persist_to_backlog(
        self,
        *,
        meeting_id: str,
        event: TranscriptEvent,
        baseline_targets: frozenset[str],
        optional_targets: frozenset[str],
    ) -> None:
        """Append one record per (segment_id, target_lang) to the backlog file.

        Caller MUST hold ``self._lock``. The file is written via
        ``atomic_append_jsonl`` so each line is durable on disk before
        this returns (fsync per record).

        Idempotency replay key is ``(meeting_id, segment_id, target_lang)``;
        the recovery task will skip items that the journal already shows
        as translated.
        """
        path = self._backlog_path.get(meeting_id)
        if path is None:
            logger.error(
                "Quiesce backlog path missing for meeting=%s - refusing to persist",
                meeting_id,
            )
            return
        all_targets = baseline_targets | optional_targets
        if not all_targets:
            return
        for target in sorted(all_targets):
            atomic_append_jsonl(
                path,
                {
                    "meeting_id": meeting_id,
                    "segment_id": event.segment_id,
                    "target_lang": target,
                    "source_text": event.text,
                    "source_lang": event.language,
                    "is_baseline": target in baseline_targets,
                    "queued_at": time.time(),
                    "attempt_count": 0,
                },
            )

    async def quiesce_meeting(
        self,
        meeting_id: str,
        meeting_dir: Path,
        *,
        deadline_s: float = 30.0,
    ) -> QuiesceResult:
        """Quiesce a meeting's translation work to a durable backlog file.

        The contract:
          1. Flips ``_quiesce_active[meeting_id] = True`` under the lock.
             From this instant, every ``submit()`` for this meeting
             persists inline to ``meeting_dir/pending_translations.jsonl``
             before returning - the file is the authoritative store.
          2. Releases the lock so workers can drain in-flight items
             into the journal normally.
          3. Polls (under the lock) until either no item with
             ``meeting_id == meeting_id and started and not cancelled``
             remains, or ``deadline_s`` elapses.
          4. Re-acquires the lock and persists every still-queued item
             (and any cancelled-but-incomplete in-flight) to the same
             backlog file. Marks them cancelled so workers skip them.
          5. Quiesce stays ACTIVE for this meeting forever - by the
             time we return, finalize is in progress; any further late
             submits should still go durable. New meetings get fresh
             state via ``bind_meeting()``.

        Returns ``QuiesceResult`` with file path + line count. The file
        IS the truth; never trust an in-memory snapshot.
        """
        backlog_path = meeting_dir / "pending_translations.jsonl"

        async with self._lock:
            self._backlog_path[meeting_id] = backlog_path
            self._quiesce_active[meeting_id] = True
            self._deferred_count.setdefault(meeting_id, 0)

            # Flush merge gate while we have the lock so its held event
            # doesn't escape into the live queue post-quiesce.
            if self._pending_merge is not None:
                ev, base, opt = self._pending_merge
                self._pending_merge = None
                if (self._active_meeting_id or "") == meeting_id:
                    self._persist_to_backlog(
                        meeting_id=meeting_id,
                        event=ev,
                        baseline_targets=base,
                        optional_targets=opt,
                    )
                else:
                    # Different meeting was bound; re-enqueue normally.
                    await self._enqueue(
                        ev,
                        baseline_targets=base,
                        optional_targets=opt,
                    )

        # Wait for in-flight workers to drain (they may complete and
        # write to the journal - which we want - or still be running).
        deadline = time.monotonic() + deadline_s
        while True:
            async with self._lock:
                in_flight = sum(
                    1
                    for it in self._items
                    if it.meeting_id == meeting_id and it.started and not it.cancelled
                )
            if in_flight == 0:
                break
            if time.monotonic() >= deadline:
                logger.warning(
                    "Quiesce deadline reached meeting=%s with %d in-flight - "
                    "items will be persisted to backlog",
                    meeting_id,
                    in_flight,
                )
                break
            await asyncio.sleep(0.1)

        # Final pass: persist remaining queued + cancel any in-flight
        # that didn't complete in time. They will be replayed on
        # recovery via the (segment_id, target_lang) idempotency key.
        async with self._lock:
            remaining = [it for it in self._items if it.meeting_id == meeting_id]
            for item in remaining:
                if item.cancelled:
                    continue
                # Persist regardless of started: a started-but-not-done
                # item is racing the deadline; recovery will skip it
                # if the journal already has the result.
                self._persist_to_backlog(
                    meeting_id=meeting_id,
                    event=item.event,
                    baseline_targets=item.baseline_targets,
                    optional_targets=item.optional_targets,
                )
                item.cancelled = True

        item_count = len(read_jsonl(backlog_path))
        deferred = self._deferred_count.get(meeting_id, 0)
        return QuiesceResult(
            drained_clean=item_count == 0,
            backlog_path=backlog_path,
            item_count=item_count,
            deferred_post_quiesce=deferred,
        )

    def cancel_all(self) -> int:
        """Force-cancel every not-yet-started item in the queue.

        Used by ``meeting-scribe drain --force`` when the operator chooses
        to drop in-flight work rather than wait the full timeout.
        Returns the number of items cancelled.  Items already being
        translated by a worker keep running to their natural end - the
        timeout on the HTTP request to the backend is the outer bound.
        """
        cancelled = 0
        for item in self._items:
            if not item.started and not item.cancelled:
                item.cancelled = True
                cancelled += 1
        if cancelled:
            logger.warning(
                "Force-cancelled %d pending translation item(s) (drain --force)",
                cancelled,
            )
        return cancelled

    def _trim_optional_targets(self) -> bool:
        """Trim one optional target from the oldest non-started item.

        Returns True iff a target was actually trimmed. Multi-target
        backpressure prefers this over dropping whole items - baseline
        targets stay, optional targets bleed off first.
        """
        for item in self._items:
            if item.started or item.cancelled:
                continue
            if not item.optional_targets:
                continue
            trimmed = next(iter(sorted(item.optional_targets)))
            item.optional_targets = item.optional_targets - {trimmed}
            logger.info(
                "Translation backpressure trimmed optional target=%s from segment_id=%s",
                trimmed,
                item.segment_id,
            )
            return True
        return False

    def _drop_oldest_non_started(self) -> _WorkItem | None:
        """Mark the oldest non-started, non-cancelled item as cancelled and emit skip."""
        for item in self._items:
            if not item.started and not item.cancelled:
                item.cancelled = True
                logger.debug(
                    "Dropped oldest non-started item segment_id=%s",
                    item.segment_id,
                )
                # The skip emit is asynchronous, best-effort.
                task = asyncio.ensure_future(self._emit_skip(item))
                self._fire_and_forget.add(task)
                task.add_done_callback(self._fire_and_forget.discard)
                return item
        return None

    async def _emit_skip(self, item: _WorkItem) -> None:
        """Emit a skipped result for a dropped/cancelled work item."""
        if self._on_result is not None:
            skipped = item.event.with_translation(TranslationStatus.SKIPPED, target_language="")
            try:
                await self._on_result(skipped)
            except Exception:
                logger.exception(
                    "on_result callback failed for skipped segment_id=%s",
                    item.segment_id,
                )

    async def _worker(self, worker_id: int) -> None:
        """Worker loop: pull items from the asyncio queue and translate."""
        logger.debug("Worker %d started", worker_id)
        while True:
            item: _WorkItem | None = await self._queue.get()

            # Sentinel: shut down.
            if item is None:
                self._queue.task_done()
                break

            try:
                await self._process_item(item, worker_id)
            except Exception:
                logger.exception(
                    "Worker %d unhandled error on segment_id=%s",
                    worker_id,
                    item.segment_id,
                )
            finally:
                self._queue.task_done()
                with contextlib.suppress(ValueError):
                    self._items.remove(item)

        logger.debug("Worker %d stopped", worker_id)

    async def _process_item(self, item: _WorkItem, worker_id: int) -> None:
        """Translate a single work item, respecting cancellation and timeout.

        Under multi-target mode, translates once per target language in
        ``item.baseline_targets ∪ item.optional_targets`` and emits a
        callback per target. Cancellation is rechecked between targets
        so a mid-flight revision bump can short-circuit the rest of the
        fan-out. Under legacy mode, translates a single target derived
        from the meeting language pair.
        """
        if item.cancelled:
            logger.debug(
                "Worker %d skipping cancelled segment_id=%s",
                worker_id,
                item.segment_id,
            )
            await self._emit_skip(item)
            return

        item.started = True
        event = item.event
        assert self._backend is not None

        if MULTI_TARGET_ENABLED:
            targets = sorted(item.baseline_targets | item.optional_targets)
            if not targets:
                logger.debug(
                    "Skipping translation - no targets for segment_id=%s lang=%s",
                    item.segment_id,
                    event.language,
                )
                await self._emit_skip(item)
                return
        else:
            from meeting_scribe.languages import get_translation_target

            legacy_target = get_translation_target(event.language, self._languages)
            if legacy_target is None:
                logger.debug(
                    "Skipping translation - language '%s' not in languages %s",
                    event.language,
                    self._languages,
                )
                await self._emit_skip(item)
                return
            targets = [legacy_target]

        for target_lang in targets:
            if target_lang == event.language:
                # Source == target: nothing to translate.
                continue
            if item.cancelled:
                logger.debug(
                    "Worker %d mid-fanout cancel segment_id=%s at target=%s",
                    worker_id,
                    item.segment_id,
                    target_lang,
                )
                await self._emit_skip(item)
                return
            await self._translate_one(item, target_lang, worker_id)

    async def _translate_one(self, item: _WorkItem, target_lang: str, worker_id: int) -> None:
        """Translate a single (segment, target_lang) pair and fire the callback.

        Pre-flight and post-await epoch checks drop items whose bind
        generation no longer matches the queue's current one - stale
        because of meeting stop/start or dev_reset.  The pair of
        checks closes the gap between "pulled from the queue but not
        started" (pre-flight) and "already awaiting backend when the
        reset fires" (post-await).
        """
        # Pre-flight generation check - drop cleanly via _emit_skip.
        # Covers items enqueued before a stop/start or dev_reset that
        # reach the worker after the bind boundary.
        if item.bind_epoch != self._bind_epoch:
            logger.debug(
                "Worker %d dropping stale translation for segment_id=%s "
                "(item epoch %d != active %d)",
                worker_id,
                item.segment_id,
                item.bind_epoch,
                self._bind_epoch,
            )
            await self._emit_skip(item)
            return

        event = item.event
        assert self._backend is not None

        if self._on_result is not None:
            in_progress = event.with_translation(
                TranslationStatus.IN_PROGRESS, target_language=target_lang
            )
            try:
                await self._on_result(in_progress)
            except Exception:
                logger.exception(
                    "on_result callback failed for in_progress segment_id=%s target=%s",
                    item.segment_id,
                    target_lang,
                )

        # Compute prior_context for the live path. Only fires for
        # JA→EN when the B1 knob is > 0 AND the per-meeting deque for
        # this direction is non-empty. Under B2 fragment-gating, the
        # utterance text must also look fragmentary. Anchor is the
        # ACTIVE meeting's history dict, never a stale one
        # (stop/dev_reset pops it).
        prior_context = self._resolve_prior_context(event.language, target_lang, event.text)

        # Capture the entry epoch so the post-await check can detect a
        # reset that fired while the backend call was in flight.
        entry_epoch = item.bind_epoch

        translate_start = time.monotonic()
        try:
            translated_text = await asyncio.wait_for(
                self._backend.translate(
                    text=event.text,
                    source_language=event.language,
                    target_language=target_lang,
                    prior_context=prior_context,
                    meeting_id=self._active_meeting_id,
                ),
                timeout=self._timeout,
            )
            if not _translation_matches_target_language(translated_text, target_lang):
                logger.warning(
                    "Worker %d wrong-script translation for segment_id=%s target=%s; retrying once",
                    worker_id,
                    item.segment_id,
                    target_lang,
                )
                translated_text = await asyncio.wait_for(
                    self._backend.translate(
                        text=event.text,
                        source_language=event.language,
                        target_language=target_lang,
                        prior_context=None,
                        meeting_id=self._active_meeting_id,
                    ),
                    timeout=self._timeout,
                )
                if not _translation_matches_target_language(translated_text, target_lang):
                    logger.warning(
                        "Worker %d wrong-script translation persisted for segment_id=%s target=%s",
                        worker_id,
                        item.segment_id,
                        target_lang,
                    )
                    await self._record_retryable_failure(item, target_lang, "wrong_script")
                    if self._on_result is not None:
                        failed = event.with_translation(
                            TranslationStatus.FAILED, target_language=target_lang
                        )
                        await self._on_result(failed)
                    return
        except SourceLanguageMismatch as exc:
            # Terminal rejection - text doesn't match its declared source
            # language in a way translation can't recover from (romaji-of-
            # Japanese tagged as en, Hangul-as-en, etc.). Write FAILED
            # with a structured reason and do NOT retry.
            logger.info(
                "Worker %d source-language mismatch on segment_id=%s target=%s: %s",
                worker_id,
                item.segment_id,
                target_lang,
                exc.reason,
            )
            if self._on_result is not None:
                failed = event.with_translation(
                    TranslationStatus.FAILED,
                    target_language=target_lang,
                    reason=f"source_language_mismatch:{exc.reason}",
                )
                await self._on_result(failed)
            return
        except TimeoutError:
            logger.warning(
                "Worker %d timeout (%.1fs) on segment_id=%s target=%s",
                worker_id,
                self._timeout,
                item.segment_id,
                target_lang,
            )
            await self._record_retryable_failure(item, target_lang, "timeout")
            if self._on_result is not None:
                failed = event.with_translation(
                    TranslationStatus.FAILED, target_language=target_lang
                )
                await self._on_result(failed)
            return
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "Worker %d translation error on segment_id=%s target=%s",
                worker_id,
                item.segment_id,
                target_lang,
            )
            await self._record_retryable_failure(item, target_lang, "backend_error")
            if self._on_result is not None:
                failed = event.with_translation(
                    TranslationStatus.FAILED, target_language=target_lang
                )
                await self._on_result(failed)
            return

        if item.cancelled:
            logger.debug(
                "Worker %d: segment_id=%s target=%s cancelled post-translate, skip",
                worker_id,
                item.segment_id,
                target_lang,
            )
            await self._emit_skip(item)
            return

        # Post-await epoch re-check. Item was valid when the backend
        # call started but could have raced with a dev_reset mid-call
        # (same meeting_id, new epoch); skip the result rather than
        # deliver it or pollute the fresh history.
        if entry_epoch != self._bind_epoch:
            logger.debug(
                "Worker %d dropping completed translation for segment_id=%s "
                "(entry epoch %d → current %d)",
                worker_id,
                item.segment_id,
                entry_epoch,
                self._bind_epoch,
            )
            await self._emit_skip(item)
            return

        translate_ms = (time.monotonic() - translate_start) * 1000
        logger.info(
            "Worker %d translated segment_id=%s target=%s in %.0fms (%d→%d chars)",
            worker_id,
            item.segment_id,
            target_lang,
            translate_ms,
            len(event.text),
            len(translated_text),
        )

        # Append to per-meeting history only after a successful,
        # still-in-generation call - never for timeouts, cancellations,
        # or epoch-stale results.
        self._append_live_history(event.language, target_lang, event.text, translated_text)

        if self._on_result is not None:
            done = event.with_translation(
                TranslationStatus.DONE, text=translated_text, target_language=target_lang
            )
            if done.translation is not None:
                done.translation.completed_at = time.monotonic()
            try:
                await self._on_result(done)
            except Exception:
                logger.exception(
                    "on_result callback failed for done segment_id=%s target=%s",
                    item.segment_id,
                    target_lang,
                )
