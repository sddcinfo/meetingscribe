"""Slide-translation pipeline methods (extracted from job.py).

The heavy ``_run_pipeline`` / translation methods as ``_PipelineMixin``,
which ``SlideJobRunner`` inherits. Methods operate on instance state set in
``SlideJobRunner.__init__`` and reach sibling methods via the MRO.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path

from meeting_scribe.slides.job_stats import (
    _DeckStats,
    _emit_deck_stats,
    express_batch_threshold,
)
from meeting_scribe.slides.worker import (
    run_partial_translated_render,
    run_reinsert,
    run_translated_pdf_only,
)
from meeting_scribe.util.atomic_io import atomic_write_json

logger = logging.getLogger("meeting_scribe.slides.job")


class _PipelineMixin:
    async def _run_pipeline(
        self,
        meeting_id: str,
        deck_id: str,
        pptx_bytes: bytes,
        source_lang: str,
        target_lang: str,
        skip_language_detection: bool = False,
        content_hash: str | None = None,
        upload_filename: str = "",
        monolingual: bool = False,
    ) -> None:
        """Full pipeline: validate (fast) -> activate -> render + translate.

        For monolingual meetings the translate / reinsert / render-translated
        stages are short-circuited and marked ``skipped`` in the persisted
        meta. The flag is stamped on meta.json at validation so a resumed
        job still skips those stages after a server restart.
        """
        deck_dir = self._deck_dir(meeting_id, deck_id)

        stats = _DeckStats()
        stats.source_lang = source_lang
        stats.target_lang = target_lang
        self._deck_stats[deck_id] = stats
        # At most one pipeline runs at a time (behind _current_task); record
        # its deck so in_flight() + the per-slide stats lookup resolve without
        # reading any meeting-keyed cursor state. Cleared in the finally block.
        self._running_deck_id = deck_id

        try:
            # ── Stage 1: Fast validation (< 1 second) ───────────
            await self._broadcast_fn(
                {
                    "type": "slide_job_progress",
                    "deck_id": deck_id,
                    "stage": "validating",
                    "progress": None,
                }
            )

            from meeting_scribe.slides.worker import (
                run_extract_text,
                run_render_originals,
                run_validate,
            )

            meta = await run_validate(pptx_bytes, deck_dir)
            meta["deck_id"] = deck_id

            if self._cancelled:
                self._cleanup_deck(meeting_id, deck_id, was_active=False)
                return

            source_path = deck_dir / "source.pptx"
            if not source_path.exists():
                source_path.write_bytes(pptx_bytes)

            # ── Activate deck IMMEDIATELY after validation ───────
            # Viewers see the deck right away. Slides render progressively.
            # This runs for the LIVE meeting: activate ONLY this meeting's
            # state (+ bump its version) so a concurrent past-meeting review
            # cannot perturb the count/cursor a viewer just adopted.
            self._write_active_deck_id(meeting_id, deck_id)
            version = self._activate_state(meeting_id, deck_id, meta)

            await self._broadcast_fn(
                {
                    "type": "slide_deck_changed",
                    "meeting_id": meeting_id,
                    "deck_id": deck_id,
                    "slide_state_version": version,
                    "current_slide_index": 0,
                    "total_slides": meta.get("total_slides", 0),
                }
            )

            # Old decks are intentionally NOT deleted - they remain
            # selectable from the deck switcher for the rest of the meeting
            # AND for past-meeting review. The active_deck_id pointer is
            # what changes; everything else stays on disk.
            #
            # Stamp the content_hash on the new deck's meta as soon as we
            # have it so the cache-hit path on subsequent uploads can find
            # this deck before it finishes processing.
            if content_hash or upload_filename or monolingual:
                try:
                    meta_path = deck_dir / "meta.json"
                    if meta_path.exists():
                        m = json.loads(meta_path.read_text())
                        if content_hash:
                            m["content_hash"] = content_hash
                        if upload_filename:
                            m["upload_filename"] = upload_filename
                        if monolingual:
                            # Persist the flag so a resumed job (after a
                            # server restart) still skips the translation
                            # stages. Read back at _run_pipeline reentry.
                            m["monolingual"] = True
                        atomic_write_json(meta_path, m)
                except Exception:
                    logger.debug("Failed to stamp deck metadata", exc_info=True)

            if self._cancelled:
                return

            # ── Instant placeholder: embedded thumbnail (sub-50ms) ─
            # Most PowerPoint/Keynote-saved decks ship with a small preview
            # JPEG at docProps/thumbnail.jpeg. Drop it in as slide_001.png
            # and broadcast a partial-ready event so the popout has something
            # to show before LibreOffice even finishes loading.
            from meeting_scribe.slides.convert import (
                extract_embedded_thumbnail,
                render_first_slide_fast,
            )

            original_dir = deck_dir / "original"
            original_dir.mkdir(parents=True, exist_ok=True)
            thumb_dest = original_dir / "slide_001.png"
            try:
                if extract_embedded_thumbnail(source_path, thumb_dest):
                    logger.info(
                        "Embedded thumbnail used as slide-1 placeholder for deck %s",
                        deck_id,
                    )
                    await self._broadcast_fn(
                        {
                            "type": "slide_partial_ready",
                            "deck_id": deck_id,
                            "kind": "original",
                            "index": 0,
                            "total": meta.get("total_slides", 0),
                            "placeholder": True,
                        }
                    )
            except Exception:
                logger.debug("Thumbnail extraction failed", exc_info=True)

            # ── Express render: real 300 DPI slide-1 via minimal PPTX ─
            # Run a 1-slide LibreOffice render in parallel with the bulk
            # pipeline. ~3-5s cold for any deck size, vs ~25-30s for the
            # full-deck render. Overwrites the placeholder when it lands.
            async def _express_first_slide() -> None:
                if self._cancelled:
                    return
                work = deck_dir / "_express_first"
                ok = await asyncio.to_thread(render_first_slide_fast, source_path, thumb_dest, work)
                if ok and not self._cancelled:
                    await self._broadcast_fn(
                        {
                            "type": "slide_partial_ready",
                            "deck_id": deck_id,
                            "kind": "original",
                            "index": 0,
                            "total": meta.get("total_slides", 0),
                        }
                    )
                # Best-effort cleanup
                if work.exists():
                    shutil.rmtree(work, ignore_errors=True)

            express_first_task = asyncio.create_task(
                _express_first_slide(),
                name=f"express-orig-{deck_id[:8]}",
            )

            # ── Stage 2-3: Render originals + extract text (slow) ─
            await self._broadcast_fn(
                {
                    "type": "slide_job_progress",
                    "deck_id": deck_id,
                    "stage": "rendering_original",
                    "progress": None,
                }
            )

            async def _orig_progress(idx: int, total: int) -> None:
                # Per-slide ready event so popout viewers can refresh JUST
                # the affected slide image as soon as it lands on disk.
                await self._broadcast_fn(
                    {
                        "type": "slide_partial_ready",
                        "deck_id": deck_id,
                        "kind": "original",
                        "index": idx,
                        "total": total,
                    }
                )

            # ── Parallelize: text extraction (~1-2s) finishes long before
            # the LibreOffice bulk render (~25-30s for a 50-slide deck).
            # Kick the render off as a background task and wait on the
            # extraction first so translation can start immediately.
            render_task = asyncio.create_task(
                run_render_originals(deck_dir, progress_broadcast=_orig_progress),
                name=f"render-orig-{deck_id[:8]}",
            )
            try:
                await run_extract_text(deck_dir)
            except Exception:
                logger.exception("Text extraction failed - falling back to render-then-extract")

            # Use whatever total_slides we know already (validation reported
            # it; render hasn't necessarily finished yet). Broadcast a
            # deck_changed event so the popout updates the slide count. Same
            # deck, so carry the CURRENT version/cursor (no re-version: this is
            # a metadata refresh, not a deck/cursor change).
            existing_total = self.total_slides_for(meeting_id)
            _snap = self.get_slide_state(meeting_id)
            await self._broadcast_fn(
                {
                    "type": "slide_deck_changed",
                    "meeting_id": meeting_id,
                    "deck_id": deck_id,
                    "slide_state_version": _snap["slide_state_version"],
                    "current_slide_index": _snap["current_slide_index"],
                    "total_slides": existing_total,
                }
            )

            if self._cancelled:
                if not render_task.done():
                    render_task.cancel()
                return

            # ── Monolingual short-circuit ────────────────────────
            # No translation → skip translate/reinsert/rendering_translated
            # end-to-end. Wait for the bulk render to finish so the deck
            # is fully renderable, mark the skipped stages, and broadcast
            # ``complete`` directly from here.
            if monolingual:
                try:
                    finished_meta = await render_task
                    finished_meta["deck_id"] = deck_id
                    self._update_state_meta(meeting_id, finished_meta)
                except Exception:
                    logger.exception("Bulk render failed")
                    return
                meta_path = deck_dir / "meta.json"
                if meta_path.exists():
                    meta = json.loads(meta_path.read_text())
                meta["monolingual"] = True
                meta["source_lang"] = source_lang
                meta["target_lang"] = ""
                meta["detected_lang"] = source_lang
                meta["stages"]["translating"] = {"status": "skipped"}
                meta["stages"]["reinserting"] = {"status": "skipped"}
                meta["stages"]["rendering_translated"] = {"status": "skipped"}
                meta["stage"] = "complete"
                atomic_write_json(meta_path, meta)
                await self._broadcast_fn(
                    {
                        "type": "slide_job_progress",
                        "deck_id": deck_id,
                        "stage": "complete",
                        "progress": None,
                    }
                )
                _emit_deck_stats(meeting_id=meeting_id, deck_id=deck_id, stats=stats)
                return

            # ── Stage 4: Translate via TranslationQueue ──────────
            text_extract_path = deck_dir / "text_extract.json"
            if not text_extract_path.exists():
                # Wait for the bulk render to finish (it includes extract in
                # the legacy bundled path). If extraction truly failed, bail.
                try:
                    meta = await render_task
                    meta["deck_id"] = deck_id
                    self._update_state_meta(meeting_id, meta)
                except Exception:
                    logger.exception("Bulk render failed")
                    return
                if not text_extract_path.exists():
                    logger.warning("No text_extract.json - skipping translation")
                    return

            slides_data = json.loads(text_extract_path.read_text())
            all_translations: list[dict] = []
            total_slides = len(slides_data)

            from meeting_scribe.slides.convert import detect_slide_language
            from meeting_scribe.slides.models import SlideText, TextRun

            if skip_language_detection:
                # Caller pinned the language pair (e.g. user override from
                # the UI). Trust it without running detection or swap logic.
                slide_source = source_lang
                slide_target = target_lang
                detected_lang = source_lang
                logger.info(
                    "Slide language pinned by caller: %s→%s (auto-detect skipped)",
                    slide_source,
                    slide_target,
                )
            else:
                # Auto-detect presentation language from extracted text
                detected_slides = [
                    SlideText(
                        index=sd["index"],
                        runs=[
                            TextRun(
                                id=r["id"],
                                slide_index=r["slide_index"],
                                shape_id=r["shape_id"],
                                para_index=0,
                                run_index=0,
                                text=r["text"],
                            )
                            for r in sd.get("runs", [])
                        ],
                    )
                    for sd in slides_data
                ]
                detected_lang = detect_slide_language(detected_slides)
                logger.info(
                    "Detected slide language: %s (meeting pair: %s→%s)",
                    detected_lang,
                    source_lang,
                    target_lang,
                )

                # Pane-by-language alignment: the popout shows lang A on
                # the left and lang B on the right (matches the transcript
                # columns). Each pane needs slides in ITS language. So
                # whichever language the deck is in becomes the source,
                # and we translate to the OTHER language in the pair to
                # populate the other pane.
                #
                # meeting pair (ja, en) → left=JA right=EN
                # deck JA → translate JA→EN (left=original, right=translated)
                # deck EN → translate EN→JA (left=translated, right=original)
                # deck ZH → translate ZH→EN (audience language; the
                # JA pane will render the EN PNG as a fallback
                # since we only have one translation direction)
                slide_source = detected_lang or source_lang
                if slide_source == source_lang:
                    slide_target = target_lang
                elif slide_source == target_lang:
                    slide_target = source_lang
                else:
                    # Deck is in a third language entirely. Translate to
                    # the audience's language; the source-language pane
                    # will fall back to showing the same translated PNGs.
                    slide_target = target_lang
                if slide_source != source_lang or slide_target != target_lang:
                    logger.info(
                        "Slide direction: %s→%s (deck=%s, meeting=%s→%s)",
                        slide_source,
                        slide_target,
                        detected_lang,
                        source_lang,
                        target_lang,
                    )

            meta_path = deck_dir / "meta.json"
            if meta_path.exists():
                meta = json.loads(meta_path.read_text())
            meta["stage"] = "translating"
            meta["source_lang"] = slide_source
            meta["target_lang"] = slide_target
            meta["detected_lang"] = detected_lang
            meta["stages"]["translating"] = {
                "status": "in_progress",
                "progress": "0/" + str(total_slides),
            }
            atomic_write_json(meta_path, meta)

            await self._broadcast_fn(
                {
                    "type": "slide_job_progress",
                    "deck_id": deck_id,
                    "stage": "translating",
                    "progress": f"0/{total_slides}",
                }
            )

            # Translate slides SEQUENTIALLY - one at a time to avoid
            # overloading the shared vLLM instance during a live meeting.
            # Each slide waits 0.3s between requests to let live translation
            # requests get through first (vLLM priority handles the rest).
            #
            # Per-slide express render across the WHOLE deck, batched.
            # Size-adaptive express batching. Pure-size-6 batches force the
            # user to wait for 6 slides + one LO call (~10-15s) before they
            # see anything. We flush tiny batches (1, 2, 3) first so first-
            # paint is fast, then amortize LO startup by grouping 6 per
            # batch in steady state. For a 50-slide deck this adds ~2
            # extra LO calls vs the flat size-6 schedule in exchange for
            # a first translated slide visible in ~3-5s instead of ~15s.
            # Schedule + threshold helper live at module scope so tests
            # can validate the progression without spinning up a SlideJob.
            #
            # The bulk reinsert+render path is now skipped - express batches
            # cover every slide. If a batch fails for any reason we fall
            # back to a single bulk render at the end as a safety net.
            completed = 0
            express_translations: list[dict] = []  # all translations (with _slide tag)
            express_rendered: set[int] = set()  # slide indices already on disk
            express_pending: list[int] = []  # buffered indices awaiting next batch
            express_tasks: list[asyncio.Task] = []
            # Cap concurrent LibreOffice invocations - sized from
            # ``config.slide_render_parallelism`` (default 4). Bench at
            # ``scripts/slide_batch_bench/bench_parallel.py`` showed 2x
            # wall-clock speedup at parallelism=4 on a 50-slide deck;
            # above 4 returns plateau because font cache + disk IO
            # contend. Serializing everything (the old Lock() path)
            # wastes ~19 of the GB10's 20 cores.
            from meeting_scribe.config import ServerConfig as _ServerConfig

            _parallelism = max(1, int(_ServerConfig.from_env().slide_render_parallelism))
            express_sem = asyncio.Semaphore(_parallelism)
            express_batches_fired = 0  # count of batches dispatched so far

            async def translate_slide(slide_data: dict) -> list[dict]:
                nonlocal completed
                runs = slide_data.get("runs", [])
                if not runs:
                    completed += 1
                    return []

                if self._cancelled:
                    return []

                # Brief yield between slides so live translation gets priority
                await asyncio.sleep(0.3)

                result = await self._translate_slide_text(
                    runs,
                    slide_source,
                    slide_target,
                )
                completed += 1

                await self._broadcast_fn(
                    {
                        "type": "slide_job_progress",
                        "deck_id": deck_id,
                        "stage": "translating",
                        "progress": f"{completed}/{total_slides}",
                    }
                )

                if meta_path.exists():
                    m = json.loads(meta_path.read_text())
                    m["stages"]["translating"]["progress"] = f"{completed}/{total_slides}"
                    atomic_write_json(meta_path, m)

                return result

            async def _express_render_batch(slide_indices: list[int]) -> None:
                """Render a BATCH of translated slides via one LO call.

                Builds a minimal PPTX containing only the requested slide
                positions, runs LibreOffice once, splits the resulting
                PDF into per-slide PNGs. Throttled by ``express_sem``
                (default 4 concurrent) to avoid font-cache + disk-IO
                contention while still using the GB10's extra cores -
                serial renders were leaving ~19 of 20 cores idle.
                """
                if self._cancelled or not slide_indices:
                    return
                async with express_sem:
                    fresh = [i for i in slide_indices if i not in express_rendered]
                    if not fresh:
                        return
                    # Snapshot translations for the targeted slides
                    targets = set(fresh)
                    tr_for_batch = [t for t in express_translations if t.get("_slide") in targets]
                    if not tr_for_batch:
                        return
                    clean = [{"id": t["id"], "translated": t["translated"]} for t in tr_for_batch]
                    try:
                        rendered = await run_partial_translated_render(
                            pptx_bytes,
                            clean,
                            sorted(fresh),
                            deck_dir / "translated",
                        )
                    except Exception:
                        logger.exception("Express batch render failed for slides %s", sorted(fresh))
                        return
                    for idx in rendered:
                        express_rendered.add(idx)
                        await self._broadcast_fn(
                            {
                                "type": "slide_partial_ready",
                                "deck_id": deck_id,
                                "kind": "translated",
                                "index": idx,
                                "total": total_slides,
                            }
                        )

            def _flush_express_batch(force: bool = False) -> None:
                """Fire an express batch render if buffer has reached the
                current threshold (or force=True for the final flush).
                Schedules as a background task so the translation loop
                keeps pulling from vLLM."""
                nonlocal express_batches_fired
                if not express_pending:
                    return
                threshold = express_batch_threshold(express_batches_fired)
                if not force and len(express_pending) < threshold:
                    return
                batch = list(express_pending)
                express_pending.clear()
                express_batches_fired += 1
                express_tasks.append(
                    asyncio.create_task(
                        _express_render_batch(batch),
                        name=f"express-{deck_id[:8]}-batch{len(express_tasks)}",
                    )
                )

            # Sequential per-slide translation. Every translated slide gets
            # buffered into the pending express batch; once the batch hits
            # EXPRESS_BATCH_SIZE, fire it as a background render. Slides
            # stream in continuously instead of waiting for one big render
            # at the end.
            for slide_pos, sd in enumerate(slides_data):
                if self._cancelled:
                    break
                try:
                    result = await translate_slide(sd)
                    all_translations.extend(result)
                    if result:
                        for r in result:
                            express_translations.append({**r, "_slide": sd["index"]})
                        express_pending.append(sd["index"])
                        _flush_express_batch(force=False)
                except Exception as exc:
                    logger.warning("Slide translation error: %s", exc)

            # Final flush - anything left in the buffer goes out as one
            # last batch (probably smaller than EXPRESS_BATCH_SIZE).
            _flush_express_batch(force=True)

            # Wait for all batches to finish so the journal+UI reflect the
            # complete render before we mark the job complete.
            if express_tasks:
                await asyncio.gather(*express_tasks, return_exceptions=True)

            if self._cancelled:
                return

            if meta_path.exists():
                meta = json.loads(meta_path.read_text())
            meta["stages"]["translating"] = {
                "status": "done",
                "progress": f"{total_slides}/{total_slides}",
            }
            atomic_write_json(meta_path, meta)

            if not all_translations:
                logger.info("No translations produced - skipping reinsert")
                meta["stage"] = "complete"
                meta["completed_at"] = datetime.now(UTC).isoformat()
                meta["stages"]["reinserting"] = {"status": "skipped"}
                meta["stages"]["rendering_translated"] = {"status": "skipped"}
                atomic_write_json(meta_path, meta)
                # Don't strand the bulk-render task on the early return.
                try:
                    await render_task
                except Exception:
                    pass
                return

            # ── Stage 5-6: Sandboxed reinsert + render (FALLBACK) ─
            # Express batches above already cover every successfully
            # translated slide. The bulk reinsert+render only runs as a
            # safety net when one or more batches failed (some indices
            # missing from express_rendered).
            translated_slide_indices: set[int] = {
                s for t in express_translations if isinstance((s := t.get("_slide")), int)
            }
            missing = sorted(translated_slide_indices - express_rendered)

            # Always make sure the original render task has finished before
            # we exit (its PDF output is what the popout serves). Doesn't
            # block translated slide visibility - those are already on disk.
            try:
                render_meta = await render_task
                if render_meta:
                    render_meta["deck_id"] = deck_id
                    self._update_state_meta(meeting_id, render_meta)
            except Exception:
                logger.exception("Bulk render of originals failed (translation continued)")

            if not missing:
                # Express covered everything. Mark stages done and bail.
                if meta_path.exists():
                    meta = json.loads(meta_path.read_text())
                meta["stage"] = "complete"
                meta["completed_at"] = datetime.now(UTC).isoformat()
                meta["stages"]["reinserting"] = {"status": "skipped_express"}
                meta["stages"]["rendering_translated"] = {
                    "status": "done",
                    "progress": f"{len(express_rendered)}/{total_slides}",
                }
                atomic_write_json(meta_path, meta)
                await self._broadcast_fn(
                    {
                        "type": "slide_job_progress",
                        "deck_id": deck_id,
                        "stage": "complete",
                        "progress": None,
                    }
                )
                logger.info(
                    "Slide job %s completed via express batches (%d/%d slides)",
                    deck_id,
                    len(express_rendered),
                    total_slides,
                )

                # Post-express PDF finalizer. The express path produces
                # per-slide PNGs but never emits the deck-level
                # translated.pptx / translated/original.pdf the downloads
                # UI advertises. Fire it in the background so it doesn't
                # delay the "complete" handoff to viewers - a follow-up
                # LO render (~5-15s on a 50-slide deck) just makes the
                # download row light up a beat later.
                # Track the finalizer so cancel/delete can quiesce it before
                # the meeting dir is removed (it writes the translated PDF /
                # pptx into the deck tree).
                self._track_detached(
                    asyncio.create_task(
                        self._finalize_translated_pdf(
                            deck_id, deck_dir, pptx_bytes, all_translations
                        ),
                        name=f"trans-pdf-{deck_id[:8]}",
                    )
                )
                return

            logger.warning(
                "Express batches missed %d slide(s) %s - running bulk reinsert as fallback",
                len(missing),
                missing,
            )
            await self._broadcast_fn(
                {
                    "type": "slide_job_progress",
                    "deck_id": deck_id,
                    "stage": "reinserting",
                    "progress": None,
                }
            )

            async def _trans_progress(idx: int, total: int) -> None:
                # Skip slides already broadcast by the express lane to avoid
                # redundant client refreshes (the PNGs are equivalent).
                if idx in express_rendered:
                    return
                await self._broadcast_fn(
                    {
                        "type": "slide_partial_ready",
                        "deck_id": deck_id,
                        "kind": "translated",
                        "index": idx,
                        "total": total,
                    }
                )

            meta = await run_reinsert(
                pptx_bytes,
                all_translations,
                deck_dir,
                progress_broadcast=_trans_progress,
            )
            self._update_state_meta(meeting_id, meta)

            # Make sure no express-render tasks are still pending (they may
            # have been overtaken by the bulk render, which is fine).
            if express_tasks:
                for t in express_tasks:
                    if not t.done():
                        t.cancel()
            if express_first_task and not express_first_task.done():
                express_first_task.cancel()

            await self._broadcast_fn(
                {
                    "type": "slide_job_progress",
                    "deck_id": deck_id,
                    "stage": "complete",
                    "progress": None,
                }
            )

            logger.info("Slide job %s completed successfully", deck_id)

        except asyncio.CancelledError:
            logger.info("Slide job %s cancelled", deck_id)
            # Only clean up if this deck was never made this meeting's active
            # deck (a newer upload may already have superseded it in memory).
            if self._in_memory_deck_id(meeting_id) != deck_id:
                self._cleanup_deck(meeting_id, deck_id, was_active=False)
            raise

        except Exception:
            logger.exception("Slide job %s failed", deck_id)
            meta_path = deck_dir / "meta.json"
            if meta_path.exists():
                try:
                    meta = json.loads(meta_path.read_text())
                    meta["error"] = "Pipeline failed (see server logs)"
                    atomic_write_json(meta_path, meta)
                except Exception:
                    pass  # meta corrupt or unwritable - original failure already logged above

        finally:
            # Flush per-deck stats regardless of completion / cancel /
            # failure so drain + analysis always see an exit row.
            # Pull slides_total from the meta if available.
            final_stats = self._deck_stats.pop(deck_id) if deck_id in self._deck_stats else None
            if final_stats is not None:
                final_stats.finished_at = time.time()
                try:
                    meta_path = deck_dir / "meta.json"
                    if meta_path.exists():
                        meta_doc = json.loads(meta_path.read_text())
                        final_stats.slides_total = int(meta_doc.get("total_slides", 0) or 0)
                except Exception:
                    pass
                _emit_deck_stats(meeting_id=meeting_id, deck_id=deck_id, stats=final_stats)
            # This job is no longer in flight; drop the running-deck marker so a
            # stale id can't leak into in_flight() before the next job starts.
            if self._running_deck_id == deck_id:
                self._running_deck_id = None

    async def _finalize_translated_pdf(
        self,
        deck_id: str,
        deck_dir: Path,
        pptx_bytes: bytes,
        translations: list[dict],
    ) -> None:
        """Post-express finalizer: emit translated.pptx + translated/original.pdf.

        Only the bulk-fallback path produces these deck-level artifacts as
        part of the main pipeline; the express path that handles most
        decks writes per-slide PNGs and exits. The downloads UI advertises
        a "Translated deck (PDF)" entry though, so we need the deck PDF
        to actually be on disk for every translated deck. Runs as a
        background task after the user-facing "complete" broadcast so the
        ~5-15s LO render doesn't gate slide visibility.
        """
        translated_pdf_path = deck_dir / "translated" / "original.pdf"
        if translated_pdf_path.exists():
            return
        if not translations:
            return
        try:
            await run_translated_pdf_only(pptx_bytes, translations, deck_dir)
            logger.info(
                "Slide job %s post-express PDF finalizer wrote translated.pdf",
                deck_id,
            )
        except Exception:
            # Don't surface this as a job failure - the slide pipeline
            # already returned success and the express PNGs are on disk.
            # Worst case the download row stays disabled with the 404 hint.
            logger.exception("Slide job %s post-express PDF finalizer failed", deck_id)

    async def _translate_slide_text(
        self,
        runs: list[dict],
        source_lang: str,
        target_lang: str,
    ) -> list[dict]:
        """Translate a slide's text in ONE vLLM call.

        Concatenates all text runs with numbered markers, translates as a
        single block, then splits back. This is 1 vLLM call per slide
        instead of N calls per run.
        """
        if not runs:
            return []

        stats = self._deck_stats.get(self._running_deck_id or "")
        if stats is not None:
            stats.runs_requested += len(runs)
            stats.slides_with_text += 1

        # Build numbered text block: "1. First text\n2. Second text\n..."
        lines = [f"{i + 1}. {r['text']}" for i, r in enumerate(runs)]
        combined = "\n".join(lines)

        system_prompt = (
            f"Translate the following numbered text items from {source_lang} to {target_lang}. "
            f"Keep the same numbering format. Return ONLY the translated numbered list, "
            f"one item per line. Keep it concise - this is for presentation slides."
        )

        result_text = await self._translate_fn(
            combined,
            source_lang,
            target_lang,
            system_prompt=system_prompt,
            max_tokens=min(1024, 64 * len(runs)),
        )

        if not result_text:
            # Empty model response - every run was effectively a parse
            # failure. Log WARNING so operators see it at service-log
            # level (previously silent at line 565-572).
            if stats is not None:
                stats.parse_failures += len(runs)
            logger.warning(
                "Slide translation empty response: %d runs requested, 0 returned (%s→%s)",
                len(runs),
                source_lang,
                target_lang,
            )
            return []

        results: list[dict] = []
        response_lines = result_text.strip().split("\n")
        returned_ids: set[int] = set()

        import re

        for line in response_lines:
            line = line.strip()
            if not line:
                continue
            match = re.match(r"(\d+)[.)]\s*(.*)", line)
            if match:
                idx = int(match.group(1)) - 1
                translated = match.group(2).strip()
                if 0 <= idx < len(runs) and translated:
                    if idx in returned_ids:
                        # Duplicate ID from the model - count as an
                        # ID-coverage failure. Keep the first occurrence
                        # so downstream behavior is deterministic.
                        if stats is not None:
                            stats.id_coverage_failures += 1
                        continue
                    returned_ids.add(idx)
                    results.append({"id": runs[idx]["id"], "translated": translated})
                else:
                    # Out-of-range index (hallucinated ID) or empty text.
                    if stats is not None:
                        stats.parse_failures += 1
            else:
                # Regex miss - the line wasn't in numbered-list format.
                # This is the single largest source of silent slide skips
                # on the 3.5 production model.
                if stats is not None:
                    stats.parse_failures += 1

        # Missing-ID check: every requested run should appear in the
        # response. Anything missing counts against ID coverage.
        missing = set(range(len(runs))) - returned_ids
        if missing and stats is not None:
            stats.id_coverage_failures += len(missing)

        if stats is not None:
            stats.runs_returned += len(results)

        if missing or (stats is not None and stats.parse_failures):
            # Elevate silent failures to the service log so regressions
            # are visible without grepping the translation-stats JSONL.
            logger.warning(
                "Slide translated with parse/coverage issues: %d/%d runs returned, "
                "%d missing IDs (%s→%s) - see slide-translation-stats.jsonl",
                len(results),
                len(runs),
                len(missing),
                source_lang,
                target_lang,
            )
        else:
            logger.info(
                "Slide translated: %d/%d runs in 1 call",
                len(results),
                len(runs),
            )
        return results
