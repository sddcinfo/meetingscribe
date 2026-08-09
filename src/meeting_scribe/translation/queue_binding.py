"""TranslationQueue meeting-binding + lifecycle methods (extracted from queue.py).

``_QueueMixin`` is inherited by TranslationQueue; methods reach sibling methods
and instance state via the MRO.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    pass

logger = logging.getLogger("meeting_scribe.translation.queue")


from meeting_scribe.translation.queue_helpers import _parse_context_directions


class _QueueMixin:
    def bind_meeting(
        self,
        meeting_id: str | None,
        *,
        history_maxlen: int = 0,
        fragment_gated: bool = False,
        context_directions: str | list[str] | tuple[str, ...] = "ja:en",
    ) -> None:
        """Bind (or unbind) the queue to a specific meeting.

        Side effects:
          * Increments ``_bind_epoch`` - always, even when rebinding to
            the same ``meeting_id``.  This is the generation token
            ``_translate_one`` uses to drop stale items (pre-flight
            and post-await); relying on ``meeting_id`` equality alone
            is insufficient because ``dev_reset_meeting`` keeps the
            same id across the reset.
          * When ``meeting_id`` is not ``None`` and no history dict
            exists yet, creates one with a bounded deque per direction
            sized by ``history_maxlen``.  When ``meeting_id`` is
            ``None``, the dict is left in place (``clear_meeting`` is
            the explicit cleanup API); unbinding is cheap, clearing
            takes a deliberate call.

        Called from ``start_meeting``, ``_stop_meeting_locked`` (unbind
        after flush), and ``dev_reset_meeting`` (bind → clear → rebind
        same id to cycle the epoch).
        """
        from collections import deque

        self._active_meeting_id = meeting_id
        self._bind_epoch += 1
        if history_maxlen and history_maxlen > 0:
            self._live_history_maxlen = history_maxlen
        # Fragment-gating is a per-meeting preference so operators can
        # flip it without a process restart by rebinding (dev-reset,
        # meeting start). Default stays off - B2 turns it on via
        # config.
        self._fragment_gated = bool(fragment_gated)
        self._live_context_directions = _parse_context_directions(context_directions)

        if meeting_id is not None and meeting_id not in self._live_history:
            # Lazily create the meeting's direction map so both JA→EN
            # and EN→JA can accumulate independent histories. Each
            # inner deque uses the maxlen captured above.
            self._live_history[meeting_id] = {}

        if meeting_id:
            logger.info(
                "Translation queue bound to meeting %s (epoch=%d, history_maxlen=%d)",
                meeting_id,
                self._bind_epoch,
                self._live_history_maxlen,
            )
        else:
            logger.info(
                "Translation queue unbound (no active meeting, epoch=%d)",
                self._bind_epoch,
            )
        # ``deque`` is imported lazily inside the function to keep the
        # top-level import surface small; exactly as inside __init__.
        _ = deque  # silence unused-import lints if any linter cares

    def clear_meeting(self, meeting_id: str) -> None:
        """Drop the per-meeting history dict for ``meeting_id``.

        Also increments ``_bind_epoch`` so any in-flight item stamped
        with the pre-clear epoch is dropped by the post-await check
        inside ``_translate_one`` - if we bumped the epoch only on
        ``bind_meeting`` the clear-then-rebind-same-id flow in
        ``dev_reset_meeting`` would have a one-increment window where
        leaked items could still match.
        """
        self._live_history.pop(meeting_id, None)
        self._bind_epoch += 1
        logger.info(
            "Translation queue cleared meeting %s history (epoch=%d)",
            meeting_id,
            self._bind_epoch,
        )

    # Alias for the older ``set_active_meeting_id`` name; both point
    # at the same ``bind_meeting`` behaviour.
    def set_active_meeting_id(self, meeting_id: str | None) -> None:
        self.bind_meeting(meeting_id)

    # Fragment gating for the live context window. Short affirmatives
    # ("はい", "そうですね", "OK") don't benefit from context and they
    # are the LRU cache's best customers. Routing context through them
    # just bypasses the cache for no quality win. When
    # ``live_translate_context_fragment_gated`` is on, we only attach
    # ``prior_context`` to utterances that look fragmentary - short OR
    # ending in a Japanese particle where the ASR likely trailed off
    # mid-sentence. Keeps the 15-20% cache hit rate on short
    # affirmatives (see ``backends/translate_vllm.py:99-107``).
    _JA_FRAGMENT_PARTICLES: tuple[str, ...] = ("の", "が", "で", "に", "って", "を")

    @classmethod
    def _looks_like_fragment(cls, text: str) -> bool:
        """Cheap heuristic: short OR trails off with a bare particle."""
        t = (text or "").strip()
        if len(t) < 12:
            return True
        return t.endswith(cls._JA_FRAGMENT_PARTICLES)

    def _resolve_prior_context(
        self, source_lang: str, target_lang: str, text: str = ""
    ) -> list[tuple[str, str]] | None:
        """Direction-gated rolling context for the live translate path.

        Returns ``None`` unless ALL of:
          * the queue is bound to an active meeting;
          * direction is enabled by ``context_directions`` at meeting
            bind time;
          * the live context-window knob
            ``self._live_history_maxlen`` is > 0;
          * the per-meeting deque for this direction is non-empty;
          * fragment-gating is either off (``self._fragment_gated`` =
            False) or the utterance looks fragmentary.
        """
        if self._active_meeting_id is None:
            return None
        if self._live_history_maxlen <= 0:
            return None
        if (source_lang, target_lang) not in self._live_context_directions:
            return None
        if self._fragment_gated and not self._looks_like_fragment(text):
            return None

        per_meeting = self._live_history.get(self._active_meeting_id)
        if not per_meeting:
            return None
        deque_ = per_meeting.get((source_lang, target_lang))
        if not deque_:
            return None
        return list(deque_)

    def _append_live_history(
        self,
        source_lang: str,
        target_lang: str,
        source_text: str,
        translated_text: str,
    ) -> None:
        """Record one successful (source, translation) pair into the
        active meeting's direction deque.

        No-op when the live context window is off or the direction is
        not enabled by ``context_directions`` - the history is only
        exercised by directions that read it, so leaving other
        directions empty is the cheap default.  No-op when the queue is
        not bound to a meeting.
        """
        from collections import deque

        if self._active_meeting_id is None:
            return
        if self._live_history_maxlen <= 0:
            return
        if (source_lang, target_lang) not in self._live_context_directions:
            return
        if not source_text or not translated_text:
            return
        per_meeting = self._live_history.setdefault(self._active_meeting_id, {})
        direction_deque = per_meeting.get((source_lang, target_lang))
        if direction_deque is None:
            direction_deque = deque(maxlen=self._live_history_maxlen)
            per_meeting[(source_lang, target_lang)] = direction_deque
        direction_deque.append((source_text, translated_text))

    def cancel(self, segment_id: str) -> None:
        """Cancel any pending (not yet started) translation for *segment_id*.

        Cancelled items emit a ``status="skipped"`` terminal event when
        a worker picks them up.
        """
        cancelled_count = 0
        for item in self._items:
            if item.segment_id == segment_id and not item.started:
                item.cancelled = True
                cancelled_count += 1
        if cancelled_count:
            logger.debug(
                "Cancelled %d pending item(s) for segment_id=%s",
                cancelled_count,
                segment_id,
            )

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _logical_size(self) -> int:
        """Count non-cancelled items still in the queue."""
        return sum(1 for it in self._items if not it.cancelled)

    def is_idle(self) -> bool:
        """Return True if no items are pending or in progress."""
        return self._logical_size() == 0 and self._pending_merge is None

    def active_count(self) -> int:
        """Return the number of items currently being translated (workers busy).

        Used by ``meeting-scribe drain`` to gate the model-unload step:
        the drain must block until every in-flight translation has either
        completed, failed, or been cancelled.
        """
        return sum(1 for it in self._items if it.started and not it.cancelled)

    def pending_count(self) -> int:
        """Return the number of queued items that have not yet started.

        Counts cancelled items too - a cancelled item still has to be
        picked up by a worker to emit its skip callback.  Drain waits
        on that callback before considering the queue empty.
        """
        return sum(1 for it in self._items if not it.started)

    def merge_gate_held(self) -> bool:
        """Return True iff the merge gate is holding a final event.

        The held event hasn't reached the queue yet; drain has to either
        flush it (preferred - see ``flush_merge_gate()``) or wait for the
        next submit to push it through.
        """
        return self._pending_merge is not None

    def stats(self) -> dict[str, int]:
        """Process-lifetime per-stage counters for observability.

        ``queued`` items entered the queue, ``dropped`` whole items were shed by
        backpressure, ``baseline_persisted`` baseline targets were rescued to the
        durable failed-backlog before a drop, and ``retried`` retryable failures
        were durably recorded. Cheap snapshot; safe to read from a status route.
        """
        return {
            "queued": self._stat_enqueued,
            "dropped": self._stat_dropped,
            "baseline_persisted": self._stat_baseline_persisted,
            "retried": self._stat_retried,
            "pending": self.pending_count(),
            "active": self.active_count(),
        }

    def is_paused(self) -> bool:
        """Return True iff intake is currently paused."""
        return self._paused

    def pause(self) -> None:
        """Gate new intake.  Idempotent.

        Called by ``meeting-scribe pause-translation`` before a model
        swap so new ASR output doesn't queue behind the about-to-unload
        backend.  Already-queued + in-flight items continue normally
        - use ``drain`` to wait them out.
        """
        if self._paused:
            return
        self._paused = True
        logger.info("Translation queue intake paused")

    def resume(self) -> None:
        """Re-open intake.  Idempotent."""
        if not self._paused:
            return
        self._paused = False
        logger.info("Translation queue intake resumed")

    async def _record_retryable_failure(self, item, target_lang: str, kind: str) -> None:
        """Durably record a retryable translation failure for later replay.

        Called from ``_translate_one`` before it emits the FAILED result, so a
        backend outage that drops every segment leaves a durable trail the
        replay supervisor can re-drive once inference really works again.
        Guards on a bound meeting (no attribution target otherwise) and swallows
        any persistence error: losing one failure record is bad, but a crashed
        translate worker is worse.
        """
        meeting_id = self._active_meeting_id
        if not meeting_id:
            return
        try:
            from meeting_scribe.translation.failed_backlog import record_retryable_failure

            await record_retryable_failure(
                meeting_id=meeting_id,
                event=item.event,
                target_lang=target_lang,
                kind=kind,
                is_baseline=target_lang in item.baseline_targets,
            )
            self._stat_retried += 1
        except Exception:
            logger.exception(
                "failed to persist retryable translation failure seg=%s target=%s",
                item.segment_id,
                target_lang,
            )

    # ------------------------------------------------------------------
    # Quiesce + persisted backlog (A4)
    # ------------------------------------------------------------------
