"""Shared ASR filtering and normalization utilities.

Used by the vLLM Qwen3-ASR backend for hallucination detection,
language normalization, and response parsing.
"""

from __future__ import annotations

import re
from collections import Counter

# Known hallucination patterns produced by Whisper-family models
_HALLUCINATIONS = {
    "thank you for watching",
    "thanks for watching",
    "please subscribe",
    "ご視聴ありがとうございました",
    "チャンネル登録",
    "字幕",
    "subtitles",
}

_LOW_VALUE_ENGLISH_FRAGMENTS = {
    "the",
    "so",
    "im",
    "i'm",
    "um",
    "uh",
    "ah",
    "oh",
    "ok",
    "okay",
    "yeah",
    "yes",
    "no",
    "right",
    "eight",
}


def _is_hallucination(text: str) -> bool:
    """Detect common ASR hallucination patterns."""
    lower = text.lower().strip()
    for p in _HALLUCINATIONS:
        if p in lower:
            return True
    words = lower.split()
    if len(words) >= 3 and words[0] == words[1] == words[2]:
        return True
    stripped = lower.replace(" ", "").replace(",", "").replace(".", "")
    if len(stripped) >= 4:
        _most, count = Counter(stripped).most_common(1)[0]
        if count / len(stripped) > 0.5:
            return True
    return any(len(word) > 60 for word in text.split())


def _is_low_value_english_fragment(text: str) -> bool:
    """Return true for tiny English ASR fragments that add more noise than value.

    Qwen3-ASR sometimes emits one-word English snippets from short Japanese
    audio tails, especially after live input has fallen behind. Dropping only
    ultra-short Latin fragments is a conservative quality tradeoff: it removes
    pathological translation/TTS churn while preserving complete English turns.
    """
    lower = text.lower().strip()
    compact = re.sub(r"[^a-z']+", "", lower)
    if compact in _LOW_VALUE_ENGLISH_FRAGMENTS:
        return True
    words = re.findall(r"[a-z']+", lower)
    return len(words) == 1 and len(words[0]) <= 3


def _normalize_language(lang: str) -> str:
    """Normalize any ASR language name/code to an ISO 639-1 code.

    Uses the centralized language registry. Returns "unknown" for
    unrecognized languages.
    """
    from meeting_scribe.languages import normalize_language

    return normalize_language(lang)


def _detect_language_from_text(text: str) -> str:
    """Heuristic language detection from text content.

    Uses script analysis (CJK, Hangul, Kana, Latin, etc.) to guess
    the language when ASR doesn't provide it.
    """
    if not text or len(text.strip()) < 2:
        return "unknown"

    total = len(text.replace(" ", ""))
    if total == 0:
        return "unknown"

    cjk = len(re.findall(r"[\u3000-\u9fff\uff00-\uffef]", text))
    kana = len(re.findall(r"[\u3040-\u30ff]", text))
    hangul = len(re.findall(r"[\uac00-\ud7af\u1100-\u11ff]", text))
    cyrillic = len(re.findall(r"[\u0400-\u04ff]", text))
    arabic = len(re.findall(r"[\u0600-\u06ff]", text))
    thai = len(re.findall(r"[\u0e00-\u0e7f]", text))
    devanagari = len(re.findall(r"[\u0900-\u097f]", text))

    ratio_cjk = cjk / total

    # Japanese: has kana (hiragana/katakana)
    if kana > 0 and ratio_cjk > 0.3:
        return "ja"
    # Korean: has hangul
    if hangul > 0 and hangul / total > 0.3:
        return "ko"
    # Chinese: CJK without kana or hangul
    if ratio_cjk > 0.5 and kana == 0 and hangul == 0:
        return "zh"
    # Russian/Ukrainian: Cyrillic
    if cyrillic / total > 0.3:
        return "ru"
    # Arabic
    if arabic / total > 0.3:
        return "ar"
    # Thai
    if thai / total > 0.3:
        return "th"
    # Hindi/Devanagari
    if devanagari / total > 0.3:
        return "hi"
    # Latin script - default to "en" (most common), but could be fr/de/es/etc.
    if ratio_cjk < 0.1:
        return "en"

    return "unknown"


# ── Romaji-Japanese ASR-leak detector ───────────────────────────────────
#
# Qwen3-ASR will occasionally tag Japanese audio as English and emit a
# Hepburn transliteration - `Speedo, kai sen gata ni tsuite wa marukawa.`
# instead of スピード／海戦形態／丸紅. The script-based pair check classifies
# this as Latin → "en" so the existing in-pair / out-of-pair guards never
# fire, and the translator dutifully back-translates the romaji into clean
# kanji on the JA side, hiding the original error end-to-end. This helper
# spots the obvious cases (≥3 consecutive Hepburn-decomposable tokens, or
# a Japanese-honorific suffix) with very low false-positive risk.

# Standard Hepburn moras, plus the palatalised set, plus a few common long-
# vowel codas. The set is closed under doubled-consonant prefix (kk/tt/pp/
# ss/cc) - we strip up to one repeated leading consonant before lookup.
_HEPBURN_SYLLABLES: frozenset[str] = frozenset(
    {
        # Plain CV
        "ka",
        "ki",
        "ku",
        "ke",
        "ko",
        "ga",
        "gi",
        "gu",
        "ge",
        "go",
        "sa",
        "shi",
        "su",
        "se",
        "so",
        "za",
        "ji",
        "zu",
        "ze",
        "zo",
        "ta",
        "chi",
        "tsu",
        "te",
        "to",
        "da",
        "de",
        "do",
        "na",
        "ni",
        "nu",
        "ne",
        "no",
        "ha",
        "hi",
        "fu",
        "he",
        "ho",
        "ba",
        "bi",
        "bu",
        "be",
        "bo",
        "pa",
        "pi",
        "pu",
        "pe",
        "po",
        "ma",
        "mi",
        "mu",
        "me",
        "mo",
        "ya",
        "yu",
        "yo",
        "ra",
        "ri",
        "ru",
        "re",
        "ro",
        "wa",
        "wo",
        # Palatalised CyV
        "kya",
        "kyu",
        "kyo",
        "gya",
        "gyu",
        "gyo",
        "sha",
        "shu",
        "sho",
        "ja",
        "ju",
        "jo",
        "cha",
        "chu",
        "cho",
        "nya",
        "nyu",
        "nyo",
        "hya",
        "hyu",
        "hyo",
        "bya",
        "byu",
        "byo",
        "pya",
        "pyu",
        "pyo",
        "mya",
        "myu",
        "myo",
        "rya",
        "ryu",
        "ryo",
        # Terminal mora + long vowels (allow trailing as a coda only).
        "n",
        "aa",
        "ii",
        "uu",
        "ee",
        "oo",
        "ou",
        # Bare vowels - appear in a few real words (ai, oi, ue …) and the
        # decomposition table needs them to chain.
        "a",
        "i",
        "u",
        "e",
        "o",
    }
)

# Borrowed-into-English (or proper-noun) tokens whose surface form happens
# to be 100% Hepburn-decomposable. Without this allowlist a sentence like
# "I had sushi and ramen for lunch" or "We met the Sara/Mike/Naomi team"
# would trip the run-length rule with no cost to the user. Liberal by
# design - false-positives are user-facing dropped segments.
_BORROWED_EN_ALLOWLIST: frozenset[str] = frozenset(
    {
        # Food / lifestyle borrowings
        "sushi",
        "sashimi",
        "ramen",
        "udon",
        "soba",
        "miso",
        "mochi",
        "tofu",
        "tempura",
        "teriyaki",
        "wasabi",
        "nori",
        "bento",
        "sake",
        "edamame",
        "matcha",
        "umami",
        "yakitori",
        "okonomiyaki",
        "shoyu",
        "hibachi",
        "yuzu",
        "natto",
        # Martial arts / culture
        "karate",
        "judo",
        "kendo",
        "aikido",
        "sumo",
        "ninja",
        "samurai",
        "geisha",
        "kimono",
        "yukata",
        "kabuki",
        "noh",
        "haiku",
        "origami",
        "ikebana",
        "bonsai",
        "dojo",
        "sensei",
        "anime",
        "manga",
        "otaku",
        "tatami",
        "futon",
        "shoji",
        "zen",
        "shinto",
        "torii",
        "koi",
        "yen",
        "yakuza",
        # Place names
        "tokyo",
        "kyoto",
        "osaka",
        "yokohama",
        "nagoya",
        "kobe",
        "kyushu",
        "honshu",
        "hokkaido",
        "shikoku",
        "sapporo",
        "fukuoka",
        "okinawa",
        "nara",
        "hiroshima",
        "nagasaki",
        "sendai",
        "akihabara",
        "shibuya",
        "ginza",
        "shinjuku",
        "harajuku",
        "ueno",
        "asakusa",
        "roppongi",
        "fuji",
        "fujisan",
        # Anglo first names of Japanese origin that legitimately appear in
        # English meetings - proactively allowlisted to suppress name-list
        # false-positives. Liberal here is safer than tight.
        "sara",
        "mike",
        "naomi",
        "ken",
        "akira",
        "yuki",
        "hana",
        "aki",
        "yuko",
        "yui",
        "rina",
        "nao",
        "kana",
        "sora",
        "rei",
        # Common short connectors / single letters that aren't real names
        # but happen to decompose; treating them as allowlist makes the
        # rule "≥3 *interesting* romaji in a row", not "≥3 ANY".
        "i",
        "a",
        "an",
        "ah",
        "oh",
        "um",
        # Short English words that happen to be 100% Hepburn-decomposable
        # (e.g. ``are`` = ``a-re``, ``you`` = ``yo-u``, ``one`` = ``o-n-e``).
        # Without these, a single Japanese proper noun like ``Nakasawa``
        # gets falsely flagged once ordinary English follows, because
        # ``are you`` extends the run to 3. These are extremely common
        # in business meetings; the false-positive cost is real.
        #
        # We intentionally do NOT allowlist single-syllable Japanese
        # particles (``ni``, ``wa``, ``ga``, ``mo``, ``ya``, ``de``, ``ka``)
        # - those count toward the run because they ARE Japanese when
        # the audio is JA. They're not common standalone English words.
        "are",
        "you",
        "one",
        "be",
        "me",
        "he",
        "do",
        "go",
        "no",
        "to",
        "so",
        "see",
        "in",
        "on",
        "at",
        "us",
    }
)

# Japanese honorific suffixes that, when attached via a hyphen to a Latin
# token, are an unambiguous tell that the audio was Japanese (e.g.
# "Oda-san", "Tanaka-sensei"). Romanised honorifics aren't English usage.
# The trailing-`s` form (`-sans`?) doesn't exist; the regex below uses a
# word-boundary on the right.
_JA_HONORIFIC_SUFFIX_RE = re.compile(
    r"\b[A-Za-z][A-Za-z']*-(san|sama|chan|kun|sensei|senpai|dono|shi)\b",
    re.IGNORECASE,
)

# Trims a doubled-consonant prefix (kk/tt/pp/ss/cc) once before looking
# the syllable up. "shiattan" → "shi" "at" - "at" isn't a syllable; with
# the leading-doubled-consonant rule, "tta" matches via base "ta".
_DOUBLE_CONSONANT_PREFIX_RE = re.compile(r"^(kk|tt|pp|ss|cc)")


def _decomposes_to_hepburn(token: str) -> bool:
    """True if `token` is 100% built out of Hepburn syllables.

    Greedy longest-match scan. Doubled-consonant moras like ``tta`` resolve
    to the base ``ta`` after stripping the prefix `tt`. Bare ``n`` is a
    valid terminal mora.
    """
    if not token:
        return False
    s = token.lower()
    if not re.fullmatch(r"[a-z']+", s):
        return False
    s = s.replace("'", "")
    if not s:
        return False
    i = 0
    while i < len(s):
        chunk = s[i:]
        # One pass over the doubled-consonant prefixes (kk/tt/pp/ss/cc).
        m = _DOUBLE_CONSONANT_PREFIX_RE.match(chunk)
        if m:
            # The doubled consonant always introduces a new syllable; the
            # first repeated letter belongs to the boundary, the second to
            # the next syllable. Advance one char and keep scanning.
            i += 1
            continue
        # Greedy longest-syllable match (3 → 2 → 1 chars).
        matched = False
        for size in (3, 2, 1):
            if size > len(chunk):
                continue
            cand = chunk[:size]
            if cand in _HEPBURN_SYLLABLES:
                i += size
                matched = True
                break
        if not matched:
            return False
    return True


def _looks_like_romaji_japanese(text: str) -> tuple[bool, str]:
    """Return ``(triggered, reason)`` for obvious romaji-Japanese leaks.

    Conservative - only fires on two high-confidence patterns:

    * **Honorific suffix.** ``Oda-san`` / ``Tanaka-sensei`` is unambiguously
      Japanese. Romanised honorifics don't appear in English usage.
    * **Run of ≥3 consecutive non-allowlist Hepburn-decomposable tokens.**
      Stopwords like ``to``/``no``/``so``/``wa``/``ni``/``ga``/``mo``/``ya``
      that happen to be both English particles and valid Hepburn syllables
      do NOT break the run - they are the most common JA particles too, and
      excluding them broke leak detection on `Mo ya to shiattan.` in an
      earlier iteration of this guard.

    Does NOT fire on a single romaji proper noun in an English sentence,
    on borrowed-into-English words (sushi/karate/Tokyo/Sara/Mike/Naomi -
    see ``_BORROWED_EN_ALLOWLIST``), or on segments with fewer than 3
    qualifying tokens. False negatives in those cases are the cost of
    keeping false positives near zero.
    """
    if not text:
        return False, ""

    if _JA_HONORIFIC_SUFFIX_RE.search(text):
        return True, "honorific"

    tokens = re.findall(r"[A-Za-z][A-Za-z']*", text)
    if len(tokens) < 3:
        return False, ""

    run = 0
    best_run = 0
    for tok in tokens:
        low = tok.lower().replace("'", "")
        if low in _BORROWED_EN_ALLOWLIST:
            # Allowlisted tokens are *neutral*: they neither extend the run
            # nor break it. A list like "Sara, Mike, ramen" shouldn't fire
            # just because three Anglo-JA borrowings sit side by side.
            continue
        if _decomposes_to_hepburn(low):
            run += 1
            if run > best_run:
                best_run = run
        else:
            run = 0
    if best_run >= 3:
        return True, f"run={best_run}"
    return False, ""


def _parse_qwen3_asr_response(raw: str) -> tuple[str, str]:
    """Parse Qwen3-ASR response format.

    Qwen3-ASR returns: "language English<asr_text>actual transcribed text"
    Returns: (text, language_code)
    """
    if not raw:
        return "", "unknown"

    # The wire format is language X<asr_text>Y; pull language and text out
    if "<asr_text>" in raw:
        prefix, _, text = raw.partition("<asr_text>")
        text = text.strip()

        # Parse language from prefix: "language English" or "language Japanese"
        lang_raw = prefix.replace("language", "").strip()
        lang = _normalize_language(lang_raw)

        return text, lang

    # Fallback: no special tokens, just text
    return raw.strip(), _detect_language_from_text(raw)
