"""Defensive contract on ``put_notification`` + ``active_notifications``.

The May-2026 outage incidentally surfaced a "Microphone auto-rebound -
(unknown) → (unknown)" banner because a ``mic_rebound`` row had landed
in settings.json with only ``kind`` + ``dismissed_at`` populated - no
``mic_from``/``mic_to``. The SPA renderer's defensive ``shortNode(undef)``
returned "(unknown)", so the banner displayed before the dismissal
flag took effect.

Two-prong fix:
  * ``put_notification`` rejects calls missing kind-required fields
    (no write, log warning).
  * ``active_notifications`` filters out rows missing required fields
    (defense-in-depth against rows already on disk).
"""

from __future__ import annotations

import pytest

from meeting_scribe.runtime import state
from meeting_scribe.server_support import admin_notifications


@pytest.fixture(autouse=True)
def reset_state(monkeypatch, tmp_path):
    """Each test starts with empty notifications + a tmp settings file."""
    from meeting_scribe.server_support import settings_store

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    settings_store._reset_for_tests()
    state.pending_admin_notifications = {}
    yield
    state.pending_admin_notifications = {}
    settings_store._reset_for_tests()


def test_put_with_all_required_fields_persists() -> None:
    admin_notifications.put_notification(
        "mic_rebound",
        mic_from="alsa_input.foo",
        mic_to="alsa_input.foo.2",
        stable_id="usb:foo",
    )
    rows = admin_notifications.active_notifications()
    assert len(rows) == 1
    assert rows[0]["mic_from"] == "alsa_input.foo"
    assert rows[0]["mic_to"] == "alsa_input.foo.2"


def test_put_missing_required_field_is_rejected(caplog) -> None:
    """Missing mic_to → no write, warning logged, no banner."""
    import logging

    caplog.set_level(logging.WARNING)
    admin_notifications.put_notification("mic_rebound", mic_from="alsa_input.foo")
    assert admin_notifications.active_notifications() == []
    assert any("missing required fields" in rec.message for rec in caplog.records)


def test_put_with_empty_string_required_field_is_rejected() -> None:
    """``mic_from=""`` is treated as missing - empty string is the same as absent."""
    admin_notifications.put_notification("mic_rebound", mic_from="", mic_to="alsa_input.foo")
    assert admin_notifications.active_notifications() == []


def test_put_free_form_kind_passes_with_no_fields() -> None:
    """``speakerphone_*`` and other free-form kinds aren't constrained."""
    admin_notifications.put_notification("speakerphone_interpretation_rejected")
    rows = admin_notifications.active_notifications()
    assert len(rows) == 1
    assert rows[0]["kind"] == "speakerphone_interpretation_rejected"


def test_active_filters_disk_loaded_stub_rows() -> None:
    """A stub row already in state (e.g. loaded from a hand-edited
    settings.json) is filtered out of the active list."""
    state.pending_admin_notifications = {
        "mic_rebound": {"kind": "mic_rebound", "dismissed_at": None}
        # Note: no mic_from / mic_to.
    }
    assert admin_notifications.active_notifications() == []


def test_active_keeps_disk_loaded_complete_rows() -> None:
    state.pending_admin_notifications = {
        "mic_rebound": {
            "kind": "mic_rebound",
            "dismissed_at": None,
            "mic_from": "x",
            "mic_to": "y",
            "created_at": 1.0,
        }
    }
    rows = admin_notifications.active_notifications()
    assert len(rows) == 1
    assert rows[0]["mic_from"] == "x"


def test_required_fields_table_covers_all_producer_kinds() -> None:
    """Pin the contract: every kind a server-side producer emits is
    listed in _REQUIRED_FIELDS_BY_KIND with at least the fields the
    SPA renderer expects.

    If you add a new producer kind, list it here too - either as
    free-form (no entry) or with its required fields. Catches the
    bug where a typo'd kind name silently slipped through.
    """
    # The kinds here are EVERY kind ``put_notification`` can emit
    # across all producers (``audio_routing``, ``bt``, ``speakerphone``,
    # ``ws/admin``). Update this list when adding a new producer.
    known_kinds = {
        "mic_rebound",
        "mic_migrated",
        "mic_unresolved",
        "mic_ambiguous",
        "mic_capture_failed",
        "audio_route_runtime_overridden",
        "bt_sink_suggestion",
        # Free-form (handled by speakerphone path):
        "speakerphone_interpretation_rejected",
        "speakerphone_profile_rejected",
    }
    constrained = set(admin_notifications._REQUIRED_FIELDS_BY_KIND.keys())
    free_form = known_kinds - constrained
    assert constrained.issubset(known_kinds), (
        f"_REQUIRED_FIELDS_BY_KIND has unknown kinds: {constrained - known_kinds}"
    )
    # Free-form kinds: speakerphone_* are intentionally unconstrained
    # because they pass through arbitrary handler-rejection bodies.
    assert all(k.startswith("speakerphone_") for k in free_form), free_form
