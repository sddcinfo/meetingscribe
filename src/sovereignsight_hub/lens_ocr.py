"""Best-effort OCR quality-check: read the lens frame back and score both columns.

The lens renders bright green text on black. Tesseract reads that best after a
green-channel binarize (isolate the phosphor color, threshold, invert so it is
dark text on light). We then score EACH column of the EXACT last-delivered
bilingual pair independently with a char-level coverage measure. Japanese has no
word spacing, so token overlap is unreliable; a char-coverage ratio degrades
gracefully for both scripts.

The verdict is BEST-EFFORT, labeled as such (no statistical calibration):

* ``ok`` only when BOTH columns are covered (a one-column-only or stale frame,
  where the other column is missing, can never read ``ok``),
* ``unavailable`` when Tesseract is absent, the meeting is not EN<->JA (the only
  languages the installed data covers), or there is no delivered pair / it is too
  short to judge (a mid-transition render is ambiguous, not a mismatch),
* ``mismatch`` otherwise.

This is Tesseract-ONLY; a VLM never enters the live recording path. The extractor
is injectable so the scoring is tested with no Tesseract binary installed.
"""

from __future__ import annotations

import difflib
import logging
import unicodedata
from collections.abc import Callable

from .lens_store import Verdict
from .models import DisplayLine

logger = logging.getLogger(__name__)

# An extractor turns frame bytes into recognized text, or None when OCR is not
# available at runtime. Injectable so the scoring is tested without Tesseract.
TextExtractor = Callable[[bytes], "str | None"]

# Tesseract languages the lens can show (English source + Japanese target). The
# check only runs when the delivered pair is within this set.
_OCR_LANGS = "jpn+eng"
_SUPPORTED = {"en", "ja"}

# Fraction of a column's characters that must be found in the read for the column
# to count as matched. Both columns must clear it for an ``ok``. Tuned by eye on
# real frames per the plan (best-effort, not a calibrated bound).
_OK_COVERAGE = 0.6

# Below this many normalized characters a column is too short to judge, so the
# verdict is ``unavailable`` rather than a coin-flip mismatch.
_MIN_CHARS = 3


def _normalize(text: str) -> str:
    """NFKC-fold, drop all whitespace, lowercase: a script-agnostic compare key."""
    folded = unicodedata.normalize("NFKC", text)
    return "".join(folded.split()).lower()


def _coverage(expected: str, ocr: str) -> float:
    """Fraction of ``expected``'s characters that appear (in order) in ``ocr``.

    Measures presence of one column inside the whole read, so the read carrying
    the OTHER column too does not drag the score down (a plain end-to-end ratio
    would). A column that is simply absent scores near zero.
    """
    if not expected:
        return 0.0
    matcher = difflib.SequenceMatcher(None, expected, ocr, autojunk=False)
    matched = sum(block.size for block in matcher.get_matching_blocks())
    return matched / len(expected)


def _tesseract_extract(image: bytes) -> str | None:
    """Default extractor: green-binarize + Tesseract (jpn+eng). None if unavailable.

    Lazy-imports Pillow + pytesseract so importing this module needs neither, and
    returns None on any import/runtime failure (no binary, no language data) so
    the caller downgrades to ``unavailable`` instead of raising into the loop.
    """
    try:
        import io

        import pytesseract
        from PIL import Image
    except ImportError:
        return None
    try:
        img = Image.open(io.BytesIO(image)).convert("RGB")
        green = img.split()[1]
        # Bright phosphor text -> white, dark background -> black, then invert to
        # dark-on-light which Tesseract reads best.
        binary = green.point(lambda v: 0 if v > 110 else 255)
        return pytesseract.image_to_string(binary, lang=_OCR_LANGS)
    except Exception as exc:
        logger.warning("lens OCR extract failed: %s", exc)
        return None


def evaluate(
    image: bytes,
    line: DisplayLine | None,
    *,
    delivered_seq: int | None = None,
    extractor: TextExtractor | None = None,
) -> Verdict:
    """Score a captured frame against the EXACT last-delivered bilingual pair.

    ``line`` is the last SUCCESSFULLY delivered line (its ``original`` +
    ``translation`` are the two columns the lens should be showing right now), or
    None when nothing has been delivered yet. Both columns must match for ``ok``.
    """
    extract = extractor or _tesseract_extract
    ref = f"seq:{delivered_seq}" if delivered_seq is not None else None

    read = extract(image)
    if read is None:
        return Verdict(verdict="unavailable", score=None, delivered_ref=ref)
    if line is None:
        return Verdict(verdict="unavailable", score=None, delivered_ref=ref)
    langs = {line.source_language.lower(), line.target_language.lower()}
    if not langs <= _SUPPORTED:
        return Verdict(verdict="unavailable", score=None, delivered_ref=ref)

    original = _normalize(line.original)
    translation = _normalize(line.translation)
    if len(original) < _MIN_CHARS or len(translation) < _MIN_CHARS:
        return Verdict(verdict="unavailable", score=None, delivered_ref=ref)

    ocr = _normalize(read)
    cov_original = _coverage(original, ocr)
    cov_translation = _coverage(translation, ocr)
    score = round(min(cov_original, cov_translation), 4)
    verdict = (
        "ok" if cov_original >= _OK_COVERAGE and cov_translation >= _OK_COVERAGE else "mismatch"
    )
    return Verdict(verdict=verdict, score=score, delivered_ref=ref)
