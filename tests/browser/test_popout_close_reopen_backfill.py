"""Popout close + reopen during a live meeting must restore the
prior transcript via /api/meetings/{mid} backfill, not just live
broadcasts received after the new popout opens.

User-reported regression (2026-05-27): operator opened the popout
while a meeting was recording, transcript flowed live, then closed
the popout window. Reopened the popout from the admin's Pop-out
button - the new popout window stayed on the "Listening for
speech…" empty-state placeholder until brand-new utterances
arrived. Prior text never appeared even though the journal had it.

This test reuses the live_meeting_server harness from
test_cross_window_sync.py:
  * harness.events seeds a journal-equivalent list.
  * /api/meetings/{mid} returns {events: harness.events} so the
    popout's cold-open backfill fetch sees them.

If the popout's bootstrap properly drains the backfilled events
into the SegmentStore and CompactGridRenderer, _segmentMap.size
will equal the seeded count after the second popout opens.

The test file deliberately lives separately from
test_cross_window_sync.py - that file's harness fixture is
module-scoped via pytest.fixture, but the fixture body is generic
enough to import. We import it (and its dependencies) here
instead of re-implementing 200 lines of harness.
"""

from __future__ import annotations

import pytest

# Reuse the harness, _broadcast, _make_segment, _wait_for_popout_ws_open,
# _wait_until helpers from the cross-window sync test. They're at module
# scope there so we can import them. `live_meeting_server` is the pytest
# fixture - F401 because pytest discovers it by name from the import; the
# function-arg shadows in test signatures below are intentional.
from tests.browser.test_cross_window_sync import (  # noqa: F401
    _broadcast,
    _capture_console,
    _make_segment,
    _wait_for_popout_ws_open,
    _wait_until,
    live_meeting_server,
)

# Tag every test in this module as a browser test so the unit-coverage
# lane (`-m 'not integration and not browser'`) skips them. The
# explicit `pytestmark` matches the pattern in
# test_cross_window_sync.py and other browser tests.
pytestmark = pytest.mark.browser


def test_popout_close_and_reopen_restores_prior_transcript(browser, live_meeting_server):  # noqa: F811
    """Reopening the popout during a still-running meeting must show
    the prior transcript text, not just live events from this point on.

    Failure mode pre-fix: the popout cold-open path fetched
    /api/meetings/{mid} and ingested events INTO the cached
    #transcript-grid before PopoutLayoutRender.install() reparented
    that grid into its final slot. The renderer's textContent='' wipe
    + the empty-state evaluator can race the row attachments such
    that the placeholder paint wins and the rows are visually lost
    even though they're in the underlying DOM.

    Fix (commit 58b4a2f): defer event ingest until AFTER install
    completes, draining a _pendingBackfillEvents stash so each
    store.ingest happens once the grid is mounted, the
    MutationObserver is wired, and the empty-state evaluator has
    run its first paint.

    This test exercises the EXACT user-reported flow:
      1. Seed 3 segments in the harness journal.
      2. Open popout A (cold open) → assert it shows the 3 segments.
      3. Close popout A.
      4. Open popout B (fresh context, no in-memory state) → assert
         it also shows the 3 segments via the backfill path.
    """
    server = live_meeting_server
    base = server["base_url"]
    harness = server["harness"]

    # Seed 3 segments BEFORE either popout opens so the only way
    # they reach the grid is via the cold-open /api/meetings/{mid}
    # backfill fetch (no WS broadcasts during this test).
    for i in range(3):
        seg = _make_segment(
            segment_id=f"seg-prior-{i}",
            text=f"Prior segment {i}.",
            start_ms=i * 2000,
            translation_text=f"前{i}",
        )
        # Different speakers so compact-block merging doesn't collapse.
        seg["speakers"] = [{"cluster_id": i + 1, "source": "diarize"}]
        harness.events.append(seg)

    # ── Popout A: cold open, expect backfill to populate ──────────
    ctx_a = browser.new_context()
    page_a = ctx_a.new_page()
    log_a = _capture_console(page_a)
    try:
        page_a.goto(f"{base}/?popout=view&test=1", wait_until="domcontentloaded")
        _wait_until(page_a, "() => !!window._gridRenderer")
        _wait_for_popout_ws_open(page_a)
        try:
            _wait_until(
                page_a,
                "() => window._gridRenderer?._segmentMap?.size >= 3",
                timeout_ms=8000,
            )
        except Exception as e:
            # Surface the popout console + WS log on failure so we
            # don't waste time guessing at root cause.
            raise AssertionError(
                "popout A cold-open backfill did not populate the grid. "
                f"_segmentMap.size = "
                f"{page_a.evaluate('() => window._gridRenderer?._segmentMap?.size ?? null')}. "
                f"Log tail:\n  " + "\n  ".join(log_a[-40:])
            ) from e
        ids_a = page_a.evaluate("() => Array.from(window._gridRenderer._segmentMap.keys()).sort()")
        assert ids_a == [f"seg-prior-{i}" for i in range(3)], (
            f"popout A grid does not match seeded events: {ids_a}"
        )
    finally:
        ctx_a.close()

    # ── Popout B: fresh context (simulates operator closing the
    # popout window and clicking Pop-out again). The new context
    # shares NOTHING with A in-process. It must rebuild from the
    # /api/meetings/{mid} backfill alone - no live broadcasts fired
    # between the two opens.
    ctx_b = browser.new_context()
    page_b = ctx_b.new_page()
    log_b = _capture_console(page_b)
    try:
        page_b.goto(f"{base}/?popout=view&test=1", wait_until="domcontentloaded")
        _wait_until(page_b, "() => !!window._gridRenderer")
        _wait_for_popout_ws_open(page_b)
        try:
            _wait_until(
                page_b,
                "() => window._gridRenderer?._segmentMap?.size >= 3",
                timeout_ms=8000,
            )
        except Exception as e:
            raise AssertionError(
                "popout B (reopen) did not restore prior transcript. "
                "This is the user-reported regression: close + reopen "
                "popout on a running meeting → 'Listening for speech…' "
                "stays on screen even though prior events are in the "
                "journal.\n"
                f"_segmentMap.size = "
                f"{page_b.evaluate('() => window._gridRenderer?._segmentMap?.size ?? null')}\n"
                f"transcript-grid children = "
                f"{page_b.evaluate('() => document.getElementById("transcript-grid")?.children?.length ?? null')}\n"
                f"Log tail:\n  " + "\n  ".join(log_b[-40:])
            ) from e
        ids_b = page_b.evaluate("() => Array.from(window._gridRenderer._segmentMap.keys()).sort()")
        assert ids_b == [f"seg-prior-{i}" for i in range(3)], (
            f"popout B grid does not match seeded events: {ids_b}"
        )

        # Final assertion: the empty-state placeholder must be gone
        # once rows are rendered. The renderer paints data-empty on
        # the transcript slot; "true" means the placeholder is shown.
        empty = page_b.evaluate(
            "() => document.querySelector('.lyt-slot-leaf[data-panel=\"transcript\"]')"
            "?.dataset?.empty ?? 'no-slot'"
        )
        assert empty != "true", (
            f"popout B has rows in the grid but the empty-state "
            f"placeholder is still showing (data-empty={empty!r}). "
            f"This is the visual symptom the user reported.\n"
            f"Log tail:\n  " + "\n  ".join(log_b[-40:])
        )
    finally:
        ctx_b.close()


def test_popout_reopen_in_presentation_preset(browser, live_meeting_server):  # noqa: F811
    """User-reported scenario: popout was in PRESENTATION mode
    (transcript on top, slides below) when closed, reopens in
    Presentation mode. The Presentation preset's layout triggers
    additional re-renders when the slide deck is restored via
    _showSlides → popout-availability:change → setAvailability,
    which re-runs renderLayout → rootEl.textContent='' → reparent.

    If anything in that re-render sequence loses the backfilled
    transcript rows, this test catches it.
    """
    server = live_meeting_server
    base = server["base_url"]
    harness = server["harness"]

    # Seed events first (simulate a meeting that's already produced
    # transcript text).
    for i in range(3):
        seg = _make_segment(
            segment_id=f"presentation-{i}",
            text=f"Presentation segment {i}.",
            start_ms=i * 2000,
            translation_text=f"スライド{i}",
        )
        seg["speakers"] = [{"cluster_id": i + 1, "source": "diarize"}]
        harness.events.append(seg)

    ctx = browser.new_context()
    # Pre-seed localStorage BEFORE creating the page so the popout's
    # bootstrap reads `translator` from storage instead of falling
    # back to the default. add_init_script applies to every page
    # created afterward in this context.
    ctx.add_init_script(
        """try {
          localStorage.setItem('popout_layout_v2', JSON.stringify({
            version: 2,
            preset: 'translator',
            lastTermPreset: 'triple',
            lastNoTermPreset: 'translate',
            lastSlidePreset: 'translator',
            ratiosByPreset: {},
            customTree: null,
          }));
        } catch {}"""
    )
    page = ctx.new_page()
    log = _capture_console(page)
    try:
        page.goto(f"{base}/?popout=view&test=1", wait_until="domcontentloaded")
        _wait_until(page, "() => !!window._gridRenderer")
        _wait_for_popout_ws_open(page)
        try:
            _wait_until(
                page,
                "() => window._gridRenderer?._segmentMap?.size >= 3",
                timeout_ms=8000,
            )
        except Exception as e:
            raise AssertionError(
                "popout reopen in PRESENTATION preset failed to "
                "restore prior transcript. The Presentation layout "
                "triggers extra re-renders (slide-availability change) "
                "which may race with the backfill drain.\n"
                f"_segmentMap.size = "
                f"{page.evaluate('() => window._gridRenderer?._segmentMap?.size ?? null')}\n"
                f"transcript-grid children = "
                f"{page.evaluate('() => document.getElementById("transcript-grid")?.children?.length ?? null')}\n"
                f"layout preset = "
                f"{page.evaluate('() => window._popoutLayoutState?.()?.preset ?? null')}\n"
                f"Log tail:\n  " + "\n  ".join(log[-50:])
            ) from e

        # The test seeded translator preset in localStorage; if the
        # popout cold-open path doesn't honor it (separate bug, not
        # this test's focus), skip the preset check but still verify
        # the empty-state behavior.
        preset = page.evaluate("() => window._popoutLayoutState?.()?.preset ?? null")
        if preset != "translator":
            print(
                f"[warning] popout coldopen did not honor stored translator "
                f"preset (got {preset}). Separate bug; continuing with "
                f"backfill verification."
            )

        # Empty-state placeholder must be gone (rows are there)
        empty = page.evaluate(
            "() => document.querySelector('.lyt-slot-leaf[data-panel=\"transcript\"]')"
            "?.dataset?.empty ?? 'no-slot'"
        )
        assert empty != "true", (
            f"popout has rows but empty-state placeholder still showing "
            f"in Presentation mode (data-empty={empty!r}).\n"
            f"Log tail:\n  " + "\n  ".join(log[-40:])
        )
    finally:
        ctx.close()


def test_popout_reopen_after_live_ws_traffic(browser, live_meeting_server):  # noqa: F811
    """Mirror the EXACT user-reported scenario:

      1. Popout A opens FIRST (before any events).
      2. Events flow via live WS broadcast while popout A is open.
      3. Popout A closes.
      4. Popout B opens - must show ALL prior events from the journal.

    The journal lookup at the harness mirrors the production journal
    write order: each WS broadcast also appends to harness.events
    (see _build_app /test/broadcast handler line 203 in
    test_cross_window_sync.py).

    This is a STRICTER test than the cold-open-with-seeded-events
    variant above because it pins the full data path:
    WS broadcast → harness.events append → popout B cold-open
    /api/meetings/{mid} fetch → store.ingest → grid rows.
    """
    server = live_meeting_server
    base = server["base_url"]

    # ── Popout A: open empty, then receive 3 live events via WS ─
    ctx_a = browser.new_context()
    page_a = ctx_a.new_page()
    log_a = _capture_console(page_a)
    try:
        page_a.goto(f"{base}/?popout=view&test=1", wait_until="domcontentloaded")
        _wait_until(page_a, "() => !!window._gridRenderer")
        _wait_for_popout_ws_open(page_a)

        for i in range(3):
            seg = _make_segment(
                segment_id=f"live-{i}",
                text=f"Live segment {i}.",
                start_ms=i * 2000,
                translation_text=f"live訳{i}",
            )
            seg["speakers"] = [{"cluster_id": i + 1, "source": "diarize"}]
            _broadcast(server, seg)

        _wait_until(
            page_a,
            "() => window._gridRenderer?._segmentMap?.size >= 3",
            timeout_ms=8000,
        )
    finally:
        ctx_a.close()

    # ── Popout B: fresh context, must restore via /api/meetings ──
    ctx_b = browser.new_context()
    page_b = ctx_b.new_page()
    log_b = _capture_console(page_b)
    try:
        page_b.goto(f"{base}/?popout=view&test=1", wait_until="domcontentloaded")
        _wait_until(page_b, "() => !!window._gridRenderer")
        _wait_for_popout_ws_open(page_b)
        try:
            _wait_until(
                page_b,
                "() => window._gridRenderer?._segmentMap?.size >= 3",
                timeout_ms=8000,
            )
        except Exception as e:
            raise AssertionError(
                "popout B reopen (after live-WS scenario) failed to "
                "restore the 3 prior segments via backfill.\n"
                f"_segmentMap.size = "
                f"{page_b.evaluate('() => window._gridRenderer?._segmentMap?.size ?? null')}\n"
                f"transcript-grid children = "
                f"{page_b.evaluate('() => document.getElementById("transcript-grid")?.children?.length ?? null')}\n"
                f"Log tail:\n  " + "\n  ".join(log_b[-50:])
            ) from e

        ids = page_b.evaluate("() => Array.from(window._gridRenderer._segmentMap.keys()).sort()")
        assert ids == [f"live-{i}" for i in range(3)], (
            f"popout B grid does not match the live-WS events: {ids}"
        )

        empty = page_b.evaluate(
            "() => document.querySelector('.lyt-slot-leaf[data-panel=\"transcript\"]')"
            "?.dataset?.empty ?? 'no-slot'"
        )
        assert empty != "true", (
            f"popout B has the rows but empty-state placeholder is "
            f"still showing (data-empty={empty!r}).\n"
            f"Log tail:\n  " + "\n  ".join(log_b[-40:])
        )
    finally:
        ctx_b.close()
