"""Tests for the professionalism redaction filter."""

from __future__ import annotations

import pytest

from meeting_scribe.content_filter import (
    PLACEHOLDER,
    redact_event,
    redact_professional,
    redact_text,
    sanitize_transcript_payload,
)


@pytest.fixture(autouse=True)
def _enabled(monkeypatch):
    monkeypatch.setenv("SCRIBE_PROFESSIONAL_FILTER", "1")


# Whole-word matching must never fire inside these legitimate business words.
@pytest.mark.parametrize(
    "text",
    [
        "You are going to be the ambassador.",
        "This is part of our predictive assessment.",
        "Okay, with that I'll pass you on to Ken.",
        "The opportunity is massive.",
        "Assets are left for this reason.",
        "PowerStore is a new class of modern storage.",
        "Let's run the analysis on these assumptions.",
        "We use git for version control and kill the stale process.",
    ],
)
def test_business_words_not_redacted(text):
    clean, flags = redact_professional(text)
    assert clean == text
    assert flags == []


def test_explicit_english_redacted():
    clean, flags = redact_professional("Let's do this one first, the sexual one.")
    assert "sexual" not in clean
    assert PLACEHOLDER in clean
    assert len(flags) == 1
    assert flags[0].language == "en"


def test_japanese_seiteki_redacted():
    # 性的 (sexual) is the homophone-of-静的 term that triggered this work.
    src = "これをあの性的に最初にやっ。"
    clean, flags = redact_professional(src)
    assert "性的" not in clean
    assert PLACEHOLDER in clean
    assert flags and flags[0].language == "ja"


def test_flags_carry_no_banned_text_by_default():
    _, flags = redact_professional("the sexual one")
    assert flags[0].matched is None
    assert flags[0].redacted_snippet == PLACEHOLDER
    # debug mode is the only way to see the raw match
    _, dbg = redact_professional("the sexual one", debug=True)
    assert dbg[0].matched == "sexual"


def test_disabled_is_noop(monkeypatch):
    monkeypatch.setenv("SCRIBE_PROFESSIONAL_FILTER", "0")
    text = "the sexual one 性的"
    clean, flags = redact_professional(text)
    assert clean == text
    assert flags == []


def test_payload_sanitizes_source_translation_and_furigana():
    payload = {
        "text": "これをあの性的に最初にやっ。",
        "furigana_html": "<ruby>性的<rt>せいてき</rt></ruby>に",
        "translation": {
            "text": "Let's do this one first, the sexual one.",
            "target_language": "en",
        },
    }
    out = sanitize_transcript_payload(payload)
    assert "性的" not in out["text"]
    assert "性的" not in out["furigana_html"]  # ruby must not leak the kanji
    assert "sexual" not in out["translation"]["text"]
    # original object is not mutated
    assert "性的" in payload["text"]


def test_tts_payload_redacted_both_directions():
    # spoken output must be clean for both a banned source term and a banned
    # translated term, while the raw journal text is untouched.
    assert "性的" not in redact_text("これを性的にやる")
    assert "sexual" not in redact_text("the sexual one")


def test_raw_escape_hatch_returns_unchanged():
    payload = {"text": "the sexual one"}
    out = sanitize_transcript_payload(payload, raw=True)
    assert out["text"] == "the sexual one"


def test_coupling_source_match_redacts_clean_translation():
    # English source carries a banned word; the Japanese translation rendered a
    # mild word the JA list never catches. The translation must still be
    # redacted (don't show the word untranslated in the other language).
    payload = {
        "text": "Shit.",
        "translation": {"text": "しまった。", "target_language": "ja"},
    }
    out = sanitize_transcript_payload(payload)
    assert "Shit" not in out["text"] and PLACEHOLDER in out["text"]
    assert out["translation"]["text"] == PLACEHOLDER


def test_coupling_translation_match_redacts_clean_source():
    # Japanese translation flags 性的 but the English source word wasn't matched
    # (e.g. an offset the EN scan missed). The source side is redacted wholesale.
    payload = {
        "text": "Let's do the seiteki one.",  # romanized; EN list won't match
        "translation": {"text": "性的なやつ。", "target_language": "ja"},
    }
    out = sanitize_transcript_payload(payload)
    assert out["text"] == PLACEHOLDER
    assert "性的" not in out["translation"]["text"]


def test_coupling_treats_pre_redacted_translation_as_flagged():
    # translate_vllm redacts before broadcast, so the translation may already
    # carry the placeholder. The clean source side must still be redacted.
    payload = {
        "text": "Hello there.",
        "translation": {"text": f"{PLACEHOLDER}な。", "target_language": "ja"},
    }
    out = sanitize_transcript_payload(payload)
    assert out["text"] == PLACEHOLDER
    assert out["translation"]["text"] == f"{PLACEHOLDER}な。"  # left as-is, no double


def test_clean_segment_returned_unchanged():
    payload = {"text": "Hello.", "translation": {"text": "こんにちは。"}}
    out = sanitize_transcript_payload(payload)
    assert out is payload  # no copy, no redaction when nothing is banned


def test_redact_event_couples_multi_target_translations():
    # Export-merged shape: one source, several per-language translations. A
    # match in the JA source must redact every translation, even ones whose own
    # wordlist never fired.
    event = {
        "text": "性的なやつ。",
        "translations": {
            "en": {"text": "the explicit one", "target_language": "en"},
            "fr": {"text": "le truc", "target_language": "fr"},
        },
    }
    out = redact_event(event)
    assert "性的" not in out["text"]
    # fr never matched its own list, but the utterance is flagged -> whole redact
    assert out["translations"]["fr"]["text"] == PLACEHOLDER
    # en has no banned word of its own here either -> redacted wholesale too
    assert PLACEHOLDER in out["translations"]["en"]["text"]
    # original object untouched
    assert event["translations"]["fr"]["text"] == "le truc"


def test_redact_event_precise_when_each_side_matches():
    event = {
        "text": "性的なやつ。",
        "translations": {"en": {"text": "the sexual one", "target_language": "en"}},
    }
    out = redact_event(event)
    assert "性的" not in out["text"]
    # EN matched its own list -> precise span redaction, not whole-side
    assert out["translations"]["en"]["text"] == f"the {PLACEHOLDER} one"


def test_redact_event_clean_multi_target_untouched():
    event = {
        "text": "Hello.",
        "translations": {"ja": {"text": "こんにちは。"}, "fr": {"text": "bonjour"}},
    }
    assert redact_event(event) is event
