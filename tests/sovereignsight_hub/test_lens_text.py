"""Grapheme-safe two-line bounding for a GO3 lens slot.

Proves the four cases the lens needs: a long Latin line wraps then truncates at
the budget, long Japanese is never cut mid-character, an explicit newline is a
hard break, and a mix of half-width and full-width text counts one budget unit
per grapheme (not per display column). The budget is imported, not hardcoded, so
the tests survive a later hardware calibration of LENS_LINE_CHARS.
"""

from __future__ import annotations

from sovereignsight_hub.lens_text import (
    LENS_LINE_CHARS,
    LENS_MAX_LINES,
    bound_lens_text,
)

# U+FFFD REPLACEMENT CHARACTER: what a byte-level cut of a multi-byte character
# would leave behind. Its absence proves nothing was split mid-grapheme.
_REPLACEMENT = "�"
# base "e" + U+0301 COMBINING ACUTE ACCENT: one grapheme cluster, two code points.
_ACCENTED = "é"
_COMBINING_ACUTE = "́"


def test_long_latin_wraps_then_truncates_at_the_budget():
    out = bound_lens_text("a" * (LENS_LINE_CHARS * 5))
    lines = out.split("\n")
    # At most max_lines lines survive, each exactly the per-line budget.
    assert len(lines) == LENS_MAX_LINES
    for line in lines:
        assert len(line) == LENS_LINE_CHARS


def test_long_japanese_is_never_split_mid_character():
    original = "あ" * (LENS_LINE_CHARS * 5)
    out = bound_lens_text(original)
    lines = out.split("\n")
    assert len(lines) == LENS_MAX_LINES
    for line in lines:
        assert len(line) <= LENS_LINE_CHARS
    joined = "".join(lines)
    # Every kept character is whole: the output is a clean grapheme prefix of the
    # input, with no replacement char from a byte-level cut.
    assert joined == original[: LENS_LINE_CHARS * LENS_MAX_LINES]
    assert _REPLACEMENT not in out


def test_combining_mark_stays_with_its_base():
    out = bound_lens_text(_ACCENTED * (LENS_LINE_CHARS + 3))
    for line in out.split("\n"):
        # A line is only ever whole clusters, so stripping them leaves nothing and
        # no line ever starts with a bare combining mark.
        assert line.replace(_ACCENTED, "") == ""
        assert not line.startswith(_COMBINING_ACUTE)


def test_explicit_newline_is_a_hard_line_break():
    assert bound_lens_text("top\nbottom") == "top\nbottom"


def test_lines_past_the_maximum_are_dropped():
    lines_in = [f"line{i}" for i in range(LENS_MAX_LINES + 2)]
    out = bound_lens_text("\n".join(lines_in))
    assert out.split("\n") == lines_in[:LENS_MAX_LINES]


def test_mixed_width_counts_one_budget_unit_per_grapheme():
    # One half-width + one full-width char per unit: both count as a single
    # grapheme toward the budget (character budget, not display-column width).
    unit = "aあ"
    text = unit * LENS_LINE_CHARS
    out = bound_lens_text(text)
    lines = out.split("\n")
    assert len(lines) == LENS_MAX_LINES
    for line in lines:
        assert len(line) == LENS_LINE_CHARS
    assert "".join(lines) == text[: LENS_LINE_CHARS * LENS_MAX_LINES]
    assert _REPLACEMENT not in out


def test_empty_string_bounds_to_empty():
    assert bound_lens_text("") == ""
