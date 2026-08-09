"""Post-ASR correction for Dell/storage sessions, ON by default.

ASR reliably mishears domain terms in technical sessions (PowerStore -> "power
stone", NAS -> "Nasu"). This applies a small curated correction map. The
appliance is a Dell meeting appliance, so the profile is active by default; the
correction is still gated through ``correct_text(active=...)`` so a genuinely
non-Dell meeting can opt OUT (env ``SCRIBE_DELL_GLOSSARY=0`` globally, or
``glossary_profile`` in {none, off, disabled} per meeting). Tradeoff of the
default-on stance: a handful of entries are real-world homophones (e.g. "Nasu"
the place -> NAS), so they will fire outside a Dell context until opted out.

The original ASR text is never mutated in place; callers pass text through
``correct_text`` and decide what to persist. Matching is language-aware:
whole-word for Latin keys, substring for CJK keys.
"""

from __future__ import annotations

import os
import re

from meeting_scribe import content_data

_PROFILE_ENV = "SCRIBE_DELL_GLOSSARY"
# Values (env or per-meeting glossary_profile) that turn the profile OFF.
_DISABLED_VALUES = {"0", "false", "no", "off", "none", "disable", "disabled"}


def profile_active(meta: dict | None = None) -> bool:
    """Whether the Dell correction profile is on for this meeting.

    ON by default (this is a Dell meeting appliance). Disable globally with
    ``SCRIBE_DELL_GLOSSARY`` set to a falsey value (0/false/no/off), or per
    meeting with ``glossary_profile`` in {none, off, disabled} in ``meta.json``.
    """
    env = os.getenv(_PROFILE_ENV)
    if env is not None and env.strip().lower() in _DISABLED_VALUES:
        return False
    return not (meta and str(meta.get("glossary_profile", "")).strip().lower() in _DISABLED_VALUES)


def _compile(
    corrections: dict[str, str],
) -> tuple[list[tuple[re.Pattern[str], str]], list[tuple[str, str]]]:
    latin: list[tuple[re.Pattern[str], str]] = []
    cjk: list[tuple[str, str]] = []
    for bad, good in corrections.items():
        if bad.isascii():
            latin.append((re.compile(rf"\b{re.escape(bad)}\b", re.IGNORECASE), good))
        else:
            cjk.append((bad, good))
    # longest CJK key first so a longer term wins over its prefix
    cjk.sort(key=lambda kv: len(kv[0]), reverse=True)
    return latin, cjk


_LATIN, _CJK = _compile(content_data.load_dell_corrections())

_VOCAB_CACHE: list[str] | None = None


def dell_vocab() -> list[str]:
    """Bundled canonical Dell/storage vocabulary, loaded once and cached.

    Used by the ASR backend for contextual biasing when the profile is active,
    so the model is steered toward the right spelling on the first pass."""
    global _VOCAB_CACHE
    if _VOCAB_CACHE is None:
        try:
            _VOCAB_CACHE = content_data.load_dell_terms()
        except Exception:
            _VOCAB_CACHE = []
    return _VOCAB_CACHE


def correct_text(text: str | None, *, active: bool) -> str:
    """Return ``text`` with Dell-term mishears corrected, when ``active``."""
    if not text or not active:
        return text or ""
    out = text
    for pat, good in _LATIN:
        out = pat.sub(good, out)
    for bad, good in _CJK:
        out = out.replace(bad, good)
    return out
