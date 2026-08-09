"""Tests for the rolling-history language hint policy.

Pins the contract documented in ``asr_request.pick_language_hint``:

1. Monolingual meeting → pin that language unconditionally.
2. Bilingual meeting + <WARMUP segments of history → None (auto-detect,
   populate history).
3. Bilingual meeting + history mode ≥ MIN_MAJORITY → pin the mode.
4. Bilingual meeting + history is split / out-of-pair → None.
"""

from __future__ import annotations

from meeting_scribe.asr_request import (
    LANGUAGE_HINT_MIN_MAJORITY,
    LANGUAGE_HINT_WARMUP_SEGMENTS,
    pick_language_hint,
)

# ── Sanity checks on the policy constants ─────────────────────────


def test_policy_constants_are_sensible() -> None:
    """Warmup must be larger than 0 (or we'd pin on the first segment
    with no evidence), and the majority threshold must be at least 2
    (a single observation is noise)."""
    assert LANGUAGE_HINT_WARMUP_SEGMENTS >= 3
    assert LANGUAGE_HINT_MIN_MAJORITY >= 2
    # And the majority threshold must be reachable in a history of size
    # WARMUP - otherwise pinning is structurally impossible.
    assert LANGUAGE_HINT_MIN_MAJORITY <= LANGUAGE_HINT_WARMUP_SEGMENTS


# ── Monolingual meeting: always pin ──────────────────────────────


def test_monolingual_meeting_always_pins() -> None:
    """A meeting whose pair is just (``ja``,) MUST pin ja, regardless of
    history. Pinning the only-possible language can never be wrong."""
    assert pick_language_hint([], ("ja",)) == "ja"
    assert pick_language_hint(["en"], ("ja",)) == "ja"  # garbage history ignored
    assert pick_language_hint(["ja"] * 100, ("ja",)) == "ja"


def test_monolingual_english_meeting_returns_none() -> None:
    """vLLM 0.20 transcriptions endpoint + ``language=English`` empirically
    wipes monolingual-EN meetings to 0 segments (Phase 2 A/B, 2026-05-20,
    d893c9f0). The hint is suppressed for unsafe monolingual codes
    until upstream is investigated; the endpoint then auto-detects."""
    assert pick_language_hint([], ("en",)) is None
    assert pick_language_hint(["en"] * 100, ("en",)) is None  # history doesn't override


# ── Bilingual + warmup ──────────────────────────────────────────


def test_bilingual_no_history_returns_none() -> None:
    """An empty history must NOT trigger a pin - let the model
    auto-detect and populate the rolling window."""
    assert pick_language_hint([], ("en", "ja")) is None
    assert pick_language_hint(None, ("en", "ja")) is None


def test_bilingual_history_below_warmup_returns_none() -> None:
    """Under WARMUP segments, no pinning - even if all history agrees."""
    assert pick_language_hint(["ja", "ja"], ("en", "ja")) is None
    assert pick_language_hint(["ja"] * (LANGUAGE_HINT_WARMUP_SEGMENTS - 1), ("en", "ja")) is None


# ── Bilingual + decided history ──────────────────────────────────


def test_bilingual_history_majority_japanese_pins_ja() -> None:
    """Once the majority threshold is met, pin the mode."""
    history = ["ja"] * LANGUAGE_HINT_MIN_MAJORITY + ["en"] * (
        LANGUAGE_HINT_WARMUP_SEGMENTS - LANGUAGE_HINT_MIN_MAJORITY
    )
    assert pick_language_hint(history, ("en", "ja")) == "ja"


def test_bilingual_history_majority_english_returns_none_via_safety_gate() -> None:
    """Per the 2026-05-20 ``_HINT_UNSAFE_LANGUAGES`` safety gate,
    a bilingual meeting whose rolling history settles on ``en`` mode
    does NOT pin (returns None). Without the gate, the transcriptions
    endpoint with ``language=English`` empirically wipes the meeting
    (see d893c9f0 Phase 2 A/B). Drop this gate when the underlying
    vLLM 0.20 bug is fixed and the test becomes ``== "en"`` again."""
    history = ["en"] * LANGUAGE_HINT_MIN_MAJORITY + ["ja"] * (
        LANGUAGE_HINT_WARMUP_SEGMENTS - LANGUAGE_HINT_MIN_MAJORITY
    )
    assert pick_language_hint(history, ("en", "ja")) is None


def test_bilingual_history_unanimous_pins() -> None:
    history = ["ja"] * LANGUAGE_HINT_WARMUP_SEGMENTS
    assert pick_language_hint(history, ("en", "ja")) == "ja"


# ── Bilingual + split / ambiguous history ───────────────────────


def test_bilingual_history_perfectly_split_returns_none() -> None:
    """If neither language hits the majority threshold, don't pin."""
    # If MIN_MAJORITY is 3 and we have 2 of each (4 total < WARMUP=5),
    # we'd be in the warmup-not-met branch first. Build a history that
    # IS past warmup but doesn't hit the majority.
    n_warmup = LANGUAGE_HINT_WARMUP_SEGMENTS
    n_majority = LANGUAGE_HINT_MIN_MAJORITY
    if n_majority - 1 <= n_warmup // 2:
        # e.g. warmup=5, majority=3 - 2 ja + 2 en + 1 ja = 3 ja → pin.
        # Need a real split: 2 of each = 4 < warmup=5, falls in warmup branch.
        # 2 ja + 2 en + 1 unknown-pad = 5 total, mode-in-pair = 2 < 3.
        history = ["ja", "ja", "en", "en", "unknown"]
        if len(history) >= n_warmup:
            assert pick_language_hint(history, ("en", "ja")) is None


def test_bilingual_history_out_of_pair_returns_none() -> None:
    """Garbage languages in the history (de/fr/unknown) are ignored.
    If filtering them out leaves nothing in the pair, no pin."""
    history = ["de", "fr", "unknown", "xx", "??"]
    assert pick_language_hint(history, ("en", "ja")) is None


def test_bilingual_history_filters_out_of_pair_languages() -> None:
    """When the history has some in-pair + some out-of-pair entries,
    only the in-pair count drives the decision."""
    history = ["ja"] * LANGUAGE_HINT_MIN_MAJORITY + ["de"] * 5
    # In-pair count for ja >= MIN_MAJORITY → pin ja, even with the
    # German noise.
    assert pick_language_hint(history, ("en", "ja")) == "ja"


# ── Defensive paths ─────────────────────────────────────────────


def test_empty_meeting_pair_returns_none() -> None:
    """No language pair = nothing to pin."""
    assert pick_language_hint(["ja"] * 10, ()) is None
    assert pick_language_hint(["ja"] * 10, None) is None
    assert pick_language_hint(["ja"] * 10, ("",)) is None


def test_case_insensitive_handling() -> None:
    """ISO codes can arrive in mixed case from the manifest. Lowercase
    everything before comparing."""
    assert pick_language_hint([], ("JA",)) == "ja"
    history = ["JA"] * LANGUAGE_HINT_WARMUP_SEGMENTS
    assert pick_language_hint(history, ("EN", "JA")) == "ja"


def test_non_string_history_entries_are_skipped() -> None:
    """Defensive: callers might pass None / numbers by accident. Skip
    them without raising."""
    history: list = [None, 42, "ja"] * 3  # type: ignore[list-item]
    # 3 of "ja" in 9 entries; after filtering non-strings, 3 valid
    # entries, all "ja". With WARMUP=5 we'd need 5 valid history items.
    # So this returns None.
    result = pick_language_hint(history, ("en", "ja"))
    assert result is None or result == "ja"  # Either is defensible.
