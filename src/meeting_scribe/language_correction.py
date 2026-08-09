"""Post-correction of ASR-tagged language using lingua.

Qwen3-ASR has a strong English bias on Germanic/Romance speech: Dutch,
German, Norwegian, Swedish, sometimes Spanish/Italian get confidently
mislabeled as English. The system-prompt fix (naming the meeting's
languages explicitly) helps but doesn't eliminate the bias - we still
saw 53/64 Dutch segments tagged ``en``.

This module gives every segment a second opinion from
``lingua-language-detector``, **constrained to the meeting's language
pair** (so it can only flip between e.g. nl ↔ en, never to a random
third language). Lingua reports per-language confidences, so we only
override the ASR tag when lingua is confident. Short or ambiguous text
keeps the ASR label.

There's one failure mode lingua **cannot** catch: Qwen3-ASR
transcribing Japanese audio as romaji-Japanese (latin script) and
confidently tagging it ``en``. Lingua's Japanese model is trained on
CJK script only - romaji-Japanese looks like English to it. The
``_detect_romaji_japanese`` helper below is the bridge: a small
heuristic that runs BEFORE lingua and flips the asr_lang to ``ja``
when the text contains enough unique-to-Japanese romaji signatures
(honorifics like ``-san``, verb endings like ``desu``, etc.) and the
meeting pair includes ``ja``.

Falls back to a no-op if lingua isn't installed.

Instrumentation: every call updates module-level counters
(``correction_stats``) so callers can measure latency and override
rates per language pair. The stats are intentionally process-global -
the live ASR backend and the reprocess pipeline both feed into the
same counters so a benchmark script can read them via ``snapshot()``.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Iterable
from threading import Lock

logger = logging.getLogger(__name__)


# ── Instrumentation ─────────────────────────────────────────────
class _CorrectionStats:
    """Thread-safe rolling counters for the lingua post-corrector.

    Tracked per (asr_lang, corrected_lang) pair so a benchmark / status
    endpoint can show "Dutch meetings: 45% of en-tagged segments
    corrected to nl, mean latency 2.1ms".
    """

    __slots__ = (
        "_lock",
        "_started_at",
        "calls",
        "kept",
        "max_latency_ms",
        "overridden",
        "override_pairs",
        "skipped_no_detector",
        "skipped_short",
        "total_latency_ms",
    )

    def __init__(self) -> None:
        self._lock = Lock()
        self.calls = 0
        self.skipped_short = 0
        self.skipped_no_detector = 0
        self.kept = 0
        self.overridden = 0
        # ``"asr_lang→corrected_lang"`` → count
        self.override_pairs: dict[str, int] = {}
        self.total_latency_ms = 0.0
        self.max_latency_ms = 0.0
        self._started_at = time.time()

    def record(
        self,
        *,
        outcome: str,  # one of: "skipped_short", "skipped_no_detector", "kept", "overridden"
        asr_lang: str = "",
        corrected: str = "",
        latency_ms: float = 0.0,
    ) -> None:
        with self._lock:
            self.calls += 1
            self.total_latency_ms += latency_ms
            if latency_ms > self.max_latency_ms:
                self.max_latency_ms = latency_ms
            if outcome == "skipped_short":
                self.skipped_short += 1
            elif outcome == "skipped_no_detector":
                self.skipped_no_detector += 1
            elif outcome == "kept":
                self.kept += 1
            elif outcome == "overridden":
                self.overridden += 1
                k = f"{asr_lang}→{corrected}"
                self.override_pairs[k] = self.override_pairs.get(k, 0) + 1

    def snapshot(self) -> dict:
        with self._lock:
            mean = (self.total_latency_ms / self.calls) if self.calls else 0.0
            graded = (self.overridden + self.kept) or 1
            return {
                "started_at": self._started_at,
                "uptime_s": round(time.time() - self._started_at, 1),
                "calls": self.calls,
                "skipped_short": self.skipped_short,
                "skipped_no_detector": self.skipped_no_detector,
                "kept": self.kept,
                "overridden": self.overridden,
                "override_rate": round(self.overridden / graded, 4),
                "mean_latency_ms": round(mean, 3),
                "max_latency_ms": round(self.max_latency_ms, 3),
                "override_pairs": dict(self.override_pairs),
            }

    def reset(self) -> None:
        with self._lock:
            self.calls = 0
            self.skipped_short = 0
            self.skipped_no_detector = 0
            self.kept = 0
            self.overridden = 0
            self.override_pairs = {}
            self.total_latency_ms = 0.0
            self.max_latency_ms = 0.0
            self._started_at = time.time()


correction_stats = _CorrectionStats()

# Per-language-pair detector cache. Lingua loads its models lazily, so the
# first detection in a pair is slower (~1s); subsequent calls are fast.
_DETECTOR_CACHE: dict[frozenset[str], object] = {}
_CACHE_LOCK = Lock()

# ISO-639-1 → lingua Language enum mapping. Limited to the languages the
# meeting registry supports + a few common neighbors that the ASR might
# misclassify into. New entries here just need: (a) a Language member
# in lingua, (b) an ISO code we already use elsewhere.
# Lingua splits some languages by orthography (Norwegian → BOKMAL/NYNORSK,
# Chinese has SIMPLIFIED/TRADITIONAL etc.). We pick the dominant variant
# for ISO codes that don't carry that distinction. ``no`` is intentionally
# omitted - lingua has no umbrella ``NORWEGIAN`` member, and we don't
# currently support Norwegian as a meeting language.
_ISO_TO_LINGUA = {
    "en": "ENGLISH",
    "ja": "JAPANESE",
    "zh": "CHINESE",
    "ko": "KOREAN",
    "nl": "DUTCH",
    "de": "GERMAN",
    "fr": "FRENCH",
    "es": "SPANISH",
    "it": "ITALIAN",
    "pt": "PORTUGUESE",
    "ru": "RUSSIAN",
    "sv": "SWEDISH",
    "da": "DANISH",
    "fi": "FINNISH",
    "pl": "POLISH",
    "tr": "TURKISH",
    "ar": "ARABIC",
    "vi": "VIETNAMESE",
    "th": "THAI",
    "id": "INDONESIAN",
}

# Override only when lingua is THIS confident the ASR was wrong.
# Tuned against the Dutch test case (e5b376b2): a value of 0.65 catches
# the obvious mislabels while leaving short/ambiguous segments alone.
_OVERRIDE_MIN_CONFIDENCE = 0.65

# Skip very short text - lingua needs ~3 words to be reliable. Below
# this we just trust ASR.
_MIN_TEXT_CHARS = 8


# ── Romaji-Japanese signature detector ──────────────────────────
#
# Triggered for the failure mode where Qwen3-ASR transcribes Japanese
# audio as latin-script romaji AND tags it ``en``. Concrete production
# example from meeting eaa94736-cb64-431d-8ea6-f91481a23bb2:
# asr_lang="en", text="Natta, tte kani ya se, kyou de fushika ne, hai."
# Lingua's CJK Japanese model has no training on this - it sees latin
# script and keeps the ``en`` tag. This heuristic runs before lingua,
# constrained to meetings whose language pair includes ``ja``.

# Strong romaji words - extremely unlikely to appear in English.
_ROMAJI_STRONG = frozenset(
    {
        # Honorifics + relational
        "san",
        "kun",
        "chan",
        "sama",
        "senpai",
        "kohai",
        "sensei",
        # Polite verb endings (whole-word matches; suffix matches handled below)
        "desu",
        "masu",
        "mashita",
        "deshita",
        "darou",
        "deshou",
        # Greetings / closings
        "arigato",
        "arigatou",
        "domo",
        "doumo",
        "sumimasen",
        "kudasai",
        "konnichiwa",
        "konbanwa",
        "ohayou",
        "oyasumi",
        # Pronouns
        "watashi",
        "boku",
        "ore",
        "anata",
        # Time / state nouns
        "kyou",
        "ashita",
        "kinou",
        "ima",
        "moto",
        # Affirmation / negation / fillers
        "daijoubu",
        "sou",
        "iie",
        "gomen",
        "nasai",
        "hai",
        "naruhodo",
        # Distinctive nouns from the production romaji case
        "natta",
        "kani",
        "kana",
    }
)

# Assistive romaji tokens - common Japanese particles + interrogatives.
# Less unique (some collide with English fragments like "to", "no"),
# so we only count these toward the romaji score when paired with
# stronger evidence.
_ROMAJI_ASSIST = frozenset(
    {
        "wa",
        "ga",
        "wo",
        "ni",
        "ne",
        "yo",
        "ka",
        "tte",
        "mo",
        "ya",
        "de",
        "kara",
        "made",
        "kare",
        "kanojo",
        "nani",
        "nan",
        "dare",
        "doko",
        "itsu",
        "naze",
        "dou",
        "totemo",
        "hontou",
        "fushika",  # observed JA noun-mistranscription in the production romaji case
        "se",  # observed JA fragment in the same case
    }
)

# Hyphenated honorifics: ``-san``, ``-kun``, ``-chan``, etc. when
# attached to proper nouns. Counted as strong evidence because the
# hyphen + honorific pattern is essentially impossible in English.
_ROMAJI_HONORIFIC_SUFFIX_RE = re.compile(
    r"-(?:san|kun|chan|sama|senpai|kohai|sensei)\b",
    re.IGNORECASE,
)

# Latin-letter word tokenizer. Word-boundary based; preserves
# apostrophes (for English contractions). Strips punctuation and digits.
_LATIN_WORD_RE = re.compile(r"[A-Za-z][A-Za-z']*")

# Common English function/content words. High density of these →
# the text is genuinely English even if a few JA words leaked in.
# Kept small + focused on words that appear in nearly every English
# sentence - listing 500 stopwords would slow no path that matters.
_ENGLISH_FUNCTION = frozenset(
    {
        "the",
        "a",
        "an",
        "of",
        "and",
        "or",
        "but",
        "if",
        "then",
        "when",
        "in",
        "on",
        "at",
        "with",
        "from",
        "this",
        "that",
        "these",
        "those",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "will",
        "would",
        "can",
        "could",
        "should",
        "may",
        "might",
        "has",
        "have",
        "had",
        "do",
        "does",
        "did",
        "you",
        "your",
        "yours",
        "my",
        "mine",
        "our",
        "ours",
        "their",
        "his",
        "her",
        "hers",
        "its",
        "i",
        "we",
        "he",
        "she",
        "they",
        "it",
        "what",
        "where",
        "which",
        "who",
        "whom",
        "whose",
        "while",
        "why",
        "because",
        "since",
        "as",
        "all",
        "some",
        "any",
        "not",
        "no",
        "so",
        "too",
        "very",
        "just",
        "also",
        "than",
        "though",
    }
)

# Tuned against the production romaji case + the negative cases listed
# in tests/test_language_correction_romaji.py. Conservative - better
# to miss a romaji-flip than to falsely flip an English segment.
_ROMAJI_MIN_STRONG_HITS = 2
_ROMAJI_MIN_HONORIFIC_HITS = 2
_ROMAJI_MIN_MIXED_RATIO = 0.30  # (strong + assist + honorific) / total_words
_ROMAJI_BLOCK_ENGLISH_RATIO = 0.40  # if English-function density ≥ this AND
# honorific-hits < threshold, refuse to flip


def _detect_romaji_japanese(text: str) -> bool:
    """Return True when ``text`` looks like latin-script romanised Japanese.

    The detector is conservative by construction:

    1. ≥2 STRONG romaji signatures (`san`, `desu`, `arigato`, …) → flip.
    2. ≥2 hyphenated honorifics (`Tanaka-san`, `Kato-san`, …) → flip.
    3. ≥1 STRONG signature AND romaji density ≥ 30% of word tokens → flip.
    4. Otherwise: don't flip. Lingua + the existing ASR tag stand.

    Hard block: if English-function-word density is ≥ 40% AND we have
    fewer than 2 hyphenated honorifics, the text is genuinely English
    (code-switched mention of one JA word doesn't change the language).
    """
    words_with_case = _LATIN_WORD_RE.findall(text)
    words = [w.lower() for w in words_with_case]
    if not words:
        return False
    total = len(words)
    if total < 3:
        # Too short to score reliably; let lingua + the existing path
        # decide.
        return False

    strong_hits = sum(1 for w in words if w in _ROMAJI_STRONG)
    assist_hits = sum(1 for w in words if w in _ROMAJI_ASSIST)
    honorific_hits = len(_ROMAJI_HONORIFIC_SUFFIX_RE.findall(text))
    english_hits = sum(1 for w in words if w in _ENGLISH_FUNCTION)

    english_ratio = english_hits / total

    if english_ratio >= _ROMAJI_BLOCK_ENGLISH_RATIO and honorific_hits < _ROMAJI_MIN_HONORIFIC_HITS:
        return False

    if strong_hits >= _ROMAJI_MIN_STRONG_HITS:
        return True
    if honorific_hits >= _ROMAJI_MIN_HONORIFIC_HITS:
        return True

    romaji_ratio = (strong_hits + assist_hits + honorific_hits) / total
    return strong_hits >= 1 and romaji_ratio >= _ROMAJI_MIN_MIXED_RATIO


def _is_lingua_available() -> bool:
    try:
        import lingua  # type: ignore[import-not-found]  # noqa: F401

        return True
    except Exception:
        return False


def _build_detector(pair: frozenset[str]):
    """Build (and cache) a lingua detector constrained to the given codes."""
    try:
        from lingua import Language, LanguageDetectorBuilder
    except Exception:
        return None

    langs = []
    for code in pair:
        name = _ISO_TO_LINGUA.get(code)
        if name and hasattr(Language, name):
            langs.append(getattr(Language, name))
    if len(langs) < 2:
        # Lingua requires at least 2 languages to disambiguate.
        return None

    return (
        LanguageDetectorBuilder.from_languages(*langs)
        .with_low_accuracy_mode()  # faster, fine for ≥2-word text
        .build()
    )


def _get_detector(meeting_pair: Iterable[str]):
    """Return a (cached) detector constrained to ``meeting_pair`` codes."""
    pair = frozenset(c.lower() for c in meeting_pair if c)
    if not pair:
        return None
    with _CACHE_LOCK:
        det = _DETECTOR_CACHE.get(pair)
        if det is None:
            det = _build_detector(pair)
            if det is not None:
                _DETECTOR_CACHE[pair] = det
    return det


def correct_segment_language(
    text: str,
    asr_lang: str,
    meeting_pair: Iterable[str],
) -> str:
    """Second-opinion an ASR language tag against lingua.

    Returns either the original ``asr_lang`` (no change) or a corrected
    code from ``meeting_pair`` if lingua is confidently disagreeing.

    Conservative by design - we only override when:
      * lingua is installed
      * meeting_pair has at least 2 codes lingua knows
      * text is long enough to be reliable
      * lingua's confidence on its top pick is ≥ the threshold AND
        the top pick differs from the ASR tag

    Otherwise we trust the ASR. Always cheap on the no-op path.

    Every call updates ``correction_stats`` so a benchmark / status
    endpoint can show override rates and per-call latency.
    """
    t0 = time.perf_counter()
    if not text or len(text.strip()) < _MIN_TEXT_CHARS:
        correction_stats.record(
            outcome="skipped_short",
            latency_ms=(time.perf_counter() - t0) * 1000,
        )
        return asr_lang

    pair = [c.lower() for c in meeting_pair if c]
    if len(pair) < 2:
        correction_stats.record(
            outcome="skipped_no_detector",
            latency_ms=(time.perf_counter() - t0) * 1000,
        )
        return asr_lang

    asr_lc = (asr_lang or "").lower()

    # Romaji-Japanese pre-check: runs BEFORE lingua because lingua's
    # CJK Japanese model treats romaji-Japanese as English (no training
    # on the latin-script variant). Only fires when the meeting pair
    # actually includes Japanese - keeps the no-op path on non-JA
    # meetings cheap.
    if asr_lc in {"en", "english"} and "ja" in pair and _detect_romaji_japanese(text):
        latency_ms = (time.perf_counter() - t0) * 1000
        logger.info(
            "Romaji-Japanese detector flipped ASR tag: %r → 'ja' (%.1fms) on %r",
            asr_lang,
            latency_ms,
            text[:60],
        )
        correction_stats.record(
            outcome="overridden",
            asr_lang=asr_lc,
            corrected="ja",
            latency_ms=latency_ms,
        )
        return "ja"

    detector = _get_detector(pair)
    if detector is None:
        correction_stats.record(
            outcome="skipped_no_detector",
            latency_ms=(time.perf_counter() - t0) * 1000,
        )
        return asr_lang

    try:
        confs = detector.compute_language_confidence_values(text)
    except Exception:
        logger.debug("lingua detection raised", exc_info=True)
        correction_stats.record(
            outcome="kept",
            asr_lang=asr_lc,
            latency_ms=(time.perf_counter() - t0) * 1000,
        )
        return asr_lang
    if not confs:
        correction_stats.record(
            outcome="kept",
            asr_lang=asr_lc,
            latency_ms=(time.perf_counter() - t0) * 1000,
        )
        return asr_lang

    top = confs[0]
    top_score = float(getattr(top, "value", 0.0))
    top_name = getattr(top.language, "name", "")
    top_iso = next(
        (iso for iso, name in _ISO_TO_LINGUA.items() if name == top_name),
        None,
    )
    if not top_iso:
        correction_stats.record(
            outcome="kept",
            asr_lang=asr_lc,
            latency_ms=(time.perf_counter() - t0) * 1000,
        )
        return asr_lang

    # Lingua agrees with ASR - leave it.
    if top_iso == asr_lc:
        correction_stats.record(
            outcome="kept",
            asr_lang=asr_lc,
            latency_ms=(time.perf_counter() - t0) * 1000,
        )
        return asr_lang

    # Disagreement - only override if lingua is confident.
    if top_score >= _OVERRIDE_MIN_CONFIDENCE:
        latency_ms = (time.perf_counter() - t0) * 1000
        logger.info(
            "Lingua corrected ASR tag: %r → %r (conf=%.2f, %.1fms) on %r",
            asr_lang,
            top_iso,
            top_score,
            latency_ms,
            text[:40],
        )
        correction_stats.record(
            outcome="overridden",
            asr_lang=asr_lc,
            corrected=top_iso,
            latency_ms=latency_ms,
        )
        return top_iso

    correction_stats.record(
        outcome="kept",
        asr_lang=asr_lc,
        latency_ms=(time.perf_counter() - t0) * 1000,
    )
    return asr_lang
