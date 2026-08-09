"""Pop-out no longer polls /api/status every 5s - the WS event stream
covers everything the poll used to surface.

Locks in PR 4 Commit B's removal of the
``setInterval(..., 5000)`` block in popout-spa.js. Two assertions:

  1. After boot, no spurious /api/status round-trips fire on the 5s
     cadence. (One boot-time fetch is permitted; it's the init path
     that decides whether a meeting is already live.)
  2. The empty-state copy still flips correctly when meeting_stopped
     fires - proving the WS handler, not the deleted poll, is now
     driving setMeetingActive.

Stronger than a code-grep: a future ``setInterval(fetch('/api/status')…)``
addition would fail #1 immediately, and a missed
``setMeetingActive(false)`` in the meeting_stopped branch would fail
#2 the moment a stop fires.
"""

from __future__ import annotations

import pytest

pytest_plugins = ["tests.browser.test_cross_window_sync"]

from tests.browser.test_cross_window_sync import (
    _broadcast,
    _wait_for_popout_ws_open,
    _wait_until,
)

pytestmark = pytest.mark.browser


def _open_popout(browser, base_url: str):
    ctx = browser.new_context()
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto(f"{base_url}/?popout=view&test=1", wait_until="domcontentloaded")
    return ctx, page, errors


def test_popout_does_not_poll_api_status(browser, live_meeting_server):
    """Spy on window.fetch for 16 seconds (long enough for a 5s poll
    to fire 3 times) and assert /api/status round-trips are NOT
    arriving on a fixed cadence.

    Why "fixed cadence" instead of "absent": the popout's WS reconnect
    handler legitimately re-fetches /api/status on each open to
    recover meta after a disconnect - those fetches are sporadic, not
    polled. A reintroduced ``setInterval(fetch '/api/status', 5000)``
    produces ≥3 calls in 16s spaced at consistent 5s gaps. We catch
    that pattern: count fetches AND measure inter-call gap variance.
    """
    server = live_meeting_server
    base = server["base_url"]
    ctx, page, _errors = _open_popout(browser, base)
    try:
        _wait_until(page, "() => !!window._gridRenderer")
        _wait_for_popout_ws_open(page)
        # Install fetch spy AFTER boot so the init fetch is excluded.
        page.evaluate(
            """() => {
                const origFetch = window.fetch.bind(window);
                window.__statusFetches = [];
                window.fetch = function(input, init) {
                    const url = typeof input === 'string' ? input : (input?.url || '');
                    if (url.includes('/api/status')) {
                        window.__statusFetches.push({ url, ts: Date.now() });
                    }
                    return origFetch(input, init);
                };
            }"""
        )
        # 16s: long enough for a 5s poll to fire 3 times.
        page.wait_for_timeout(16000)
        calls = page.evaluate("() => window.__statusFetches || []")
        # Strict ceiling: a 5s poll would fire 3 calls in 16s. Anything
        # ≥3 implicates a setInterval regression.
        assert len(calls) < 3, (
            f"/api/status fired {len(calls)} times in 16s - consistent with a "
            f"reintroduced poll. The deleted 5s setInterval should stay deleted. "
            f"Calls: {calls!r}"
        )
        # Additionally: if ≥2 calls landed, check inter-call gap variance.
        # Real polling produces consistent ~5000ms gaps; sporadic
        # reconnect-recovery fetches are irregular.
        if len(calls) >= 2:
            gaps = [calls[i + 1]["ts"] - calls[i]["ts"] for i in range(len(calls) - 1)]
            avg = sum(gaps) / len(gaps)
            # Variance from the mean - polling = all gaps ≈ 5000ms,
            # variance ≈ 0. Sporadic reconnects = high variance.
            if 4500 <= avg <= 5500:
                # Suspicious cadence - only OK if variance is high
                # (multiple disjoint reconnect-fetches happening to
                # cluster near 5s on average).
                max_dev = max(abs(g - avg) for g in gaps)
                assert max_dev > 1000, (
                    f"/api/status calls fired on a fixed ~5s cadence "
                    f"(gaps={gaps!r}, avg={avg}, max_dev={max_dev}). "
                    f"Looks like a re-introduced poll."
                )
    finally:
        ctx.close()


def test_popout_empty_state_flips_on_meeting_stopped(browser, live_meeting_server):
    """meeting_stopped must flip the transcript empty-state copy back
    to "Start a meeting…" via the WS handler, NOT via a /api/status
    poll. Verified by waiting 6s (longer than the old 5s poll cadence)
    after the stop broadcast and asserting the copy is still flipped.
    A regression that loses setMeetingActive(false) in the meeting_stopped
    branch would leave the copy stuck on "Listening for speech…" - the
    poll is no longer there to paper over it.
    """
    server = live_meeting_server
    base = server["base_url"]
    ctx, page, _errors = _open_popout(browser, base)
    try:
        _wait_until(page, "() => !!window._gridRenderer")
        _wait_for_popout_ws_open(page)
        _broadcast(
            server,
            {
                "type": "meeting_started",
                "meeting_id": "drop-poll-test",
                "language_pair": ["ja", "en"],
            },
        )
        page.wait_for_timeout(200)
        _broadcast(server, {"type": "meeting_stopped", "meeting_id": "drop-poll-test"})
        # Wait longer than the former 5s poll cadence so an accidental
        # reintroduction doesn't paper over a missing setMeetingActive.
        page.wait_for_timeout(6000)
        text = page.evaluate(
            """() => {
                const s = document.querySelector('.lyt-slot-leaf[data-panel="transcript"]');
                return s?.dataset?.emptyText || '';
            }"""
        )
        assert "start a meeting" in text.lower(), (
            f"meeting_stopped must drive setMeetingActive(false) via WS; "
            f"empty-state still reads: {text!r}"
        )
    finally:
        ctx.close()
