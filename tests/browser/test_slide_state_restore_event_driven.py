"""Pop-out slide-state restore is event-driven, not poll-driven.

Before PR 4 Commit E, ``_restoreSlideState`` was an
``await fetch(/api/meetings/{id}/slides)``-in-a-while loop that ran
up to 10 round-trips over 8s on every popout open, regardless of
whether the meeting had a deck.

Replaced with a single boot fetch - if there's no deck yet, the
existing WS ``slide_deck_changed`` handler picks it up when one
arrives. This test locks that in: spy on fetch for `/api/meetings/.+/
slides`, assert ≤ 1 call in 10 seconds (the boot fetch only).
"""

from __future__ import annotations

import pytest

pytest_plugins = ["tests.browser.test_cross_window_sync"]

from tests.browser.test_cross_window_sync import (
    _wait_for_popout_ws_open,
    _wait_until,
)

pytestmark = pytest.mark.browser


def _open_popout(browser, base_url: str):
    ctx = browser.new_context()
    page = ctx.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.add_init_script(
        """
        (() => {
            const origFetch = window.fetch.bind(window);
            window.__slidesFetches = [];
            window.fetch = function(input, init) {
                const url = typeof input === 'string' ? input : (input?.url || '');
                if (/\\/api\\/meetings\\/[^/]+\\/slides(\\?|$)/.test(url)) {
                    window.__slidesFetches.push({ url, ts: Date.now() });
                }
                return origFetch(input, init);
            };
        })();
        """
    )
    page.goto(f"{base_url}/?popout=view&test=1", wait_until="domcontentloaded")
    return ctx, page, errors


def test_no_slide_polling_loop(browser, live_meeting_server):
    """Watch for ``/api/meetings/{id}/slides`` round-trips for 10s.
    The deleted poll would issue up to 10 calls within 8s; the new
    event-driven shape issues exactly one (the boot fetch).
    """
    server = live_meeting_server
    base = server["base_url"]
    ctx, page, _errors = _open_popout(browser, base)
    try:
        _wait_until(page, "() => !!window._gridRenderer")
        _wait_for_popout_ws_open(page)
        # Wait long enough for the previous 8s loop to have run to
        # completion if it were still there.
        page.wait_for_timeout(10000)
        calls = page.evaluate("() => window.__slidesFetches || []")
        assert len(calls) <= 1, (
            f"/api/meetings/{{id}}/slides fired {len(calls)} times - the "
            f"polled while-loop should be gone. Calls: {calls!r}"
        )
    finally:
        ctx.close()
