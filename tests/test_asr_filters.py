"""Tests for ASR language detection filters - multi-language script detection."""

from __future__ import annotations

from meeting_scribe.backends.asr_filters import (
    _decomposes_to_hepburn,
    _detect_language_from_text,
    _is_low_value_english_fragment,
    _looks_like_romaji_japanese,
)


class TestLanguageDetection:
    """Heuristic language detection from text content."""

    def test_japanese_hiragana(self):
        assert _detect_language_from_text("こんにちは世界") == "ja"

    def test_japanese_katakana(self):
        assert _detect_language_from_text("テスト") == "ja"

    def test_english(self):
        assert _detect_language_from_text("Hello world, this is a test") == "en"

    def test_korean(self):
        assert _detect_language_from_text("안녕하세요 세계") == "ko"

    def test_chinese_simplified(self):
        # Pure CJK without kana → detected as zh or ja depending on implementation
        result = _detect_language_from_text("你好世界测试")
        assert result in ("zh", "ja")  # CJK without kana is ambiguous

    def test_mixed_ja_en(self):
        # Predominantly Japanese
        result = _detect_language_from_text("今日はgood dayですね")
        assert result == "ja"

    def test_empty_string(self):
        assert _detect_language_from_text("") == "unknown"

    def test_whitespace_only(self):
        assert _detect_language_from_text("   ") == "unknown"

    def test_short_text(self):
        # Very short text may return unknown
        result = _detect_language_from_text("a")
        assert result in ("en", "unknown")

    def test_numbers_only(self):
        result = _detect_language_from_text("12345")
        assert result in ("en", "unknown")

    def test_cyrillic_russian(self):
        result = _detect_language_from_text("Привет мир")
        assert result == "ru"

    def test_arabic(self):
        result = _detect_language_from_text("مرحبا بالعالم")
        assert result == "ar"

    def test_thai(self):
        result = _detect_language_from_text("สวัสดีชาวโลก")
        assert result == "th"


class TestLowValueEnglishFragments:
    """Tiny English fragments are usually harmful in ja/en live ASR."""

    def test_filters_ultra_short_fragments(self):
        assert _is_low_value_english_fragment("I'm.")
        assert _is_low_value_english_fragment("the.")
        assert _is_low_value_english_fragment("Okay.")

    def test_keeps_complete_english_turns(self):
        assert not _is_low_value_english_fragment("The selection results are ready.")
        assert not _is_low_value_english_fragment("Yeah, it's out there.")


class TestHepburnDecomposition:
    """Greedy longest-match Hepburn syllable scan with doubled-consonant
    prefix support. Required by ``_looks_like_romaji_japanese``."""

    def test_simple_cv_chains(self):
        assert _decomposes_to_hepburn("kai")
        assert _decomposes_to_hepburn("sen")
        assert _decomposes_to_hepburn("gata")
        assert _decomposes_to_hepburn("marukawa")
        assert _decomposes_to_hepburn("yosasa")
        assert _decomposes_to_hepburn("yamatsuka")

    def test_palatalised(self):
        assert _decomposes_to_hepburn("kyoto")
        assert _decomposes_to_hepburn("shibuya")
        assert _decomposes_to_hepburn("chiba")

    def test_doubled_consonant(self):
        # "shiattan" → shi + (tt)an via doubled-consonant prefix
        assert _decomposes_to_hepburn("shiattan")
        # "kappa" → ka + (pp)a
        assert _decomposes_to_hepburn("kappa")

    def test_terminal_n(self):
        assert _decomposes_to_hepburn("ramen")  # ra-me-n
        assert _decomposes_to_hepburn("nihon")  # ni-ho-n

    def test_rejects_english(self):
        assert not _decomposes_to_hepburn("hello")  # "he-l-lo" - "l" alone invalid
        assert not _decomposes_to_hepburn("president")
        assert not _decomposes_to_hepburn("speedo")  # leading "sp" not Hepburn
        assert not _decomposes_to_hepburn("difficult")
        assert not _decomposes_to_hepburn("understand")

    def test_empty_and_punctuation(self):
        assert not _decomposes_to_hepburn("")
        assert not _decomposes_to_hepburn("hello.")  # mixed alpha + punct


class TestRomajiJapaneseDetector:
    """The romaji-of-Japanese ASR-leak detector.

    Positives come verbatim from recording d960e50e-... (the audit
    fixture). The 4-leak positive set is the conservative coverage the
    plan commits to; the 4-leak miss set is the documented follow-up.

    Negatives must NOT trigger - these are real English including
    borrowed-into-English vocabulary and single-romaji-name code-switches.
    """

    # ── Positives (verbatim from the d960e50e audit) ───────────────────

    def test_d960_leak_1_speedo_kai_sen(self):
        """`Speedo, kai sen gata ni tsuite wa marukawa.` - 7-token
        Hepburn run after the non-decomposable `Speedo`."""
        triggered, reason = _looks_like_romaji_japanese(
            "Speedo, kai sen gata ni tsuite wa marukawa."
        )
        assert triggered
        assert reason.startswith("run=")

    def test_d960_leak_4_honorific(self):
        """`Oda-san, so I understand, so the agent will put.` - honorific
        suffix in a Latin token is an unambiguous tell."""
        triggered, reason = _looks_like_romaji_japanese(
            "Oda-san, so I understand, so the agent will put."
        )
        assert triggered
        assert reason == "honorific"

    def test_d960_leak_5_three_token_run(self):
        """`Yosasa, Nokosasa, Yamatsuka.` - minimum-length run (3)."""
        triggered, reason = _looks_like_romaji_japanese("Yosasa, Nokosasa, Yamatsuka.")
        assert triggered
        assert reason.startswith("run=")

    def test_d960_leak_7_no_stopword_exclusion(self):
        """`Mo ya to shiattan.` - explicitly exercises the no-stopword-
        exclusion fix from iteration 2. `to` is both an English stopword
        and a valid Hepburn syllable; it must NOT break the run."""
        triggered, reason = _looks_like_romaji_japanese("Mo ya to shiattan.")
        assert triggered
        assert reason.startswith("run=")

    # ── Honorifics, varied ─────────────────────────────────────────────

    def test_honorific_variants(self):
        for s in (
            "Tanaka-sensei was clear.",
            "Suzuki-sama is here.",
            "Hiro-chan went home.",
            "Kawasaki-kun joined late.",
            "Kohai-senpai relationship.",
            "Shimizu-dono filed it.",
        ):
            triggered, reason = _looks_like_romaji_japanese(s)
            assert triggered, f"expected trigger on {s!r}"
            assert reason == "honorific"

    # ── Documented miss class - text alone is insufficient ─────────────

    def test_d960_leak_2_filler_mostly_english(self):
        """`So, ma, so one of them is D I S.` - Japanese filler `ma`
        embedded in English. Text alone cannot reliably flag this;
        requires audio-side re-classification (out-of-scope follow-up)."""
        triggered, _ = _looks_like_romaji_japanese("So, ma, so one of them is D I S.")
        assert not triggered

    def test_d960_leak_3_single_token_trailing(self):
        """Single romaji proper noun (`Kikugozu`) inside English."""
        triggered, _ = _looks_like_romaji_japanese(
            "July, August, September, October. Which one? The Kikugozu."
        )
        assert not triggered

    def test_d960_leak_6_single_japanese_name_in_english(self):
        """`Mr. Nakasawa, are you okay, Mr. President?` - text is real
        English with one Japanese surname; the audio was Japanese but
        the heuristic can't tell."""
        triggered, _ = _looks_like_romaji_japanese("Mr. Nakasawa, are you okay, Mr. President?")
        assert not triggered

    def test_d960_leak_8_ambiguous_short_token(self):
        """`Ike, I'm not good.` - `Ike` is ambiguous (Eisenhower's
        nickname AND a Japanese surname); single token, won't trigger."""
        triggered, _ = _looks_like_romaji_japanese("Ike, I'm not good.")
        assert not triggered

    # ── Negatives - must NOT trigger ──────────────────────────────────

    def test_pure_english_control(self):
        triggered, _ = _looks_like_romaji_japanese(
            "It's going to be difficult. Now, now, what was it?"
        )
        assert not triggered

    def test_borrowed_food_terms(self):
        triggered, _ = _looks_like_romaji_japanese("I had sushi and ramen for lunch.")
        assert not triggered

    def test_borrowed_culture_terms(self):
        triggered, _ = _looks_like_romaji_japanese("The karate kid practiced judo at the dojo.")
        assert not triggered

    def test_borrowed_place_names(self):
        triggered, _ = _looks_like_romaji_japanese("Tokyo Marathon is in March.")
        assert not triggered

    def test_english_with_one_japanese_proper_noun(self):
        triggered, _ = _looks_like_romaji_japanese("We met with the Sony team yesterday.")
        assert not triggered

    def test_short_text(self):
        triggered, _ = _looks_like_romaji_japanese("kai")
        assert not triggered
        triggered, _ = _looks_like_romaji_japanese("kai sen")
        assert not triggered  # 2 tokens < 3 floor

    def test_anglo_japanese_name_list(self):
        """Allowlisted Anglo-JA names shouldn't fire on a name list
        like `Sara, Mike, Naomi`. False-positive guard."""
        triggered, _ = _looks_like_romaji_japanese("Sara, Mike, Naomi went home early.")
        assert not triggered

    def test_empty(self):
        triggered, reason = _looks_like_romaji_japanese("")
        assert not triggered
        assert reason == ""
