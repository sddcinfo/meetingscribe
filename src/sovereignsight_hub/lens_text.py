"""Grapheme-safe bounding of text destined for a GO3 lens slot.

The lens caption area is a small fixed window (a handful of short lines), so a
long note or a long translation has to be trimmed before it is written. Two
rules matter: the trim must never cut a multi-byte character in half (Japanese
renders one code point per glyph, so a byte-level cut would corrupt a character
on the lens), and it must respect explicit line breaks the caller put in.

Kept as its own pure module so the writer stays under the file-size ceiling and
so the budget can be unit-tested without any Bluetooth.
"""

from __future__ import annotations

import unicodedata

# Per-line character budget and line count for a lens slot. These are GO3-lens
# DEFAULTS to be calibrated against real hardware later: the on-glass caption
# window's true width was never measured in characters, so treat these as a safe
# starting point, not a validated constant.
LENS_LINE_CHARS = 24
LENS_MAX_LINES = 2


def _grapheme_clusters(text: str) -> list[str]:
    """Split ``text`` into grapheme clusters: a base char plus its combining marks.

    Dependency-free and deliberately narrow: it groups each base character with
    any following Unicode combining marks so a diacritic is never separated from
    its base, and (because Python iterates by code point) it never splits a
    multi-byte character. That is all the lens needs, since Japanese is one code
    point per glyph and each becomes its own cluster. Full UAX #29 segmentation
    (ZWJ emoji sequences, regional indicators) is out of scope: the lens shows
    translated meeting text, not emoji art.
    """
    clusters: list[str] = []
    for ch in text:
        if clusters and unicodedata.combining(ch):
            clusters[-1] += ch
        else:
            clusters.append(ch)
    return clusters


def bound_lens_text(
    text: str, *, line_chars: int = LENS_LINE_CHARS, max_lines: int = LENS_MAX_LINES
) -> str:
    """Bound ``text`` to at most ``max_lines`` lines of ``line_chars`` graphemes.

    Explicit ``\\n`` breaks are honored first (each is a hard line the lens
    renders), then any line that overflows the per-line budget is hard-wrapped on
    a grapheme boundary. Lines past ``max_lines`` are dropped because the lens
    slot only shows that many. Never splits a grapheme cluster, so multi-byte
    Japanese is never cut mid-character.
    """
    lines: list[str] = []
    for segment in text.split("\n"):
        if len(lines) >= max_lines:
            break
        clusters = _grapheme_clusters(segment)
        if not clusters:
            # An explicit empty segment (a bare newline the caller inserted) is a
            # deliberate blank line, so it spends a line rather than vanishing.
            lines.append("")
            continue
        for start in range(0, len(clusters), line_chars):
            if len(lines) >= max_lines:
                break
            lines.append("".join(clusters[start : start + line_chars]))
    return "\n".join(lines[:max_lines])
