"""Pop-out picks up meeting-meta changes from WS, not from the
``/api/status`` poll.

Before PR 4 the popout's only paths for refreshing language-derived
UI (column headers, popout-lang-label, A/B toggle button labels,
monolingual body class, slide-language selector) were:

  * The init ``GET /api/meetings/{id}`` once on boot.
  * A 5s ``setInterval`` polling ``/api/status`` + ``/api/meetings/{id}``.

That poll is being deleted (PR 4 Commit B). Before the deletion lands,
the WS path has to cover every UI element the poll touched, including
the ``setMeetingActive`` flag that drives the transcript empty-state
copy ("Start a meeting…" vs "Listening for speech…") AND the outer
``mid`` variable that downstream slide flows read directly.

These tests are the lock-in. Failing one of them means PR 4 Commit B
shouldn't ship until the WS handler is repaired.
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


def test_meeting_started_updates_language_pair(browser, live_meeting_server):
    """Open popout idle (no meeting yet). Broadcast meeting_started
    with ``language_pair: ['ja', 'en']``. The header chrome, slide-
    language selector, and outer ``mid`` must all reflect the new
    pair WITHOUT a /api/status poll round-trip.

    Then broadcast a second meeting_started with a different pair
    (``['de', 'fr']``) and assert the same nodes update - proves the
    WS handler also tracks live changes, not just init.
    """
    server = live_meeting_server
    base = server["base_url"]
    ctx, page, _errors = _open_popout(browser, base)
    try:
        _wait_until(page, "() => !!window._gridRenderer")
        _wait_for_popout_ws_open(page)

        # Pre-state: no language pair known on init (the test fixture's
        # /api/status returns the harness's default ja/en, but the
        # popout still applies whatever the WS broadcast carries).
        _broadcast(
            server,
            {
                "type": "meeting_started",
                "meeting_id": "ws-meta-test-1",
                "language_pair": ["ja", "en"],
            },
        )
        _wait_until(
            page,
            "() => window._popoutMid && window._popoutMid() === 'ws-meta-test-1'",
            timeout_ms=3000,
        )
        # `mid` and the button labels are written by the SAME WS handler but not
        # atomically; wait for the label too so a slower CI browser cannot snapshot
        # between the two writes (the cause of the intermittent "got 'English'").
        _wait_until(
            page,
            "() => (document.getElementById('popout-lang-a')?.textContent || '')"
            ".toLowerCase().includes('ja')",
            timeout_ms=3000,
        )
        snapshot = page.evaluate(
            """() => ({
                mid: window._popoutMid && window._popoutMid(),
                label: document.getElementById('popout-lang-label')?.textContent || '',
                btnA: document.getElementById('popout-lang-a')?.textContent || '',
                btnB: document.getElementById('popout-lang-b')?.textContent || '',
                monolingual: document.body.classList.contains('monolingual'),
                slidesLangOptions: [...document.getElementById('popout-slides-lang')?.options || []]
                    .map(o => o.value),
            })"""
        )
        assert snapshot["mid"] == "ws-meta-test-1", (
            f"outer `mid` must advance on meeting_started; got {snapshot['mid']!r}"
        )
        assert "ja" in snapshot["btnA"].lower() or "japanese" in snapshot["btnA"].lower(), (
            f"A button should reflect 'ja', got {snapshot['btnA']!r}"
        )
        assert "en" in snapshot["btnB"].lower() or "english" in snapshot["btnB"].lower(), (
            f"B button should reflect 'en', got {snapshot['btnB']!r}"
        )
        assert not snapshot["monolingual"], "two-language pair should NOT set monolingual"
        # Slide-language selector should be populated (always carries
        # at least 'auto'); confirm a pair-specific option is present.
        assert any("ja" in o or "en" in o for o in snapshot["slidesLangOptions"]), (
            f"slide-language selector missing pair entries; got {snapshot['slidesLangOptions']!r}"
        )

        # Now switch the live pair via a second meeting_started broadcast.
        _broadcast(
            server,
            {
                "type": "meeting_started",
                "meeting_id": "ws-meta-test-2",
                "language_pair": ["de", "fr"],
            },
        )
        _wait_until(
            page,
            "() => window._popoutMid && window._popoutMid() === 'ws-meta-test-2'",
            timeout_ms=3000,
        )
        page.wait_for_timeout(150)  # let _applyMeetingMeta settle
        snapshot2 = page.evaluate(
            """() => ({
                btnA: document.getElementById('popout-lang-a')?.textContent || '',
                btnB: document.getElementById('popout-lang-b')?.textContent || '',
            })"""
        )
        assert "de" in snapshot2["btnA"].lower() or "german" in snapshot2["btnA"].lower(), (
            f"A button should switch to 'de' on live pair change; got {snapshot2['btnA']!r}"
        )
        assert "fr" in snapshot2["btnB"].lower() or "french" in snapshot2["btnB"].lower(), (
            f"B button should switch to 'fr' on live pair change; got {snapshot2['btnB']!r}"
        )
    finally:
        ctx.close()


def test_meeting_meta_changed_updates_header_live(browser, live_meeting_server):
    """When the admin edits the language pair mid-meeting, the server
    emits ``meeting_meta_changed`` (added in this PR's
    ``ws/admin.py:_set_language_pair``). The popout must apply the new
    pair to every header element without a /api/status round-trip.
    """
    server = live_meeting_server
    base = server["base_url"]
    ctx, page, _errors = _open_popout(browser, base)
    try:
        _wait_until(page, "() => !!window._gridRenderer")
        _wait_for_popout_ws_open(page)
        # Seed a meeting with ja/en first.
        _broadcast(
            server,
            {
                "type": "meeting_started",
                "meeting_id": "ws-meta-live-1",
                "language_pair": ["ja", "en"],
            },
        )
        _wait_until(
            page,
            "() => window._popoutMid && window._popoutMid() === 'ws-meta-live-1'",
        )
        # Now mid-meeting edit to de/fr.
        _broadcast(
            server,
            {
                "type": "meeting_meta_changed",
                "meeting_id": "ws-meta-live-1",
                "language_pair": ["de", "fr"],
            },
        )
        page.wait_for_timeout(200)
        snapshot = page.evaluate(
            """() => ({
                btnA: document.getElementById('popout-lang-a')?.textContent || '',
                btnB: document.getElementById('popout-lang-b')?.textContent || '',
            })"""
        )
        assert "de" in snapshot["btnA"].lower() or "german" in snapshot["btnA"].lower(), (
            f"A button must reflect mid-meeting de/fr edit; got {snapshot['btnA']!r}"
        )
        assert "fr" in snapshot["btnB"].lower() or "french" in snapshot["btnB"].lower(), (
            f"B button must reflect mid-meeting de/fr edit; got {snapshot['btnB']!r}"
        )
    finally:
        ctx.close()


def test_meeting_started_flips_empty_state_active(browser, live_meeting_server):
    """The transcript empty-state copy is keyed off
    ``PopoutLayoutRender.setMeetingActive(bool)``. Before PR 4 the only
    code path that called it was the 5s /api/status poll. The WS
    handler must now drive it on meeting_started / meeting_stopped /
    meeting_cancelled so the copy flips correctly without the poll.
    """
    server = live_meeting_server
    base = server["base_url"]
    ctx, page, _errors = _open_popout(browser, base)
    try:
        _wait_until(page, "() => !!window._gridRenderer")
        _wait_for_popout_ws_open(page)
        # The harness's /api/status returns a non-null meeting on boot,
        # so the popout's init path eagerly sets setMeetingActive(true).
        # Force the idle baseline by broadcasting meeting_stopped first.
        _broadcast(server, {"type": "meeting_stopped", "meeting_id": "test-meeting-0"})
        page.wait_for_timeout(200)
        # Idle baseline - transcript slot's empty-text should mention
        # "Start a meeting" (the _meetingActive=false copy at
        # popout-layout-render.js:36).
        idle_text = page.evaluate(
            """() => {
                const s = document.querySelector('.lyt-slot-leaf[data-panel="transcript"]');
                return s?.dataset?.emptyText || '';
            }"""
        )
        assert "start a meeting" in idle_text.lower(), (
            f'idle popout should show "Start a meeting…" empty text; got {idle_text!r}'
        )
        # Fire meeting_started → expect "Listening for speech…" copy.
        _broadcast(
            server,
            {
                "type": "meeting_started",
                "meeting_id": "ws-empty-flip",
                "language_pair": ["ja", "en"],
            },
        )
        page.wait_for_timeout(200)
        active_text = page.evaluate(
            """() => {
                const s = document.querySelector('.lyt-slot-leaf[data-panel="transcript"]');
                return s?.dataset?.emptyText || '';
            }"""
        )
        assert "listening for speech" in active_text.lower(), (
            f'active popout should show "Listening for speech…"; got {active_text!r}'
        )
        # Fire meeting_stopped → back to idle copy.
        _broadcast(
            server,
            {
                "type": "meeting_stopped",
                "meeting_id": "ws-empty-flip",
            },
        )
        page.wait_for_timeout(200)
        stopped_text = page.evaluate(
            """() => {
                const s = document.querySelector('.lyt-slot-leaf[data-panel="transcript"]');
                return s?.dataset?.emptyText || '';
            }"""
        )
        assert "start a meeting" in stopped_text.lower(), (
            f'after stop, popout should show "Start a meeting…"; got {stopped_text!r}'
        )
    finally:
        ctx.close()
