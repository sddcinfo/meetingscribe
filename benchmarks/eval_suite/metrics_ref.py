"""Reference-based metrics for the eval-suite (run only when refs are present).

The hard problem: every variant segments/merges utterances differently, so
scoring candidate segments 1:1 against reference lines is invalid. The fix is a
canonical **time-window alignment**: references are stored as time windows
``{start_ms,end_ms,...}`` (text-only, off-repo). For each window we gather all
candidate finals whose span overlaps it, concatenate their text in time order
into one hypothesis string, and score that fixed window. The score is then
invariant to how the candidate chose to chunk.

Scoring libraries (sacrebleu / jiwer / unbabel-comet) are imported lazily so the
aligner and its tests run with no bench extras installed; a missing library
yields ``{"available": False}`` rather than an error.
"""

from __future__ import annotations

from typing import Any

# --- canonical time-window alignment ---------------------------------------


def _overlaps(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    return a_start < b_end and a_end > b_start


def align_to_windows(
    events: list[dict[str, Any]],
    windows: list[dict[str, Any]],
    *,
    field: str = "text",
) -> list[dict[str, Any]]:
    """For each ref window, build one hypothesis from overlapping candidate finals.

    ``events`` are journal finals (need start_ms/end_ms and the chosen text
    field; for MT use field="translation_text"). ``windows`` are ref rows with
    start_ms/end_ms. Returns one row per window:
    ``{window, hypothesis, n_segments}`` in window order. Candidate segments are
    concatenated in (start_ms, end_ms) order; the alignment is segmentation
    invariant: splitting or merging the same audio into different finals yields
    the same concatenated hypothesis for a fixed window.
    """
    out = []
    ordered = sorted(events, key=lambda e: (e.get("start_ms", 0), e.get("end_ms", 0)))
    for w in windows:
        ws, we = int(w["start_ms"]), int(w["end_ms"])
        parts = []
        for ev in ordered:
            es, ee = int(ev.get("start_ms", 0)), int(ev.get("end_ms", 0))
            if not _overlaps(es, ee, ws, we):
                continue
            if field == "translation_text":
                txt = ((ev.get("translation") or {}).get("text") or "").strip()
            else:
                txt = (ev.get(field) or "").strip()
            if txt:
                parts.append(txt)
        out.append(
            {
                "window": {"start_ms": ws, "end_ms": we},
                "hypothesis": " ".join(parts),
                "n_segments": len(parts),
            }
        )
    return out


# --- scoring primitives (lazy, optional) ------------------------------------


def _maybe_import(name: str):
    try:
        return __import__(name)
    except Exception:
        return None


def score_bleu(hyps: list[str], refs: list[str], *, lang: str = "en") -> dict[str, Any]:
    """Corpus BLEU via sacrebleu. JA uses char tokenization (no mecab dep)."""
    sb = _maybe_import("sacrebleu")
    if sb is None:
        return {"available": False, "reason": "sacrebleu not installed"}
    tok = "char" if lang == "ja" else "13a"
    bleu = sb.corpus_bleu(hyps, [refs], tokenize=tok)
    return {"available": True, "bleu": round(bleu.score, 2), "tokenize": tok, "n": len(hyps)}


def score_wer_cer(hyps: list[str], refs: list[str]) -> dict[str, Any]:
    """WER + CER via jiwer over the aligned window hypotheses."""
    jiwer = _maybe_import("jiwer")
    if jiwer is None:
        return {"available": False, "reason": "jiwer not installed"}
    pairs = [(h, r) for h, r in zip(hyps, refs) if r.strip()]
    if not pairs:
        return {"available": True, "wer": None, "cer": None, "n": 0}
    h = [p[0] for p in pairs]
    r = [p[1] for p in pairs]
    return {
        "available": True,
        "wer": round(jiwer.wer(r, h), 4),
        "cer": round(jiwer.cer(r, h), 4),
        "n": len(pairs),
    }


def _ensure_functools_compat() -> None:
    """unbabel-comet imports functools internals removed in Python 3.14.

    It does ``from functools import _CacheInfo, _HashedSeq`` at import time, which
    raises on 3.14. Re-add the standard implementations when absent so the COMET
    path imports; no-op on older interpreters that still expose them.
    """
    import functools

    if not hasattr(functools, "_CacheInfo"):
        from collections import namedtuple

        functools._CacheInfo = namedtuple("CacheInfo", ["hits", "misses", "maxsize", "currsize"])
    if not hasattr(functools, "_HashedSeq"):

        class _HashedSeq(list):
            __slots__ = "hashvalue"

            def __init__(self, tup, hash=hash):
                self[:] = tup
                self.hashvalue = hash(tup)

            def __hash__(self):
                return self.hashvalue

        functools._HashedSeq = _HashedSeq


def score_comet(sources: list[str], hyps: list[str], refs: list[str]) -> dict[str, Any]:
    """Reference-based COMET. Heavy (model download) -> optional, gated by caller."""
    _ensure_functools_compat()
    comet = _maybe_import("comet")
    if comet is None:
        return {"available": False, "reason": "unbabel-comet not installed"}
    try:
        from comet import download_model, load_from_checkpoint

        path = download_model("Unbabel/wmt22-comet-da")
        model = load_from_checkpoint(path)
        data = [{"src": s, "mt": h, "ref": r} for s, h, r in zip(sources, hyps, refs)]
        out = model.predict(data, batch_size=8, gpus=0)
        return {"available": True, "comet": round(float(out.system_score), 4), "n": len(data)}
    except Exception as exc:  # pragma: no cover - heavy path
        return {"available": False, "reason": f"comet failed: {exc}"}


# --- public entry points ----------------------------------------------------


def score_mt_against_interpreter(
    events: list[dict[str, Any]],
    ref_windows: list[dict[str, Any]],
    *,
    with_comet: bool = False,
) -> dict[str, Any]:
    """Score machine JA translations against the human interpreter reference.

    ``ref_windows`` rows carry ``source_en`` + ``reference_ja`` + start/end. We
    align the candidate's machine translations (translation.text) to each window
    and score BLEU/COMET against the human ``reference_ja``. Interpretation is a
    loose reference (compresses/reorders), so COMET (semantic) is primary and
    BLEU is directional only.
    """
    aligned = align_to_windows(events, ref_windows, field="translation_text")
    hyps = [a["hypothesis"] for a in aligned]
    refs = [w.get("reference_ja", "") for w in ref_windows]
    srcs = [w.get("source_en", "") for w in ref_windows]
    res = {"n_windows": len(ref_windows), "bleu": score_bleu(hyps, refs, lang="ja")}
    if with_comet:
        res["comet"] = score_comet(srcs, hyps, refs)
    return res


def score_asr_against_slice(
    events: list[dict[str, Any]], ref_windows: list[dict[str, Any]]
) -> dict[str, Any]:
    """WER/CER of candidate ASR text vs a hand-corrected reference slice."""
    aligned = align_to_windows(events, ref_windows, field="text")
    hyps = [a["hypothesis"] for a in aligned]
    refs = [w.get("reference_text", "") for w in ref_windows]
    return {"n_windows": len(ref_windows), **score_wer_cer(hyps, refs)}
