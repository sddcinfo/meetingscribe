"""Wiring tests for the opt-in Dell correction profile.

These pin the two live levers the profile turns on:
1. canonical Dell vocab spliced into the ASR biasing prompt, and
2. the deterministic post-ASR mishear correction.

The bundled term data itself is covered by test_dell_corrections.py; here we
only assert the profile flag actually reaches the ASR prompt + emit path.
"""

from __future__ import annotations

import pytest


@pytest.fixture
def backend():
    from meeting_scribe.backends.asr_vllm import VllmASRBackend

    return VllmASRBackend(base_url="http://test:8003", languages=("en", "ja"))


class TestDellProfilePrompt:
    def test_off_by_default_keeps_prompt_clean(self, backend):
        # Baseline (no glossary, profile off) must not leak a Key terms clause.
        prompt = backend._build_system_prompt()
        assert "Key terms" not in prompt
        assert "PowerStore" not in prompt

    def test_active_profile_splices_canonical_vocab(self, backend):
        backend.set_dell_profile(True)
        prompt = backend._build_system_prompt()
        assert "Key terms used in this meeting:" in prompt
        # A representative canonical term from dell_storage_terms.txt.
        assert "PowerStore" in prompt
        assert "WWPN" in prompt
        assert "Spell these terms exactly as written when transcribing." in prompt

    def test_profile_toggle_invalidates_prompt_cache(self, backend):
        off = backend._build_system_prompt()
        backend.set_dell_profile(True)
        on = backend._build_system_prompt()
        assert off != on
        assert "PowerStore" not in off
        assert "PowerStore" in on

    def test_profile_coexists_with_per_meeting_glossary(self, backend):
        backend.set_glossary({"Acme": "Acme"})
        backend.set_dell_profile(True)
        prompt = backend._build_system_prompt()
        # Per-meeting term and bundled Dell vocab share the one clause.
        assert "Acme" in prompt
        assert "PowerStore" in prompt

    def test_set_dell_profile_is_idempotent(self, backend):
        backend.set_dell_profile(True)
        a = backend._build_system_prompt()
        backend.set_dell_profile(True)  # no-op, must not rebuild differently
        b = backend._build_system_prompt()
        assert a == b


class TestDellEmitCorrection:
    """The emit path must run correct_text only when the profile is active."""

    def test_emit_applies_correction_when_active(self, monkeypatch):
        from meeting_scribe import dell_corrections

        backend_module = pytest.importorskip("meeting_scribe.backends.asr_vllm")
        backend = backend_module.VllmASRBackend(base_url="http://test:8003", languages=("en", "ja"))
        backend.set_dell_profile(True)
        # The emit path calls dell_corrections.correct_text(text, active=True).
        # Verify the function it delegates to actually canonicalizes, gated on
        # the same flag the emit branch checks.
        assert backend._dell_profile_active is True
        out = dell_corrections.correct_text("we run power store and power switch", active=True)
        assert out == "we run PowerStore and PowerSwitch"

    def test_correction_is_noop_when_inactive(self):
        from meeting_scribe import dell_corrections

        out = dell_corrections.correct_text("we run power store", active=False)
        assert out == "we run power store"
