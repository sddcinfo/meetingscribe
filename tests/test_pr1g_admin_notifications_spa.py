"""PR1.G: SPA must surface the new admin-notification kinds + structured 422.

This is a textual contract test. There's no JS test runner in this
repo; we instead pin the JS source so a future refactor can't silently
drop a notification kind whose backend handler depends on it being
rendered.

The kinds covered here mirror the writer-side
``_REQUIRED_FIELDS_BY_KIND`` map in
``meeting_scribe/server_support/admin_notifications.py`` - the SPA
must know about every kind the writer is allowed to emit.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ADMIN_NOTIFICATIONS_JS = (
    REPO_ROOT / "static" / "js" / "scribe" / "features" / "admin-notifications.js"
)
ADMIN_AUDIO_CARD_JS = REPO_ROOT / "static" / "js" / "admin-audio-card.js"

PR1G_NOTIFICATION_KINDS = (
    "audio_route_runtime_overridden",
    "bt_sink_suggestion",
    "audio_route_pairing_violation",
    "speakerphone_profile_rejected",
    "speakerphone_interpretation_rejected",
)


def test_admin_notifications_renders_pr1g_kinds():
    js = ADMIN_NOTIFICATIONS_JS.read_text()
    for kind in PR1G_NOTIFICATION_KINDS:
        # Each kind must appear in a switch/case branch - i.e. not just
        # in a comment. We check for the case label form.
        assert f'case "{kind}":' in js, f"admin-notifications.js missing case branch for {kind!r}"


def test_runtime_override_kind_auto_dismissed():
    """Background runtime override is benign once seen - operator's next
    PATCH clears it, so the banner should auto-dismiss."""
    js = ADMIN_NOTIFICATIONS_JS.read_text()
    info_block = js.split("const INFO_KINDS")[1].split("]")[0]
    assert "audio_route_runtime_overridden" in info_block


def test_bt_sink_suggestion_is_actionable():
    """BT-suggestion stays visible (not in INFO_KINDS) so the operator
    has time to decide whether to accept the BT speaker."""
    js = ADMIN_NOTIFICATIONS_JS.read_text()
    info_block = js.split("const INFO_KINDS")[1].split("]")[0]
    assert "bt_sink_suggestion" not in info_block, (
        "bt_sink_suggestion is actionable; should not auto-dismiss"
    )


def test_admin_audio_card_renders_structured_errors():
    """PR1.D-extended introduced 422 with {applied:false, errors:[]}.
    The card's postRoute must prefer the structured shape over the
    legacy plain ``error`` string."""
    js = ADMIN_AUDIO_CARD_JS.read_text()
    # Look for the precedence: errors[] tried before body.error.
    assert "Array.isArray(body.errors)" in js, (
        "postRoute must inspect body.errors[] from the 422 contract"
    )
    # And the legacy fallback is still there for endpoints that
    # haven't been migrated to the new shape.
    assert "body.error" in js
