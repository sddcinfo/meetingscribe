"""Professionalism redaction filter for meeting output.

A bilingual meeting can surface words that are inappropriate for a corporate
setting, either because a participant said them or because ASR/translation
produced them. The headline example: Japanese ASR transcribed ``性的`` (sexual),
a homophone of ``静的`` (static), and the translator faithfully rendered "the
sexual one" into a customer meeting.

This module hard-redacts such terms (replaces them with ``[redacted]``) on every
user-facing output path. It is deliberately aggressive but precise:

* English matching is whole-word only, so ``ass`` never fires inside
  ``ambassador``/``assessment``/``passes``/``assets``/``class``.
* The curated lists already exclude a corporate allowlist (our own tooling words
  like ``git`` and ``kill``, common business names, and identity/orientation
  terms, which must never be auto-redacted). See
  ``content_data/wordlists/SOURCES.md``.

Flags returned to callers never carry the matched term by default, so logs and
the analysis report cannot reintroduce the very words being suppressed. Pass
``debug=True`` only from an admin/maintainer path to see the raw match.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass

from meeting_scribe import content_data

PLACEHOLDER = "[redacted]"


@dataclass(frozen=True)
class Flag:
    """A single redaction, with no banned text unless ``debug`` is set."""

    rule_id: str  # stable, non-revealing id (lang + short hash of the term)
    category: str
    language: str
    start: int
    end: int
    redacted_snippet: str  # the placeholder, never the matched term
    matched: str | None = None  # populated only when debug=True


def _rule_id(lang: str, term: str) -> str:
    # Non-security digest: a short stable id for a redaction rule, never a
    # credential or integrity check. usedforsecurity=False states that intent.
    digest = hashlib.sha1(term.encode("utf-8"), usedforsecurity=False).hexdigest()[:8]
    return f"{lang}-{digest}"


def _build_en() -> tuple[set[str], re.Pattern[str]]:
    terms = {t.lower() for t in content_data.load_inappropriate("en")}
    # One token regex; membership is checked against the set per match so the
    # compiled pattern stays small and fast regardless of list size.
    pattern = re.compile(r"[A-Za-z]+(?:'[A-Za-z]+)?")
    return terms, pattern


def _build_ja() -> list[str]:
    # Longest first so a longer term is redacted before a substring of it.
    return sorted(content_data.load_inappropriate("ja"), key=len, reverse=True)


_EN_TERMS, _EN_TOKEN = _build_en()
_JA_TERMS = _build_ja()


def is_enabled() -> bool:
    """Whether the filter is active (``SCRIBE_PROFESSIONAL_FILTER``, default on)."""
    return os.getenv("SCRIBE_PROFESSIONAL_FILTER", "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def _spans(text: str) -> list[tuple[int, int, str, str]]:
    """Collect (start, end, language, term) for every banned match in ``text``."""
    hits: list[tuple[int, int, str, str]] = []
    for m in _EN_TOKEN.finditer(text):
        if m.group().lower() in _EN_TERMS:
            hits.append((m.start(), m.end(), "en", m.group().lower()))
    for term in _JA_TERMS:
        start = text.find(term)
        while start != -1:
            hits.append((start, start + len(term), "ja", term))
            start = text.find(term, start + len(term))
    # Resolve overlaps: earliest start wins, then the longest match.
    hits.sort(key=lambda h: (h[0], -(h[1] - h[0])))
    chosen: list[tuple[int, int, str, str]] = []
    last_end = -1
    for h in hits:
        if h[0] >= last_end:
            chosen.append(h)
            last_end = h[1]
    return chosen


def redact_professional(text: str | None, *, debug: bool = False) -> tuple[str, list[Flag]]:
    """Return ``(clean_text, flags)``. A no-op when disabled or empty."""
    if not text or not is_enabled():
        return (text or "", [])
    spans = _spans(text)
    if not spans:
        return (text, [])
    out: list[str] = []
    flags: list[Flag] = []
    cursor = 0
    for start, end, lang, term in spans:
        out.append(text[cursor:start])
        out.append(PLACEHOLDER)
        cursor = end
        flags.append(
            Flag(
                rule_id=_rule_id(lang, term),
                category="inappropriate",
                language=lang,
                start=start,
                end=end,
                redacted_snippet=PLACEHOLDER,
                matched=term if debug else None,
            )
        )
    out.append(text[cursor:])
    return ("".join(out), flags)


def redact_text(text: str | None) -> str:
    """Convenience wrapper returning only the cleaned text (e.g. TTS payloads)."""
    return redact_professional(text)[0]


def redact_json(obj: object) -> object:
    """Recursively redact every string value in a JSON-like structure.

    Used for generated artifacts (the summary) whose shape is open-ended. A
    no-op when the filter is disabled.
    """
    if not is_enabled():
        return obj
    if isinstance(obj, str):
        return redact_text(obj)
    if isinstance(obj, list):
        return [redact_json(v) for v in obj]
    if isinstance(obj, dict):
        return {k: redact_json(v) for k, v in obj.items()}
    return obj


# Keys whose string values are sanitized on a serialized transcript payload.
_TEXT_KEYS = ("text", "furigana_html")


def _is_redacted(text: str | None) -> bool:
    """True when ``text`` already carries a redaction placeholder.

    A translation may arrive pre-redacted (``translate_vllm`` redacts before
    caching). We treat that as the side having flagged, so the coupling below
    still fires even though a re-scan of ``[redacted]`` finds no banned term.
    """
    return bool(text) and PLACEHOLDER in text


def _redact_slot(slot: dict, text_out: str) -> dict:
    """Return a copy of a text-carrying slot with ``text`` (and any furigana,
    collapsed to plain text so ruby cannot leak the kanji) set to ``text_out``."""
    new = dict(slot)
    new["text"] = text_out
    if isinstance(new.get("furigana_html"), str) and new["furigana_html"]:
        new["furigana_html"] = text_out
    return new


def redact_event(event: dict, *, raw: bool = False) -> dict:
    """Redact a journal/transcript event dict, coupling all of its languages.

    An event carries an original ``text`` plus translations, either in the live
    single ``translation`` slot or the export-merged ``translations`` map (keyed
    by target language). Every one of those is a rendering of the same utterance.

    The rule: if a banned term is caught on ANY side, redact EVERY side. A side
    whose own wordlist matched is redacted at its precise spans; a side that did
    not match (its wordlist missed the term, or the offending span sits at an
    offset we cannot align across a translation) is redacted in full. So a word
    suppressed in one language is never shown untranslated in another.

    A side that arrives already redacted upstream (the translate backend redacts
    before caching, leaving ``[redacted]`` in the text) counts as having flagged,
    so the coupling still fires for it. ``raw=True`` (an admin-only escape hatch)
    returns the event unchanged. The input is never mutated.
    """
    if raw or not is_enabled() or not isinstance(event, dict):
        return event

    # Collect every text-bearing side as (key, original_text). ``key`` tells the
    # write-back below where the redacted text goes.
    sides: list[tuple[object, str]] = []

    src = event.get("text") if isinstance(event.get("text"), str) else ""
    sides.append(("src", src))

    tr = event.get("translation") if isinstance(event.get("translation"), dict) else None
    if tr is not None and isinstance(tr.get("text"), str):
        sides.append(("tr", tr["text"]))

    translations = (
        event.get("translations") if isinstance(event.get("translations"), dict) else None
    )
    if translations:
        for lang, slot in translations.items():
            if isinstance(slot, dict) and isinstance(slot.get("text"), str):
                sides.append((("multi", lang), slot["text"]))

    # Per-side redaction state, and whether ANY side flagged.
    cleaned: dict[object, tuple[str, list[Flag], str]] = {}
    any_flag = False
    for key, text in sides:
        clean, flags = redact_professional(text)
        cleaned[key] = (clean, flags, text)
        if flags or _is_redacted(text):
            any_flag = True

    if not any_flag:
        return event  # nothing banned anywhere, leave the event untouched

    def out_for(key: object) -> str:
        clean, flags, text = cleaned[key]
        if flags:
            return clean  # own spans: precise
        if _is_redacted(text):
            return text  # already redacted upstream, no double-redaction
        if text:
            return PLACEHOLDER  # unmatched side of a flagged utterance: redact whole
        return text

    out = dict(event)

    src_out = out_for("src")
    if src_out != src:
        out["text"] = src_out
        if isinstance(out.get("furigana_html"), str) and out["furigana_html"]:
            out["furigana_html"] = src_out

    if tr is not None and ("tr" in cleaned):
        tr_out = out_for("tr")
        if tr_out != tr["text"]:
            out["translation"] = _redact_slot(tr, tr_out)

    if translations:
        new_map = dict(translations)
        changed = False
        for lang, slot in translations.items():
            key = ("multi", lang)
            if key not in cleaned:
                continue
            m_out = out_for(key)
            if m_out != slot["text"]:
                new_map[lang] = _redact_slot(slot, m_out)
                changed = True
        if changed:
            out["translations"] = new_map

    return out


def sanitize_transcript_payload(payload: dict, *, raw: bool = False) -> dict:
    """Redact a serialized live transcript event before it leaves the server.

    Thin wrapper over :func:`redact_event` for the WebSocket wire shape (source
    ``text`` + single ``translation`` slot). Kept as a named boundary so the
    broadcast call site reads clearly.
    """
    return redact_event(payload, raw=raw)
