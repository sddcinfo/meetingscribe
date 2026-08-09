"""Tests for the source-language sanity gate in
``VllmTranslateBackend.translate``.

The gate is implemented as ``_classify_source_mismatch`` (pure function)
and raised as ``SourceLanguageMismatch`` from the live ``translate()``
path. Pure-function tests cover the four rejection patterns + the
legitimate-code-switching negatives without needing a running backend.
"""

from __future__ import annotations

from meeting_scribe.backends.translate_vllm import (
    SourceLanguageMismatch,
    _classify_source_mismatch,
)


class TestSourceMismatchClassifier:
    # ── Pattern 1: romaji-Japanese tagged as English ──────────────────

    def test_romaji_run_as_en(self):
        # Same fixture as test_asr_filters TestRomajiJapaneseDetector
        reason = _classify_source_mismatch("Speedo, kai sen gata ni tsuite wa marukawa.", "en")
        assert reason is not None
        assert reason.startswith("romaji_as_en:")

    def test_honorific_as_en(self):
        reason = _classify_source_mismatch("Oda-san, so I understand, so the agent will put.", "en")
        assert reason == "romaji_as_en:honorific"

    # ── Pattern 2: Hangul on either side of the pair ─────────────────

    def test_hangul_run_as_en(self):
        reason = _classify_source_mismatch("안녕하세요 hello", "en")
        assert reason is not None
        assert reason.startswith("hangul_total=")

    def test_hangul_distributed_as_ja(self):
        # The d960e50e motivating sample. 10 Hangul chars in short runs
        # separated by spaces and kana - only catchable by summing
        # across the segment.
        reason = _classify_source_mismatch("Ah, 운영 회사 니 쪽에 집어 넣まれ TIS.", "ja")
        assert reason is not None
        assert reason.startswith("hangul_total=")

    def test_single_korean_name_passes(self):
        """A 3-char Korean name in a JA segment must NOT trigger (under
        the ≥4 threshold)."""
        reason = _classify_source_mismatch("박지민さんが来ました。", "ja")
        assert reason is None

    # ── Pattern 3: zero-Latin in EN-tagged text ──────────────────────

    def test_all_kana_as_en(self):
        reason = _classify_source_mismatch("こんにちは皆さん", "en")
        assert reason is not None
        assert reason.startswith("no_latin_in_en:")

    def test_all_kanji_as_en(self):
        reason = _classify_source_mismatch("丸紅商事会社", "en")
        assert reason is not None
        assert reason.startswith("no_latin_in_en:")

    # ── Pattern 4: pure-Latin romaji tagged as JA ────────────────────

    def test_romaji_as_ja(self):
        reason = _classify_source_mismatch("kai sen gata ni tsuite wa marukawa", "ja")
        assert reason is not None
        assert reason.startswith("romaji_as_ja:")

    def test_short_latin_as_ja_passes(self):
        # Fewer than 3 tokens - short Latin acronyms in a JA segment
        # are common and shouldn't be rejected.
        reason = _classify_source_mismatch("AWS", "ja")
        assert reason is None

    # ── Negatives: legitimate code-switched content ──────────────────

    def test_english_with_embedded_jp_kanji_passes(self):
        reason = _classify_source_mismatch("We met with 富士通 yesterday.", "en")
        assert reason is None

    def test_japanese_with_latin_acronym_passes(self):
        reason = _classify_source_mismatch("AWSを使っています。", "ja")
        assert reason is None

    def test_english_proper_noun_passes(self):
        reason = _classify_source_mismatch("Tokyo Marathon is in March.", "en")
        assert reason is None

    def test_pure_english_passes(self):
        reason = _classify_source_mismatch(
            "It's going to be difficult. Now, now, what was it?", "en"
        )
        assert reason is None

    def test_borrowed_terms_pass(self):
        reason = _classify_source_mismatch("I had sushi and ramen for lunch.", "en")
        assert reason is None

    # ── Locale tags ──────────────────────────────────────────────────

    def test_locale_tag_normalized(self):
        """``en-US`` must behave identically to ``en``."""
        r1 = _classify_source_mismatch("Speedo, kai sen gata ni tsuite wa marukawa.", "en-US")
        r2 = _classify_source_mismatch("Speedo, kai sen gata ni tsuite wa marukawa.", "en")
        assert (r1 is not None) == (r2 is not None)
        assert r1.startswith("romaji_as_en:") if r1 else True

    # ── Edge cases ───────────────────────────────────────────────────

    def test_empty(self):
        assert _classify_source_mismatch("", "en") is None
        assert _classify_source_mismatch("", "ja") is None


class TestSourceLanguageMismatchException:
    def test_carries_reason_and_preview(self):
        try:
            raise SourceLanguageMismatch(
                "romaji_as_en:run=5",
                declared="en",
                text="Speedo, kai sen gata ni tsuite wa marukawa.",
            )
        except SourceLanguageMismatch as exc:
            assert exc.reason == "romaji_as_en:run=5"
            assert exc.declared_source == "en"
            assert "Speedo" in exc.text_preview
            assert "romaji_as_en" in str(exc)
