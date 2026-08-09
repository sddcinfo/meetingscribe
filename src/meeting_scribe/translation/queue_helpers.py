"""Pure translation-queue helpers (extracted from queue.py)."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from meeting_scribe.models import TranscriptEvent

if TYPE_CHECKING:
    pass

logger = logging.getLogger("meeting_scribe.translation.queue")


def _parse_context_directions(
    value: str | list[str] | tuple[str, ...],
) -> set[tuple[str, str]]:
    """Parse ``ja:en,en:ja`` style live-context direction config."""
    if isinstance(value, str):
        raw_parts = value.split(",")
    else:
        raw_parts = list(value)
    parsed: set[tuple[str, str]] = set()
    for raw in raw_parts:
        part = str(raw).strip().lower()
        if not part:
            continue
        if ":" in part:
            src, dst = part.split(":", 1)
        elif ">" in part:
            src, dst = part.split(">", 1)
        elif "-" in part:
            src, dst = part.split("-", 1)
        else:
            logger.warning("Ignoring invalid live translate context direction: %r", raw)
            continue
        src = src.strip()
        dst = dst.strip()
        if not src or not dst or src == dst:
            logger.warning("Ignoring invalid live translate context direction: %r", raw)
            continue
        parsed.add((src, dst))
    return parsed


# ---------------------------------------------------------------------------
# Work item
# ---------------------------------------------------------------------------


@dataclass
class _WorkItem:
    """Internal work item tracked by the queue.

    Under multi-target mode, ``baseline_targets`` and ``optional_targets``
    are a snapshot of demand taken at enqueue time. Mid-meeting listener
    changes only affect FUTURE segments - a segment already in flight
    keeps its frozen target set so the translation result is reproducible
    and backpressure decisions are stable.

    ``revision_id`` matches ``event.revision`` so cancellation by a new
    ASR revision skips the stale in-flight targets cleanly.
    """

    event: TranscriptEvent
    segment_id: str
    revision_id: int = 0
    # Targets that MUST be translated (meeting language_pair - journal,
    # captions, exports). Dropping a baseline target is a loud failure.
    baseline_targets: frozenset[str] = frozenset()
    # Targets added from live listener demand. Droppable under load.
    optional_targets: frozenset[str] = frozenset()
    submitted_at: float = field(default_factory=time.monotonic)
    started: bool = False
    cancelled: bool = False
    # Generation token captured at enqueue time. ``bind_epoch``
    # increments on every ``bind_meeting`` / ``clear_meeting`` call -
    # including the dev-reset rebind where ``meeting_id`` stays the
    # same - so a stale item can be detected even when its
    # ``meeting_id`` still matches the currently-active one. Set at
    # enqueue time inside ``_submit_or_merge`` from the queue's current
    # ``_bind_epoch`` + ``_active_meeting_id``.
    meeting_id: str = ""
    bind_epoch: int = 0


# ---------------------------------------------------------------------------
# Merge gate
# ---------------------------------------------------------------------------

_MERGE_MAX_GAP_MS = 2000  # Adjacent segments must be within 2 seconds


def _can_merge(a: TranscriptEvent, b: TranscriptEvent) -> bool:
    """Determine whether two final segments should be merged before translation.

    Conditions:
    - Both segments are final.
    - Same language.
    - Adjacent in time (gap < 2 seconds).
    - Same speaker (if diarization is available): matching cluster_id or identity.
    """
    if not (a.is_final and b.is_final):
        return False

    # Must be same language (don't merge JA and EN segments).
    if a.language != b.language:
        return False

    # Adjacent in time.
    first, second = (a, b) if a.start_ms <= b.start_ms else (b, a)
    gap_ms = second.start_ms - first.end_ms
    if gap_ms < 0 or gap_ms >= _MERGE_MAX_GAP_MS:
        return False

    # If both have speakers, they must match (by cluster_id or identity).
    if a.speakers and b.speakers:
        sa, sb = a.speakers[0], b.speakers[0]
        if sa.identity and sb.identity:
            if sa.identity != sb.identity:
                return False
        elif sa.cluster_id != sb.cluster_id:
            return False

    return True


def _merge_events(a: TranscriptEvent, b: TranscriptEvent) -> TranscriptEvent:
    """Merge two adjacent segments into one for translation.

    The result keeps the first segment's id/revision/speakers and
    concatenates the text.
    """
    first, second = (a, b) if a.start_ms <= b.start_ms else (b, a)
    return first.model_copy(
        update={
            "text": f"{first.text} {second.text}".strip(),
            "end_ms": second.end_ms,
        },
    )


def _translation_matches_target_language(text: str, target_lang: str) -> bool:
    """Fail closed on obvious wrong-script translations before TTS.

    This is deliberately script-only. Same-script language pairs still rely on
    the translator, but en/ja failures are separable and should be retried or
    dropped before room audio can speak the wrong language.
    """
    if text.rstrip().endswith(f"::{target_lang}"):
        return True
    from meeting_scribe.backends.asr_filters import _detect_language_from_text

    script_lang = _detect_language_from_text(text)
    if script_lang == "unknown":
        return True
    if target_lang == "en":
        if script_lang == "en":
            return True
        # Allow short mixed-script outputs such as product names or test doubles
        # that carry an explicit English marker, but still reject CJK-only
        # translations before they can reach TTS.
        latin = sum(1 for ch in text if ("a" <= ch.lower() <= "z"))
        cjk = sum(1 for ch in text if "\u3040" <= ch <= "\u30ff" or "\u4e00" <= ch <= "\u9fff")
        return latin >= 2 and latin >= cjk
    if target_lang == "ja":
        return script_lang in {"ja", "zh"}
    if target_lang == "zh":
        return script_lang == "zh"
    if target_lang == "ko":
        return script_lang == "ko"
    if target_lang in {"ru", "uk"}:
        return script_lang == "ru"
    if target_lang in {"ar", "th", "hi"}:
        return script_lang == target_lang
    return True


# ---------------------------------------------------------------------------
# Quiesce result (A4)
# ---------------------------------------------------------------------------


@dataclass
class QuiesceResult:
    """Outcome of ``TranslationQueue.quiesce_meeting()``.

    Carries metadata only - the actual backlog items live in
    ``backlog_path`` on disk. Caller MUST read the file if it needs
    item content; never trust the in-memory list (which doesn't exist).
    """

    drained_clean: bool
    backlog_path: Path
    item_count: int
    deferred_post_quiesce: int = 0


# ---------------------------------------------------------------------------
# Translation queue
# ---------------------------------------------------------------------------
