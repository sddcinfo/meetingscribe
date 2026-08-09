"""Per-deck slide-translation stats (extracted from job.py)."""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

logger = logging.getLogger("meeting_scribe.slides.job")


# Per-deck slide-translation stats written as JSONL. Consumed by
# A/B analysis scripts to compare parse-failure rates across
# translation model + response-format variants. Path is user-level
# rather than repo-local so stats survive container rebuilds of the
# scribe service. Eval runs override via the ``slide_stats_dir``
# runtime-config knob so artifacts land under the privacy-gated
# shadow root instead of leaking into the production path.
_DEFAULT_STATS_DIR = Path.home() / ".local" / "share" / "meeting-scribe"
_STATS_FILENAME = "slide-translation-stats.jsonl"

# Size-adaptive express-batch schedule. The first few batches are tiny
# so the user sees a translated slide within ~3-5s of starting a deck;
# once the user is past the first visible batches we amortize LO
# startup by grouping 6 slides per call. Every entry is the number of
# pending slides required to flush one batch - the Nth batch flushed
# uses EXPRESS_BATCH_SCHEDULE[N] if N < len, else EXPRESS_BATCH_STEADY.
EXPRESS_BATCH_SCHEDULE: tuple[int, ...] = (1, 2, 3)
EXPRESS_BATCH_STEADY: int = 6


def express_batch_threshold(batches_fired: int) -> int:
    """Slides required to flush a batch given how many batches have
    already fired. Pure function - safe to unit-test without spinning
    up a SlideJob.
    """
    if batches_fired < len(EXPRESS_BATCH_SCHEDULE):
        return EXPRESS_BATCH_SCHEDULE[batches_fired]
    return EXPRESS_BATCH_STEADY


def _resolve_stats_path() -> Path:
    """Return the current stats JSONL path, honoring runtime_config overrides.

    Read fresh every emission so a SIGHUP mid-eval-run flips the
    destination without a process restart.
    """
    from meeting_scribe import runtime_config as _rc

    override = _rc.get("slide_stats_dir", None)
    base = Path(override).expanduser() if override else _DEFAULT_STATS_DIR
    return base / _STATS_FILENAME


def _emit_deck_stats(*, meeting_id: str, deck_id: str, stats: _DeckStats) -> None:
    """Append one JSON line of deck stats to the slide-translation-stats
    JSONL sink.  Exceptions are swallowed - translation instrumentation
    must never break the slide pipeline.

    The schema here is the contract A/B analysis scripts read, so
    field names and units are load-bearing:
        runs_requested  - total LLM input items across the deck
        runs_returned   - items that survived regex + dedup + ID-in-range
        parse_failures  - regex misses, out-of-range IDs, duplicate IDs,
                          empty-string returns
        id_coverage_failures - requested IDs that never appeared + dupes
        slides_total / slides_with_text - denominators for rate metrics

    Privacy Mode: this row is keyed by meeting_id/deck_id and lives outside
    the meeting tree (under ~/.local/share), so it is skipped for ephemeral
    meetings.
    """
    from meeting_scribe.runtime.ephemeral import is_ephemeral

    if is_ephemeral(meeting_id):
        return
    try:
        stats_path = _resolve_stats_path()
        stats_path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "ts": stats.finished_at or time.time(),
            "started_at": stats.started_at,
            "meeting_id": meeting_id,
            "deck_id": deck_id,
            "model_id": stats.model_id or os.environ.get("SCRIBE_TRANSLATE_VLLM_MODEL", ""),
            "source_lang": stats.source_lang,
            "target_lang": stats.target_lang,
            "slides_total": stats.slides_total,
            "slides_with_text": stats.slides_with_text,
            "runs_requested": stats.runs_requested,
            "runs_returned": stats.runs_returned,
            "parse_failures": stats.parse_failures,
            "id_coverage_failures": stats.id_coverage_failures,
            "used_json_schema": stats.used_json_schema,
            "wall_seconds": ((stats.finished_at or time.time()) - stats.started_at),
        }
        with stats_path.open("a") as f:
            f.write(json.dumps(record) + "\n")
    except Exception:
        logger.exception("Failed to emit slide-translation-stats for deck %s", deck_id)


class _DeckStats:
    """Mutable per-deck translation stats tracked during a slide job.

    Fields:
        runs_requested: total text runs sent to the LLM across all slides.
        runs_returned: total text runs the response parser reconstructed.
        parse_failures: lines in the LLM response that failed the numbered-
            list regex (``N. translated text``).  Today's parser at
            ``_translate_slide_text`` silently skips these lines, which is
            the #1 source of "slide translation stopped halfway" UX bugs.
        id_coverage_failures: slides where the set of run IDs returned
            didn't exactly match the set of runs requested (dupes, missing,
            hallucinated IDs).  Bumped by the ``slide_use_json_schema``
            path's post-parse validation.
        slides_total / slides_with_text: denominators for the rate metrics.
        started_at / finished_at: wall-clock bracketing for the deck.
        model_id / source_lang / target_lang: copied from the job context
            so the A/B analysis can key on them.
    """

    __slots__ = (
        "finished_at",
        "id_coverage_failures",
        "model_id",
        "parse_failures",
        "runs_requested",
        "runs_returned",
        "slides_total",
        "slides_with_text",
        "source_lang",
        "started_at",
        "target_lang",
        "used_json_schema",
    )

    def __init__(self) -> None:
        self.runs_requested: int = 0
        self.runs_returned: int = 0
        self.parse_failures: int = 0
        self.id_coverage_failures: int = 0
        self.slides_total: int = 0
        self.slides_with_text: int = 0
        self.started_at: float = time.time()
        self.finished_at: float | None = None
        self.model_id: str = ""
        self.source_lang: str = ""
        self.target_lang: str = ""
        self.used_json_schema: bool = False
