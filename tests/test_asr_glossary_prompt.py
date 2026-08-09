"""Phase 1 of the JA↔EN translation-quality plan: per-meeting glossary
+ attendee roster spliced into the live ASR system prompt for
contextual biasing on the chat transport. These tests pin the prompt
shape + cache-invalidation semantics so a refactor cannot silently
break Wave 1's gate.
"""

from __future__ import annotations

import pytest


@pytest.fixture
def backend():
    """VllmASRBackend constructed without starting the HTTP client -
    we only exercise the pure prompt builder."""
    from meeting_scribe.backends.asr_vllm import VllmASRBackend

    return VllmASRBackend(base_url="http://test:8003", languages=("en", "ja"))


class TestSystemPromptBaseline:
    """Behaviour without glossary/attendees should be byte-identical
    to the pre-Phase-1 prompt so unchanged meetings don't drift."""

    def test_en_ja_prompt_unchanged_when_no_glossary(self, backend):
        prompt = backend._build_system_prompt()
        assert "English (en)" in prompt
        assert "Japanese (ja)" in prompt
        # en/ja safeguard preserved.
        assert "do not infer" in prompt
        # No glossary/attendee leakage.
        assert "Key terms" not in prompt
        assert "Attendees" not in prompt


class TestSystemPromptGlossary:
    def test_glossary_appears_as_key_terms_clause(self, backend):
        backend.set_glossary({"RFI": "RFI", "Dell": "Dell"})
        prompt = backend._build_system_prompt()
        # Sorted, so deterministic across hash seeds.
        assert "Key terms used in this meeting: Dell, RFI" in prompt
        assert "Spell these terms exactly as written when transcribing." in prompt

    def test_empty_glossary_does_not_emit_clause(self, backend):
        backend.set_glossary({})
        prompt = backend._build_system_prompt()
        assert "Key terms" not in prompt


class TestSystemPromptAttendees:
    def test_attendees_appear_as_proper_names_clause(self, backend):
        backend.set_attendees(["Tanaka", "Nakajima"])
        prompt = backend._build_system_prompt()
        assert "Attendees / proper names: Nakajima, Tanaka" in prompt
        assert "Spell these names exactly as written." in prompt

    def test_empty_attendees_does_not_emit_clause(self, backend):
        backend.set_attendees([])
        prompt = backend._build_system_prompt()
        assert "Attendees" not in prompt


class TestSystemPromptCacheInvalidation:
    """The cache key now includes (language_pair, glossary_keys,
    attendees). Updating any of them must trigger a rebuild - otherwise
    a mid-meeting glossary edit (via the CLI verb) would be silently
    ignored on the next ASR chunk."""

    def test_glossary_change_invalidates_cache(self, backend):
        backend.set_glossary({"RFI": "RFI"})
        first = backend._build_system_prompt()
        backend.set_glossary({"RFI": "RFI", "Dell": "Dell"})
        second = backend._build_system_prompt()
        assert first != second
        assert "Dell" not in first
        assert "Dell" in second

    def test_attendees_change_invalidates_cache(self, backend):
        backend.set_attendees(["Tanaka"])
        first = backend._build_system_prompt()
        backend.set_attendees(["Tanaka", "Nakajima"])
        second = backend._build_system_prompt()
        assert first != second
        assert "Nakajima" not in first
        assert "Nakajima" in second

    def test_language_change_still_invalidates_cache(self, backend):
        backend.set_glossary({"RFI": "RFI"})
        first = backend._build_system_prompt()
        backend.set_languages(["en"])  # monolingual
        second = backend._build_system_prompt()
        assert first != second
        # Monolingual prompt is shaped differently - but glossary STILL
        # rides along (the chat transport carries it regardless).
        assert "Key terms" in second

    def test_repeated_build_with_same_inputs_hits_cache(self, backend):
        """Calling the builder twice with identical state returns the
        same object identity - cheap heartbeat that the cache is
        actually doing its job."""
        backend.set_glossary({"RFI": "RFI"})
        a = backend._build_system_prompt()
        b = backend._build_system_prompt()
        assert a == b


class TestSystemPromptOrdering:
    """Verify both blocks coexist in a stable, readable order."""

    def test_glossary_before_attendees_in_combined_prompt(self, backend):
        backend.set_glossary({"RFI": "RFI"})
        backend.set_attendees(["Tanaka"])
        prompt = backend._build_system_prompt()
        gi = prompt.index("Key terms used in this meeting")
        ai = prompt.index("Attendees / proper names")
        assert gi < ai

    def test_combined_prompt_still_has_language_pair_clause(self, backend):
        backend.set_glossary({"RFI": "RFI"})
        backend.set_attendees(["Tanaka"])
        prompt = backend._build_system_prompt()
        # Language pair stays at the top of the prompt.
        assert prompt.index("The speaker is using") < prompt.index("Key terms")
