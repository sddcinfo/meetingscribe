"""Reference-free metrics for the improvement eval-suite.

Every metric here is computable from a journal alone (no human ground truth):
language-misdetection rate, hallucination rate, fragment rate, a boundary
sign-inversion proxy, and the segment-duration distribution used as the v1
self-check. These are the always-on signals; reference-based scores
(BLEU/COMET/WER) live in :mod:`metrics_ref` and only run when refs exist.

The classifiers are deliberately reused from the production pipeline so the
eval-suite measures the same notions of "contamination" the live code acts on:
``asr_filters._looks_like_romaji_japanese`` / ``_is_hallucination`` and
``summary._is_hygienic``. Latency percentiles reuse ``perf_baseline._percentiles``.
"""

from __future__ import annotations

import json
import re
import statistics
from collections import Counter, deque
from pathlib import Path
from typing import Any

from meeting_scribe.backends.asr_filters import (
    _is_hallucination,
    _looks_like_romaji_japanese,
)
from meeting_scribe.summary import _is_hygienic

# --- script detection -------------------------------------------------------

_JA_CHAR_RE = re.compile(r"[぀-ヿ㐀-䶿一-鿿]")  # kana + CJK
_LATIN_RE = re.compile(r"[A-Za-z]")
_HANGUL_RE = re.compile(r"[가-힣]")
# JA fragment particles mirror queue_binding._JA_FRAGMENT_PARTICLES intent.
_JA_FRAGMENT_PARTICLES = ("の", "が", "を", "に", "は", "で", "と", "も", "や", "へ")


def _script_label(text: str) -> str:
    ja = len(_JA_CHAR_RE.findall(text))
    la = len(_LATIN_RE.findall(text))
    ko = len(_HANGUL_RE.findall(text))
    counts = {"ja": ja, "en": la, "ko": ko}
    if max(counts.values()) == 0:
        return "other"
    return max(counts, key=counts.get)  # type: ignore[arg-type]


# --- journal loading --------------------------------------------------------


def load_final_events(journal_path: Path) -> list[dict[str, Any]]:
    """Read journal.jsonl, dedup by segment_id keeping the highest revision.

    Only ``is_final`` rows with text are returned, in start_ms order. Each row
    is a raw journal dict (segment_id/start_ms/end_ms/language/text/speakers/
    translation).
    """
    best: dict[str, dict[str, Any]] = {}
    for line in Path(journal_path).read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not ev.get("is_final", True):
            continue
        if not (ev.get("text") or "").strip():
            continue
        sid = ev.get("segment_id")
        if sid is None:
            continue
        prev = best.get(sid)
        if prev is None or ev.get("revision", 0) >= prev.get("revision", 0):
            best[sid] = ev
    return sorted(best.values(), key=lambda e: e.get("start_ms", 0))


def _cluster_id(ev: dict[str, Any]) -> int | None:
    sp = ev.get("speakers") or []
    if not sp:
        return None
    s0 = sp[0]
    return s0.get("_raw_cluster_id", s0.get("cluster_id"))


# --- metrics ----------------------------------------------------------------


def language_misdetect_rate(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Fraction of finals where the written script contradicts the language tag.

    Counts: EN-tagged text the romaji-JA classifier flags, EN-tagged text whose
    dominant script is JA, JA-tagged text whose dominant script is Latin, and
    any row ``_is_hygienic`` rejects. These are the rows the summary scrub drops.
    """
    n = len(events)
    bad = 0
    examples: list[str] = []
    for ev in events:
        text = ev.get("text") or ""
        lang = ev.get("language") or ""
        flag = False
        if lang == "en":
            matched, _ = _looks_like_romaji_japanese(text)
            if matched or _script_label(text) == "ja":
                flag = True
        elif lang == "ja" and _script_label(text) == "en":
            flag = True
        if not _is_hygienic(ev):
            flag = True
        if flag:
            bad += 1
            if len(examples) < 12:
                examples.append(f"[{lang}] {text[:80]}")
    return {"rate": (bad / n if n else 0.0), "count": bad, "total": n, "examples": examples}


def hallucination_rate(events: list[dict[str, Any]], window: int = 8) -> dict[str, Any]:
    """EN segments embedded in a JA-dominant run (and vice-versa) + classifier hits.

    A segment counts as a suspected hallucination if ``_is_hallucination`` fires,
    OR its language flips against a window-majority of the surrounding same-context
    segments (the deque-of-8 idea from the live ASR backend).
    """
    n = len(events)
    langs = [ev.get("language") or "" for ev in events]
    hits = 0
    examples: list[str] = []
    recent: deque[str] = deque(maxlen=window)
    for i, ev in enumerate(events):
        text = ev.get("text") or ""
        lang = langs[i]
        flag = _is_hallucination(text)
        if not flag and len(recent) >= 4:
            maj = Counter(recent).most_common(1)[0][0]
            nxt = langs[i + 1] if i + 1 < n else None
            if lang != maj and lang != nxt and maj != "":
                flag = True
        if flag:
            hits += 1
            if len(examples) < 12:
                examples.append(f"[{lang}] {text[:80]}")
        recent.append(lang)
    return {"rate": (hits / n if n else 0.0), "count": hits, "total": n, "examples": examples}


def fragment_rate(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Fraction of finals that look like sentence fragments.

    Mirrors ``queue_binding.TranslationQueue._looks_like_fragment``: short text
    OR trailing bare JA particle. Segmentation that respects sentence boundaries
    (v1) should drive this down.
    """
    n = len(events)
    frag = 0
    for ev in events:
        t = (ev.get("text") or "").strip()
        if len(t) < 12 or t.endswith(_JA_FRAGMENT_PARTICLES):
            frag += 1
    return {"rate": (frag / n if n else 0.0), "count": frag, "total": n}


# Negation lexicons for the sign-inversion proxy.
_EN_NEG = re.compile(
    r"\b(no|not|n't|never|none|cannot|can't|won't|don't|doesn't|didn't|without|nor)\b",
    re.IGNORECASE,
)
_JA_NEG = re.compile(r"(ない|ありませ|ませ|なく|ぬ|ず|невозможно)")  # ません/ない/なく/...


def _has_negation(text: str, lang: str) -> bool:
    if lang == "ja":
        return bool(_JA_NEG.search(text))
    return bool(_EN_NEG.search(text))


def sign_inversion_proxy(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Heuristic count of likely meaning inversions in translation.

    For each final with a completed translation, compare negation polarity of
    the source text vs the translation. A mismatch (source negated, translation
    not, or vice-versa) is a proxy for the sign-inversion class we saw at chunk
    boundaries ("they are way / Behind" → rendered as "leading"). This is a
    coarse heuristic, reported as a rate to compare variants, not an absolute.
    """
    checked = 0
    flips = 0
    examples: list[str] = []
    for ev in events:
        tr = ev.get("translation") or {}
        if tr.get("status") != "done" or not tr.get("text"):
            continue
        src = ev.get("text") or ""
        src_lang = ev.get("language") or ""
        tgt = tr.get("text") or ""
        tgt_lang = tr.get("target_language") or ""
        checked += 1
        if _has_negation(src, src_lang) != _has_negation(tgt, tgt_lang):
            flips += 1
            if len(examples) < 12:
                examples.append(f"{src[:50]} || {tgt[:50]}")
    return {
        "rate": (flips / checked if checked else 0.0),
        "count": flips,
        "checked": checked,
        "examples": examples,
    }


def duration_stats(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Segment-duration distribution. v1 self-check: a real segmenter change
    moves these (fixed 3.5s buffer → all ≈3509ms; VAD → variable)."""
    durs = [int(ev.get("end_ms", 0)) - int(ev.get("start_ms", 0)) for ev in events]
    durs = [d for d in durs if d > 0]
    if not durs:
        return {"n": 0}
    ceil = max(durs)
    at_ceiling = sum(1 for d in durs if d >= ceil - 1)
    return {
        "n": len(durs),
        "min_ms": min(durs),
        "median_ms": int(statistics.median(durs)),
        "mean_ms": int(statistics.mean(durs)),
        "max_ms": ceil,
        "stdev_ms": int(statistics.pstdev(durs)),
        "frac_at_ceiling": round(at_ceiling / len(durs), 3),
    }


_GENERIC_SPEAKER_RE = re.compile(r"^\s*speaker\s+\d+\s*$", re.IGNORECASE)


def _is_generic_speaker(name: str) -> bool:
    return bool(_GENERIC_SPEAKER_RE.match(name or ""))


def _percentiles_safe(samples: list[float]) -> dict[str, Any]:
    """p50/p95/p99 + mean over latency samples (empty-safe)."""
    xs = sorted(float(s) for s in samples if s is not None)
    if not xs:
        return {"n": 0}

    def pct(p: float) -> float:
        idx = min(len(xs) - 1, round(p * (len(xs) - 1)))
        return round(xs[idx], 1)

    return {
        "n": len(xs),
        "p50_ms": pct(0.50),
        "p95_ms": pct(0.95),
        "p99_ms": pct(0.99),
        "mean_ms": round(statistics.mean(xs), 1),
        "translate_p95_ms": pct(0.95),
    }


def _summary_text_blob(summary: dict[str, Any]) -> str:
    """Concatenate every free-text field of a summary into one lowercased blob,
    so a phrase scan can ask 'does the summary mention this anywhere'."""
    parts: list[str] = [str(summary.get("executive_summary") or "")]
    for ins in summary.get("key_insights") or []:
        parts.append(str(ins.get("title") or ""))
        parts.append(str(ins.get("description") or ""))
    for ai in summary.get("action_items") or []:
        parts.append(str(ai.get("task") or ""))
    parts.extend(str(d) for d in summary.get("decisions") or [])
    parts.extend(str(q) for q in summary.get("questions") or [])
    for q in summary.get("key_quotes") or []:
        parts.append(str(q.get("text") or ""))
        parts.append(str(q.get("context") or ""))
    for t in summary.get("topics") or []:
        parts.append(str(t.get("title") or ""))
        parts.append(str(t.get("description") or ""))
    return "\n".join(parts).lower()


def summary_pre_start_content(
    summary: dict[str, Any],
    meeting_start_ms: int | None,
    markers: list[str] | None = None,
) -> dict[str, Any]:
    """v5: how much pre-meeting setup content leaked into the summary (lower is
    better). The meeting-start boundary drops the pre-meeting tech-check / demo
    chatter from the transcript, so a summary built with it on should stop
    surfacing that content as real topics/decisions.

    The gated ``count`` is ``marker_hits``: occurrences of distinctive pre-start
    phrases (from the off-repo ref) anywhere in the summary text. This catches
    the real, untimestamped damage (bogus decisions/quotes about the AV setup)
    and is robust across arms.

    ``topics_before`` (summary topics whose ``timestamp_min`` precedes the
    boundary) is reported for context only, NOT summed into ``count``: the model
    hallucinates ``timestamp_min`` (it re-bases toward 0 even when the clipped
    transcript still carries absolute ``[54.5m]`` markers), so it is not
    trustworthy as a cross-arm signal."""
    start_min = (meeting_start_ms or 0) / 60000.0
    topics = summary.get("topics") or []
    topics_before = [
        t
        for t in topics
        if isinstance(t.get("timestamp_min"), (int, float)) and t["timestamp_min"] < start_min
    ]
    blob = _summary_text_blob(summary)
    marker_hits = [m for m in (markers or []) if m.lower() in blob]
    return {
        "count": len(marker_hits),
        "marker_hits": len(marker_hits),
        "topics_before": len(topics_before),
        "examples": marker_hits[:12],
    }


def _tokens(text: str) -> set[str]:
    return set(re.findall(r"[0-9a-z]+", (text or "").lower()))


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _near_dup_pairs(items: list[str], threshold: float) -> list[tuple[str, str]]:
    """Pairs of strings whose token-Jaccard meets the threshold (>=8 tokens each
    so one-word entries do not trivially collide)."""
    toks = [(_tokens(s), s) for s in items if len(_tokens(s)) >= 8]
    dups: list[tuple[str, str]] = []
    for i in range(len(toks)):
        for j in range(i + 1, len(toks)):
            if _jaccard(toks[i][0], toks[j][0]) >= threshold:
                dups.append((toks[i][1], toks[j][1]))
    return dups


def summary_interpreter_double_counted(
    summary: dict[str, Any], threshold: float = 0.55
) -> dict[str, Any]:
    """v6: near-duplicate entries in the summary, a proxy for content the human
    interpreter restated being captured twice (lower is better). When the
    interpreter speaker is dropped from the transcript, the restated twin of a
    quote/decision/insight disappears, so the duplicate-pair count should fall.

    The interpreter renders into the other language, but the summary is written
    in English, so an utterance and its restatement both surface as English
    paraphrases with high lexical overlap. Counted within each list separately
    (a quote should not match a decision)."""
    blocks: dict[str, list[str]] = {
        "decisions": [str(d) for d in summary.get("decisions") or []],
        "questions": [str(q) for q in summary.get("questions") or []],
        "key_quotes": [str(q.get("text") or "") for q in summary.get("key_quotes") or []],
        "action_items": [str(a.get("task") or "") for a in summary.get("action_items") or []],
        "key_insights": [str(i.get("title") or "") for i in summary.get("key_insights") or []],
    }
    total = 0
    examples: list[str] = []
    for name, items in blocks.items():
        for left, right in _near_dup_pairs(items, threshold):
            total += 1
            if len(examples) < 12:
                examples.append(f"[{name}] {left[:48]} || {right[:48]}")
    return {"count": total, "examples": examples}


def all_noref_metrics(journal_path: Path) -> dict[str, Any]:
    """Compute every reference-free metric for one journal."""
    events = load_final_events(journal_path)
    return {
        "n_final": len(events),
        "language_misdetect": language_misdetect_rate(events),
        "hallucination": hallucination_rate(events),
        "fragment": fragment_rate(events),
        "sign_inversion": sign_inversion_proxy(events),
        "duration": duration_stats(events),
    }
