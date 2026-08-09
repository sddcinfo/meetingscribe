"""Pop-out shows a "Warming up…" state while the backends are cold, then
flips to the normal "Start a meeting" copy once ASR + translate report ready.

The HDMI kiosk lands on the popout view. Before this, that view only had the
"Start a meeting" / "Listening for speech" empty-states, so during the
post-boot cold-start window it implied the system was ready to start a meeting
when it was not. The popout now reflects backend readiness via
``setSystemReady()``, driven by the boot ``/api/status`` snapshot plus a
bounded, self-terminating backoff watch (NOT a standing poll, see
``test_popout_drops_status_poll.py``).

We intercept ``/api/status`` to report no meeting + ASR not-ready, assert the
warming copy paints, then flip it ready and assert the bounded watch clears it.
"""

from __future__ import annotations

import json

import pytest

pytest_plugins = ["tests.browser.test_cross_window_sync"]

from tests.browser.test_cross_window_sync import _wait_until

pytestmark = pytest.mark.browser

_TRANSCRIPT_EMPTY = (
    "(document.querySelector('.lyt-slot-leaf[data-panel=\"transcript\"]')"
    "?.dataset?.emptyText || '').toLowerCase()"
)
_WARMING_JS = f"() => {_TRANSCRIPT_EMPTY}.includes('warming')"
_START_JS = f"() => {_TRANSCRIPT_EMPTY}.includes('start a meeting')"


def test_popout_warming_state_then_ready(browser, live_meeting_server):
    base = live_meeting_server["base_url"]
    ctx = browser.new_context()
    page = ctx.new_page()
    # Toggle ASR readiness mid-test via an /api/status interceptor; no meeting
    # is live, so the popout's empty-state is what reflects system readiness.
    state = {"asr_ready": False}

    def _status(route):
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(
                {
                    "meeting": None,
                    "backends": {
                        "asr": state["asr_ready"],
                        "translate": True,
                        "diarize": False,
                    },
                    "connections": 0,
                }
            ),
        )

    page.route("**/api/status", _status)
    try:
        page.goto(f"{base}/?popout=view&test=1", wait_until="domcontentloaded")
        _wait_until(page, "() => !!window._gridRenderer")
        # Cold backends: the transcript empty-state shows the warming copy, NOT
        # "Start a meeting".
        _wait_until(page, _WARMING_JS, timeout_ms=8000)
        # Backends warm: the bounded backoff watch re-fetches /api/status, sees
        # ASR ready, and clears the warming state back to the start copy.
        state["asr_ready"] = True
        _wait_until(page, _START_JS, timeout_ms=15000)
    finally:
        ctx.close()
