"""Tests for the romaji-Japanese signature detector in language_correction.

Pins the contract documented in the module docstring + the production
case from meeting ``eaa94736-cb64-431d-8ea6-f91481a23bb2`` (2026-05-19):
Qwen3-ASR mistranscribed Japanese audio as latin-script romaji AND
tagged it ``en``. Lingua's CJK Japanese model cannot recover this case
(no training on romaji). The pre-check below is the bridge.
"""

from __future__ import annotations

from meeting_scribe.language_correction import (
    _detect_romaji_japanese,
    correct_segment_language,
)

# ── Positives - observed in production journals ────────────────────


def test_natta_tte_kani_string_is_romaji_japanese() -> None:
    """Verbatim from journal.jsonl segment 4bf139c7-7921-4fa0-9f5a-9234e9fa8eab.
    ASR tagged this ``en`` and the translator went en→ja on the romaji.
    """
    text = "Natta, tte kani ya se, kyou de fushika ne, hai."
    assert _detect_romaji_japanese(text) is True


def test_hyphenated_honorifics_list_is_romaji_japanese() -> None:
    """Verbatim from segment 7f0ec62d-45a7-49cc-8c3d-22160ffa6200.
    Two hyphenated ``-san`` honorifics + mixed English structure. The
    detector flips this on the strength of the honorifics."""
    text = "Hi, and to Kato-san and Hirasa-san, too."
    assert _detect_romaji_japanese(text) is True


def test_classic_self_introduction_is_romaji_japanese() -> None:
    text = "Watashi wa Tanaka desu."
    assert _detect_romaji_japanese(text) is True


def test_three_honorifics_in_a_row_is_romaji_japanese() -> None:
    """Operator may rename speakers afterwards; for ASR purposes a
    name-list with honorifics is overwhelmingly from JA audio."""
    text = "Kato-san, Hirasa-san, Tanaka-san."
    assert _detect_romaji_japanese(text) is True


def test_arigatou_gozaimasu_is_romaji_japanese() -> None:
    text = "Arigatou gozaimasu, sumimasen deshita."
    assert _detect_romaji_japanese(text) is True


# ── Negatives - real English / other languages, must NOT flip ─────


def test_short_english_sentence_is_not_romaji_japanese() -> None:
    text = "For today's meeting."
    assert _detect_romaji_japanese(text) is False


def test_classic_english_pangram_is_not_romaji_japanese() -> None:
    text = "The quick brown fox jumps over the lazy dog."
    assert _detect_romaji_japanese(text) is False


def test_english_with_to_is_not_romaji_japanese() -> None:
    """`to` is in the assistive romaji list AND a common English word.
    A sentence dense with English function words must NOT flip even if
    a few assistive tokens collide with English fragments."""
    text = "I had to go to the office today."
    assert _detect_romaji_japanese(text) is False


def test_german_is_not_romaji_japanese() -> None:
    text = "Ich gehe heute nach Hause."
    assert _detect_romaji_japanese(text) is False


def test_dutch_is_not_romaji_japanese() -> None:
    text = "De kat zit op de mat."
    assert _detect_romaji_japanese(text) is False


def test_english_mention_of_one_japanese_name_is_not_romaji_japanese() -> None:
    """A single mention of `Tanaka-san` inside an otherwise dense
    English sentence is code-switching - the underlying audio language
    is English. The detector must NOT flip on that."""
    text = "OK I sent the email to Tanaka-san this morning."
    assert _detect_romaji_japanese(text) is False


def test_empty_string_is_not_romaji_japanese() -> None:
    assert _detect_romaji_japanese("") is False


def test_punctuation_only_is_not_romaji_japanese() -> None:
    assert _detect_romaji_japanese("...!!!???") is False


def test_short_text_is_not_romaji_japanese() -> None:
    """The detector skips text under 3 words; let lingua + the existing
    short-skip path handle it."""
    assert _detect_romaji_japanese("hai") is False
    assert _detect_romaji_japanese("Watashi wa") is False


# ── End-to-end: correct_segment_language uses the romaji detector ──


def test_correct_segment_language_flips_romaji_to_ja() -> None:
    """The detector must be wired into correct_segment_language ahead
    of lingua so the romaji case is handled even when lingua isn't
    confident (it never is, on romaji)."""
    text = "Natta, tte kani ya se, kyou de fushika ne, hai."
    result = correct_segment_language(text, "en", ("en", "ja"))
    assert result == "ja"


def test_correct_segment_language_keeps_english_when_pair_lacks_ja() -> None:
    """Sanity: a meeting whose pair is en/nl must NOT flip via the
    romaji detector. The detector is gated on ``ja in pair``."""
    text = "Natta, tte kani ya se, kyou de fushika ne, hai."
    result = correct_segment_language(text, "en", ("en", "nl"))
    assert result == "en"


def test_correct_segment_language_keeps_real_english_unchanged() -> None:
    text = "For today's meeting we will discuss the budget."
    result = correct_segment_language(text, "en", ("en", "ja"))
    assert result == "en"


def test_correct_segment_language_skips_short_text() -> None:
    """Short text (under ``_MIN_TEXT_CHARS``) bypasses BOTH the romaji
    detector and lingua. The existing short-skip path returns asr_lang
    verbatim - must still work after the romaji code lands."""
    result = correct_segment_language("hai", "en", ("en", "ja"))
    assert result == "en"
