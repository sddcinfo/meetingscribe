#!/usr/bin/env python3
"""Improvement eval-suite engine: A/B each candidate improvement vs baseline.

Runs every variant in :file:`eval_suite/matrix.yaml` against a corpus of local
meetings, scores quality (reference-free always; BLEU vs the off-repo human
interpreter reference when present) and latency, and writes a baseline-vs-variant
report with pass/fail gates.

Exec paths:
  summary-only     re-run generate_summary with the variant's flags (v4b/v5/v6)
  speaker-artifact measure speaker_stats populate from the journal (v4a)
  translate-only   re-translate the interpreter-window EN segments with the
                   variant's context window and score MT quality + latency (v2)
  live-replay      stream recording.pcm into the dev sidecar (v1/v3) - heavy,
  reprocess        full offline ASR+MT+summary - heavy
                   both require --enable-live (real-time / GPU intensive).

All raw artifacts (which carry transcript text) go OFF-repo via
:mod:`eval_suite.artifact_io`; only a text-free report.md may land in-repo.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
import time
from pathlib import Path
from typing import Any

import yaml

# Allow running as a plain script (sys.executable benchmarks/improvement_matrix.py):
# put the repo root on the path so the `benchmarks` namespace package imports.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from benchmarks.eval_suite import artifact_io as io
from benchmarks.eval_suite import metrics_noref, metrics_ref

DEFAULT_MATRIX = Path(__file__).parent / "eval_suite" / "matrix.yaml"
DEFAULT_CORPUS = Path("/data/meeting-scribe/meetings")
TRANSLATE_URL = "http://10.96.0.30:8010"  # K3S_TRANSLATE_URL (35B, summary+MT)
ASR_URL = "http://10.96.0.23:8003"  # K3S_ASR_URL (Qwen3-ASR)


# --- corpus + matrix --------------------------------------------------------


def discover_corpus(corpus_dir: Path, ids: list[str] | None, require_audio: bool) -> list[Path]:
    out = []
    for d in sorted(Path(corpus_dir).iterdir()):
        if not d.is_dir():
            continue
        if ids and d.name not in ids:
            continue
        if not (d / "journal.jsonl").exists():
            continue
        if require_audio and not (d / "audio" / "recording.pcm").exists():
            continue
        out.append(d)
    return out


def load_matrix(path: Path) -> dict[str, Any]:
    return yaml.safe_load(Path(path).read_text())


def _load_refs() -> dict[str, Any]:
    """Load the off-repo labels (interpreter pairs / start / interpreter clusters)."""
    root = io.refs_root()
    refs: dict[str, Any] = {"interp": {}, "start": {}, "interpreter_speakers": {}}
    if not root.exists():
        return refs
    sp = root / "interpreter_speakers.json"
    if sp.exists():
        refs["interpreter_speakers"] = json.loads(sp.read_text())
    ms = root / "meeting_start_labels.json"
    if ms.exists():
        refs["start"] = json.loads(ms.read_text())
    for f in root.glob("interp_*.jsonl"):
        mid = f.stem[len("interp_") :]
        refs["interp"][mid] = [
            json.loads(line) for line in f.read_text().splitlines() if line.strip()
        ]
    return refs


# --- workspace isolation ----------------------------------------------------


def _make_workspace(meeting_dir: Path, root: Path, *, copy_audio: bool) -> Path:
    """Copy a meeting's inputs into an isolated workspace (never touch original)."""
    ws = root / meeting_dir.name
    ws.mkdir(parents=True, exist_ok=True)
    for name in ("journal.jsonl", "detected_speakers.json", "meta.json"):
        src = meeting_dir / name
        if src.exists():
            shutil.copy2(src, ws / name)
    if copy_audio and (meeting_dir / "audio" / "recording.pcm").exists():
        (ws / "audio").mkdir(exist_ok=True)
        shutil.copy2(meeting_dir / "audio" / "recording.pcm", ws / "audio" / "recording.pcm")
    return ws


def _inject_meta_hints(ws: Path, meeting_id: str, refs: dict[str, Any]) -> None:
    """Write meeting_start_ms / interpreter_cluster_id into the workspace meta so
    the summary feature flags (read from meta) can act on them."""
    meta_path = ws / "meta.json"
    meta = {}
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text())
        except json.JSONDecodeError:
            meta = {}
    start = refs.get("start", {}).get(meeting_id, {}).get("meeting_start_ms")
    if start is not None:
        meta["meeting_start_ms"] = start
    isp = refs.get("interpreter_speakers", {}).get(meeting_id, {})
    if isp.get("interpreter_cluster_id") is not None:
        meta["interpreter_cluster_id"] = isp["interpreter_cluster_id"]
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2))


# --- exec paths -------------------------------------------------------------


async def exec_summary_only(ws: Path, env: dict[str, str]) -> dict[str, Any]:
    import os

    from meeting_scribe.summary import generate_summary

    saved = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    try:
        t0 = time.monotonic()
        summary = await generate_summary(ws, vllm_url=TRANSLATE_URL)
        # The 35B occasionally emits non-JSON; one retry stabilizes the A/B.
        if isinstance(summary, dict) and summary.get("error"):
            summary = await generate_summary(ws, vllm_url=TRANSLATE_URL)
        dt = (time.monotonic() - t0) * 1000
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return {
        "summary": summary,
        "summary_ms": round(dt),
        "invalid": bool(isinstance(summary, dict) and summary.get("error")),
    }


def exec_speaker_artifact(ws: Path) -> dict[str, Any]:
    """v4a proxy: does the journal carry speaker attributions that would make
    speaker_stats non-empty? (Full re-diarize is a heavy live path.)"""
    from meeting_scribe.summary import _calculate_speaker_stats, _load_and_dedup_events

    events = _load_and_dedup_events(ws)
    speakers_path = ws / "detected_speakers.json"
    speakers = json.loads(speakers_path.read_text()) if speakers_path.exists() else []
    stats = _calculate_speaker_stats(events, speakers)
    return {"speaker_stats_n": len(stats)}


async def _translate_pass(
    events: list[dict[str, Any]], meeting_id: str, pair: list[str]
) -> tuple[list[dict[str, Any]], list[float]]:
    """Translate each final into the other meeting language; capture per-call
    latency and attach a translation dict. Drives the latency + sign_inversion
    metrics for the live-replay ASR variants (whose primary signal is ASR, but
    whose gates also watch translate latency / boundary polarity)."""
    from meeting_scribe.backends.translate_vllm import (
        SourceLanguageMismatch,
        VllmTranslateBackend,
    )
    from meeting_scribe.runtime.gpu_admission import AdmissionRefused, PreemptedByProd

    pair = [c.lower() for c in pair if c] or ["en", "ja"]
    backend = VllmTranslateBackend(base_url=TRANSLATE_URL, temperature=0.0)
    await backend.start()
    latencies: list[float] = []
    out: list[dict[str, Any]] = []
    try:
        for ev in events:
            src = ev.get("language")
            text = ev.get("text") or ""
            tgt = next((c for c in pair if c != src), None)
            if not text or src not in pair or tgt is None:
                out.append(ev)
                continue
            t0 = time.monotonic()
            try:
                tr = await backend.translate(text, src, tgt, meeting_id=meeting_id)
            except AdmissionRefused, PreemptedByProd:
                # A transient prod reservation should degrade one event, not crash
                # the whole run. Keep the (untranslated) ASR event and move on.
                out.append(ev)
                continue
            except SourceLanguageMismatch:
                # The ASR labelled this segment with one language but the translate
                # backend's guard sees the other script (e.g. a romaji-as-en
                # honorific). That is itself a language-misdetection on the ASR
                # side, exactly what v3a is meant to reduce: count it as a mismatch
                # and keep the untranslated event rather than aborting the matrix.
                out.append(
                    {**ev, "translation": {"status": "lang_mismatch", "target_language": tgt}}
                )
                continue
            latencies.append((time.monotonic() - t0) * 1000)
            out.append(
                {**ev, "translation": {"status": "done", "text": tr, "target_language": tgt}}
            )
    finally:
        await backend.stop()
    return out, latencies


async def exec_live_replay(
    meeting_dir: Path,
    meeting_id: str,
    env: dict[str, str],
    *,
    max_seconds: float | None = None,
    window_ms: tuple[int, int] | None = None,
) -> dict[str, Any]:
    """Drive the live ASR buffer over a meeting's archived PCM under the
    variant's env (segmenter / buffer / transport / guard), then translate the
    emitted events. The variant env is applied only around the ASR pass, since
    the segmentation knobs are read at backend construction; translation is
    unaffected by them and runs at baseline settings."""
    import os

    from benchmarks.eval_suite import live_replay

    from meeting_scribe.runtime.gpu_admission import AdmissionRefused, PreemptedByProd

    pair = live_replay.meeting_language_pair(meeting_dir)
    saved = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    try:
        asr = await live_replay.replay_asr(
            meeting_dir, ASR_URL, pair, window_ms=window_ms, max_seconds=max_seconds
        )
    except (AdmissionRefused, PreemptedByProd) as e:
        return {"skipped": f"gpu admission yielded ({type(e).__name__})"}
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    events = asr.get("events") or []
    merged, latencies = await _translate_pass(events, meeting_id, pair)
    return {
        "events": merged,
        "latencies_ms": latencies,
        "audio_seconds": asr.get("audio_seconds"),
        "n_asr": len(events),
    }


async def exec_translate_only(
    ws: Path, meeting_id: str, refs: dict[str, Any], context_window: int
) -> dict[str, Any]:
    """Re-translate the interpreter-window EN segments with a context window and
    capture per-call latency. Baseline (window=0) reuses the journal's own
    translations for scoring without re-running."""
    from meeting_scribe.backends.translate_vllm import VllmTranslateBackend

    events = metrics_noref.load_final_events(ws / "journal.jsonl")
    windows = refs.get("interp", {}).get(meeting_id) or []
    if not windows:
        return {"skipped": "no interpreter reference windows"}

    def in_any_window(ev):
        return any(ev["start_ms"] < w["end_ms"] and ev["end_ms"] > w["start_ms"] for w in windows)

    targets = [e for e in events if e.get("language") == "en" and in_any_window(e)]
    # Re-translate the window for BOTH baseline (context_window=0) and candidate,
    # so the BLEU and latency comparison is apples-to-apples (same backend, same
    # temperature, only the context window differs).
    backend = VllmTranslateBackend(base_url=TRANSLATE_URL, temperature=0.0)
    await backend.start()
    latencies: list[float] = []
    history: list[tuple[str, str]] = []
    by_id = {e["segment_id"]: e for e in events}
    try:
        for ev in targets:
            ctx = history[-context_window:] if context_window else None
            t0 = time.monotonic()
            tr = await backend.translate(
                ev["text"], "en", "ja", prior_context=ctx or None, meeting_id=meeting_id
            )
            latencies.append((time.monotonic() - t0) * 1000)
            by_id[ev["segment_id"]] = {
                **ev,
                "translation": {"status": "done", "text": tr, "target_language": "ja"},
            }
            history.append((ev["text"], tr))
    finally:
        await backend.stop()
    merged = [by_id.get(e["segment_id"], e) for e in events]
    return {"events": merged, "latencies_ms": latencies, "n_translated": len(targets)}


# --- scoring ----------------------------------------------------------------


def score_run(
    exec_result: dict[str, Any],
    ws: Path,
    variant: dict[str, Any],
    meeting_id: str,
    refs: dict[str, Any],
) -> dict[str, Any]:
    stage = variant.get("stage")
    scores: dict[str, Any] = {}
    journal = ws / "journal.jsonl"

    if stage in ("asr", "translate"):
        events = exec_result.get("events")
        if events is None:
            events = metrics_noref.load_final_events(journal)
        scores["language_misdetect"] = metrics_noref.language_misdetect_rate(events)
        scores["hallucination"] = metrics_noref.hallucination_rate(events)
        scores["fragment"] = metrics_noref.fragment_rate(events)
        scores["sign_inversion"] = metrics_noref.sign_inversion_proxy(events)
        scores["duration"] = metrics_noref.duration_stats(events)
        windows = refs.get("interp", {}).get(meeting_id)
        if windows:
            mt = metrics_ref.score_mt_against_interpreter(events, windows)
            bleu = (mt.get("bleu") or {}).get("bleu")
            scores["mt"] = {"bleu": bleu, "n_windows": mt.get("n_windows")}
        if exec_result.get("latencies_ms"):
            scores["latency"] = metrics_noref._percentiles_safe(exec_result["latencies_ms"])

    if stage == "summary":
        summary = exec_result.get("summary") or {}
        if "speaker_stats_n" in exec_result:
            scores["summary"] = {"speaker_stats_nonempty": int(exec_result["speaker_stats_n"] > 0)}
        else:
            ents = (summary.get("named_entities") or {}).get("people") or []
            generic = sum(1 for p in ents if metrics_noref._is_generic_speaker(str(p)))
            stats = summary.get("speaker_stats") or []
            summ: dict[str, Any] = {
                "generic_speaker_in_entities": generic,
                "speaker_stats_nonempty": int(len(stats) > 0),
                "n_topics": len(summary.get("topics") or []),
                "n_action_items": len(summary.get("action_items") or []),
                "summary_ms": exec_result.get("summary_ms"),
            }
            # v5: pre-meeting-setup leakage, scored only when the meeting-start
            # boundary ref exists (the candidate run drops pre-start events; both
            # arms are scored the same way so the gate measures the delta).
            start_ref = (refs.get("start") or {}).get(meeting_id) or {}
            if start_ref.get("meeting_start_ms") is not None:
                summ["pre_start_content"] = metrics_noref.summary_pre_start_content(
                    summary,
                    start_ref.get("meeting_start_ms"),
                    start_ref.get("pre_start_markers"),
                )
            # v6: interpreter double-counting, scored when the interpreter ref
            # exists (the metric itself is ref-free dedup on the output).
            if (refs.get("interpreter_speakers") or {}).get(meeting_id):
                summ["interpreter_double_counted"] = (
                    metrics_noref.summary_interpreter_double_counted(summary)
                )
            scores["summary"] = summ
    return scores


def _score_original_journal(
    meeting_dir: Path,
    variant: dict[str, Any],
    meeting_id: str,
    refs: dict[str, Any],
    window_ms: tuple[int, int] | None = None,
) -> dict[str, Any]:
    """Score the meeting's literal on-disk journal (the old system's recorded
    output) as a baseline. The recorded journal already carries translations, so
    every reference-free metric (incl. sign_inversion) and BLEU-vs-interpreter
    score the same way they do for a fresh replay, but with no GPU pass and no
    nondeterminism: this is the true before/after on the real dataset.

    When the candidate replay is windowed, the journal MUST be clipped to the same
    span, or the rates compare a 90s slice against the whole 111-minute meeting."""
    journal = Path(meeting_dir) / "journal.jsonl"
    events = metrics_noref.load_final_events(journal) if journal.exists() else []
    if window_ms is not None:
        lo, hi = window_ms
        events = [e for e in events if e.get("start_ms", 0) < hi and e.get("end_ms", 0) > lo]
    return score_run({"events": events}, meeting_dir, variant, meeting_id, refs)


# --- compare + report -------------------------------------------------------


def _dig(d: dict[str, Any], dotted: str) -> Any:
    cur: Any = d
    for part in dotted.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def _run_self_check(
    variant: dict[str, Any], base_scores: dict[str, Any], cand_scores: dict[str, Any]
) -> dict[str, Any] | None:
    """Guard that the intended live path actually engaged (not "no effect").

    ``duration_distribution_changed`` (v1): a real segmenter change moves the
    segment-duration distribution off the fixed ~3.5s ceiling. If median and
    stdev are both essentially unchanged, the variant env was not picked up and
    the run is INVALID rather than a vacuous pass.

    ``*language_history_consulted`` (v3): directional only - the alternate
    transport / sticky path engaged iff the emitted segment set diverged from
    the fixed-chat baseline. Reported, never hard-fails.
    """
    sc = variant.get("self_check")
    if not sc:
        return None
    if sc == "duration_distribution_changed":
        b = base_scores.get("duration") or {}
        c = cand_scores.get("duration") or {}
        bmed, cmed = b.get("median_ms"), c.get("median_ms")
        bstd, cstd = b.get("stdev_ms"), c.get("stdev_ms")
        if not (isinstance(bmed, (int, float)) and isinstance(cmed, (int, float))):
            return {"ok": False, "reason": "no duration data", "base": b, "cand": c}
        med_shift = abs(cmed - bmed)
        std_shift = abs((cstd or 0) - (bstd or 0))
        ok = med_shift > 200 or std_shift > max(50, 0.2 * (bstd or 1))
        return {
            "ok": bool(ok),
            "reason": f"median {bmed}->{cmed}ms, stdev {bstd}->{cstd}ms",
            "base": b,
            "cand": c,
        }
    if sc in ("language_history_consulted", "speaker_language_history_consulted"):
        b = base_scores.get("language_misdetect") or {}
        c = cand_scores.get("language_misdetect") or {}
        # The rolling-language path + romaji guard influences BOTH misdetection
        # and cross-language hallucination, so watch either signal. A clean
        # meeting can have 0 misdetects on both sides while the guard still
        # changes the hallucination count - that is the path engaging, not a
        # no-op, so it must not be reported as "no effect".
        bh = base_scores.get("hallucination") or {}
        ch = cand_scores.get("hallucination") or {}
        ok = (
            b.get("total") != c.get("total")
            or b.get("count") != c.get("count")
            or bh.get("count") != ch.get("count")
        )
        return {
            "ok": bool(ok),
            "directional": True,
            "reason": f"baseline n={b.get('total')}/misdetect={b.get('count')}/"
            f"halluc={bh.get('count')} vs cand n={c.get('total')}/"
            f"misdetect={c.get('count')}/halluc={ch.get('count')}",
        }
    return {"ok": True, "reason": f"unrecognized self_check {sc!r}"}


def _metric_band(runs: list[dict[str, Any]], dotted: str) -> dict[str, Any] | None:
    """min / median / max of a dotted metric across repeat runs (Nones dropped)."""
    vals = [v for v in (_dig(r, dotted) for r in runs) if isinstance(v, (int, float))]
    if not vals:
        return None
    s = sorted(vals)
    mid = s[len(s) // 2] if len(s) % 2 else (s[len(s) // 2 - 1] + s[len(s) // 2]) / 2
    return {"min": s[0], "median": mid, "max": s[-1], "n": len(s)}


def _median_run(runs: list[dict[str, Any]], dotted: str) -> dict[str, Any]:
    """Pick the run whose ``dotted`` metric is the median (the representative run
    used for the gate verdict when a variant repeats). Ties / missing values fall
    back to the middle run by position so a verdict is always produced."""
    keyed = [(r, _dig(r, dotted)) for r in runs]
    numeric = [(r, v) for r, v in keyed if isinstance(v, (int, float))]
    if not numeric:
        return runs[len(runs) // 2]
    numeric.sort(key=lambda rv: rv[1])
    return numeric[len(numeric) // 2][0]


def evaluate_gates(
    base: dict[str, Any], cand: dict[str, Any], gates: dict[str, Any]
) -> list[dict[str, Any]]:
    out = []
    for metric, spec in (gates or {}).items():
        b = _dig(base, metric)
        c = _dig(cand, metric)
        direction = spec.get("direction", "lower")
        tol = spec.get("max_regression_pct", 0) / 100.0
        verdict = "n/a"
        if isinstance(b, (int, float)) and isinstance(c, (int, float)):
            if direction == "lower":
                # pass if candidate <= baseline*(1+tol)
                verdict = "pass" if c <= b * (1 + tol) + 1e-9 else "fail"
            else:
                verdict = "pass" if c >= b * (1 - tol) - 1e-9 else "fail"
        out.append(
            {
                "metric": metric,
                "baseline": b,
                "candidate": c,
                "direction": direction,
                "verdict": verdict,
            }
        )
    return out


def build_report(run: dict[str, Any]) -> str:
    lines = ["# Improvement eval-suite report", ""]
    lines.append(f"generated_at: {run['generated_at']}")
    lines.append(f"corpus: {run['n_meetings']} meeting(s); variants: {run['n_variants']}")
    lines.append("")
    lines.append(
        "NOTE: residual nondeterminism (vLLM continuous batching) is "
        "cross-process, not within-process: back-to-back `repeats` on one "
        "server are near-identical, so a tight band is a determinism check, "
        "not the run-to-run spread. Confirm a small effect by re-launching "
        "the matrix, not by the band alone."
    )
    lines.append("")
    for v in run["variants"]:
        lines.append(f"## {v['id']}  ({v['exec_path']}/{v['stage']})")
        sc = v.get("self_check")
        if sc is not None:
            mark = "ok" if sc.get("ok") else "FAILED"
            lines.append(f"- self-check [{mark}]: {sc.get('reason')}")
        if v.get("skipped"):
            lines.append(f"- SKIPPED: {v['skipped']}")
            lines.append("")
            continue
        if v.get("repeats", 1) > 1:
            lines.append(f"- repeats: {v['repeats']} (gate uses the median run)")
        for g in v.get("gates", []):
            lines.append(
                f"- {g['metric']}: baseline={g['baseline']} candidate={g['candidate']} "
                f"({g['direction']}) -> **{g['verdict']}**"
            )
            band = (v.get("bands") or {}).get(g["metric"])
            if band:
                bb, cb = band.get("baseline"), band.get("candidate")
                if bb and cb:
                    lines.append(
                        f"  - band (min/median/max): baseline "
                        f"{bb['min']}/{bb['median']}/{bb['max']} vs candidate "
                        f"{cb['min']}/{cb['median']}/{cb['max']}"
                    )
        if not v.get("gates"):
            lines.append("- (no numeric gates evaluated)")
        lines.append("")
    return "\n".join(lines)


# --- main -------------------------------------------------------------------


async def run(args: argparse.Namespace) -> int:
    matrix = load_matrix(args.matrix)
    refs = _load_refs()
    corpus = discover_corpus(Path(args.corpus_dir), args.ids, require_audio=False)
    if args.max_meetings:
        corpus = corpus[: args.max_meetings]
    if not corpus:
        print("no meetings found in corpus")
        return 2

    ts = args.timestamp
    results_dir = io.results_root() / ts
    ws_root = results_dir / "workspaces"
    ws_root.mkdir(parents=True, exist_ok=True)

    baseline_cfg = matrix["baseline"]
    baseline_env = baseline_cfg.get("env") or {}
    variants = matrix["variants"]
    report_variants: list[dict[str, Any]] = []
    # The fixed-segmenter baseline ASR+translate pass is identical for every
    # asr live-replay variant of a meeting; run it once and reuse.
    live_baseline_cache: dict[str, dict[str, Any]] = {}
    window_ms = tuple(args.live_window_ms) if args.live_window_ms else None
    max_seconds = args.live_max_seconds or None

    only = set(args.only or [])

    # Per meeting, compute a baseline score per stage lazily and cache.
    for variant in variants:
        vid = variant["id"]
        if only and vid not in only:
            continue
        exec_path = variant["exec_path"]
        stage = variant["stage"]
        env = {**(baseline_cfg.get("env") or {}), **(variant.get("env") or {})}
        # The matrix carries ASR transport as a first-class field (not an env
        # var); map it so the variant actually switches /v1/chat/completions vs
        # /v1/audio/transcriptions. Baseline stays on its own transport (chat).
        _transport = variant.get("asr_transport")
        if _transport:
            env = {**env, "SCRIBE_ASR_TRANSPORT": str(_transport)}
        gate_rows: list[dict[str, Any]] = []
        skipped = None
        self_check_note: dict[str, Any] | None = None
        report_repeats = 1
        report_bands: dict[str, Any] = {}

        if variant.get("deferred"):
            report_variants.append(
                {
                    "id": vid,
                    "exec_path": exec_path,
                    "stage": stage,
                    "skipped": f"deferred: {variant['deferred']}",
                    "self_check": None,
                }
            )
            continue

        if exec_path in ("live-replay", "reprocess") and not args.enable_live:
            skipped = f"{exec_path} requires --enable-live (real-time / GPU heavy)"
            report_variants.append(
                {"id": vid, "exec_path": exec_path, "stage": stage, "skipped": skipped}
            )
            continue

        for meeting_dir in corpus:
            mid = meeting_dir.name
            # translate/v2 + interpreter-dependent variants need refs; skip meetings without
            if stage in ("translate",) and mid not in refs.get("interp", {}):
                continue
            if variant.get("needs_ref") == "interpreter_speakers" and mid not in refs.get(
                "interpreter_speakers", {}
            ):
                continue
            if variant.get("needs_ref") == "meeting_start" and mid not in refs.get("start", {}):
                continue

            if exec_path == "live-replay" and stage == "asr":
                if not (meeting_dir / "audio" / "recording.pcm").exists():
                    continue
                # transcriptions transport has no seed, so a single pass cannot
                # separate a real effect from continuous-batching jitter. Run the
                # candidate (and the shared baseline) repeats times and gate on the
                # median run, reporting the min/median/max band so a tiny near-zero
                # metric is not mistaken for a real win or loss.
                n_rep = max(1, int(variant.get("repeats", 1) or 1))
                if getattr(args, "repeats", 0):
                    n_rep = max(1, int(args.repeats))
                report_repeats = n_rep
                primary = next(iter((variant.get("gates") or {}).keys()), "hallucination.rate")

                cand_runs: list[dict[str, Any]] = []
                skip_reason = None
                for _ in range(n_rep):
                    c = await exec_live_replay(
                        meeting_dir, mid, env, max_seconds=max_seconds, window_ms=window_ms
                    )
                    if c.get("skipped"):
                        skip_reason = c["skipped"]
                        break
                    cand_runs.append(score_run(c, meeting_dir, variant, mid, refs))
                if mid not in live_baseline_cache:
                    if getattr(args, "baseline_from_journal", False):
                        # Revalidate against the LITERAL as-recorded output: score
                        # the meeting's on-disk journal (old system's real result,
                        # translations included) instead of replaying old defaults.
                        # Deterministic, no second GPU pass, and it is the honest
                        # before/after on the actual dataset the customer saw.
                        live_baseline_cache[mid] = [
                            _score_original_journal(
                                meeting_dir, variant, mid, refs, window_ms=window_ms
                            )
                        ]
                    else:
                        base_runs: list[dict[str, Any]] = []
                        for _ in range(n_rep):
                            b = await exec_live_replay(
                                meeting_dir,
                                mid,
                                baseline_env,
                                max_seconds=max_seconds,
                                window_ms=window_ms,
                            )
                            if b.get("skipped"):
                                skip_reason = skip_reason or b["skipped"]
                                break
                            base_runs.append(score_run(b, meeting_dir, variant, mid, refs))
                        live_baseline_cache[mid] = base_runs
                base_runs = live_baseline_cache[mid]
                if skip_reason or not cand_runs or not base_runs:
                    skipped = skip_reason or "no successful live runs"
                    continue

                cand_scores = _median_run(cand_runs, primary)
                base_scores = _median_run(base_runs, primary)
                self_check = _run_self_check(variant, base_scores, cand_scores)
                self_check_note = self_check
                gate_rows = evaluate_gates(base_scores, cand_scores, variant.get("gates"))
                for g in gate_rows:
                    cb = _metric_band(cand_runs, g["metric"])
                    bb = _metric_band(base_runs, g["metric"])
                    if cb or bb:
                        report_bands[g["metric"]] = {"candidate": cb, "baseline": bb}
                io.write_json(
                    results_dir / "raw" / f"{vid}__{mid}.json",
                    {
                        "variant": vid,
                        "meeting": mid,
                        "candidate": cand_scores,
                        "baseline": base_scores,
                        "gates": gate_rows,
                        "self_check": self_check,
                        "repeats": n_rep,
                        "bands": report_bands,
                        "candidate_runs": cand_runs,
                        "baseline_runs": base_runs,
                    },
                )
                if self_check and not self_check.get("ok"):
                    skipped = f"self-check failed: {self_check.get('reason')}"
                continue

            ws = _make_workspace(meeting_dir, ws_root / vid, copy_audio=False)
            _inject_meta_hints(ws, mid, refs)
            ws_base = _make_workspace(meeting_dir, ws_root / "_baseline", copy_audio=False)
            _inject_meta_hints(ws_base, mid, refs)

            # candidate + baseline runs for this stage
            if exec_path == "summary-only":
                cand = await exec_summary_only(ws, env)
                base = await exec_summary_only(ws_base, baseline_env)
            elif exec_path == "speaker-artifact":
                cand = exec_speaker_artifact(ws)
                base = exec_speaker_artifact(ws_base)
            elif exec_path == "translate-only" or (
                exec_path == "live-replay" and stage == "translate"
            ):
                cw = variant.get("translate_context_window", 0)
                cand = await exec_translate_only(ws, mid, refs, cw)
                base = await exec_translate_only(ws_base, mid, refs, 0)
            else:
                continue

            if cand.get("invalid") or base.get("invalid"):
                io.write_json(
                    results_dir / "raw" / f"{vid}__{mid}.INVALID.json",
                    {
                        "variant": vid,
                        "meeting": mid,
                        "reason": "baseline or candidate run errored",
                        "candidate_summary": cand.get("summary"),
                        "baseline_summary": base.get("summary"),
                    },
                )
                skipped = "run errored (see *.INVALID.json)"
                continue

            cand_scores = score_run(cand, ws, variant, mid, refs)
            base_scores = score_run(base, ws_base, variant, mid, refs)
            gate_rows = evaluate_gates(base_scores, cand_scores, variant.get("gates"))

            io.write_json(
                results_dir / "raw" / f"{vid}__{mid}.json",
                {
                    "variant": vid,
                    "meeting": mid,
                    "candidate": cand_scores,
                    "baseline": base_scores,
                    "gates": gate_rows,
                    "summary_candidate": cand.get("summary"),
                    "n_translated": cand.get("n_translated"),
                },
            )

        report_variants.append(
            {
                "id": vid,
                "exec_path": exec_path,
                "stage": stage,
                "gates": gate_rows,
                "skipped": skipped,
                "self_check": self_check_note,
                "repeats": report_repeats,
                "bands": report_bands,
            }
        )

    run_obj = {
        "generated_at": ts,
        "n_meetings": len(corpus),
        "n_variants": len(variants),
        "variants": report_variants,
    }
    io.write_json(results_dir / "comparison.json", run_obj)
    report_md = build_report(run_obj)
    io.write_text(results_dir / "report.md", report_md)
    print(report_md)
    print(f"\nfull results (off-repo): {results_dir}")
    failed = any(g["verdict"] == "fail" for v in report_variants for g in v.get("gates", []))
    return 1 if failed and args.fail_on_gate else 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Meeting-scribe improvement eval-suite")
    p.add_argument("--matrix", default=str(DEFAULT_MATRIX))
    p.add_argument("--corpus-dir", default=str(DEFAULT_CORPUS))
    p.add_argument("--ids", nargs="*", default=None, help="restrict to these meeting ids")
    p.add_argument("--only", nargs="*", default=None, help="restrict to these variant ids")
    p.add_argument(
        "--repeats",
        type=int,
        default=0,
        help="override per-variant repeat count (0 = use the matrix "
        "value; set 1 for an expensive full-meeting pass)",
    )
    p.add_argument(
        "--baseline-from-journal",
        action="store_true",
        help="for live-replay asr variants, use the meeting's recorded "
        "journal as the baseline (literal as-recorded before/after) "
        "instead of replaying the old-default config",
    )
    p.add_argument("--max-meetings", type=int, default=0)
    p.add_argument(
        "--enable-live", action="store_true", help="run heavy live-replay/reprocess paths"
    )
    p.add_argument(
        "--live-max-seconds",
        type=float,
        default=0.0,
        help="cap live-replay audio per meeting (0 = full meeting)",
    )
    p.add_argument(
        "--live-window-ms",
        type=int,
        nargs=2,
        default=None,
        metavar=("START", "END"),
        help="replay only this audio window (ms) for live variants",
    )
    p.add_argument("--fail-on-gate", action="store_true")
    p.add_argument("--timestamp", default=time.strftime("%Y%m%dT%H%M%S"))
    return p


def main() -> int:
    return asyncio.run(run(build_parser().parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
