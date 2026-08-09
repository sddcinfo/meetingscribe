#!/usr/bin/env python3
"""Dual+ judge translation-quality harness - Phase 0.3 of the JA↔EN
translation-quality plan.

Scores every translation in a meeting's journal.jsonl with:

  * COMET-Kiwi 22 (Unbabel/wmt22-cometkiwi-da) - reference-free,
    local, deterministic. 0-1 score per (source, candidate).
  * Local Qwen3.6-35B over the existing autosre vLLM (:8010) - runs
    Brad's rubric (Faithfulness, English fluency, Terminology/names,
    Usability - each /10) per segment with surrounding context.

External judges (Claude Opus 4.7, Codex GPT-5.5) are STRICTLY opt-in
per run and gated by both ``--allow-external-judges`` AND the env var
``SCRIBE_EXTERNAL_JUDGING_CONSENT=<meeting_id>``. When opened, the
caller's text passes through a redaction step that pseudonymises
proper nouns from ``meta.json`` attendees + the per-meeting glossary
keys (Phase 1) and masks numeric IDs ≥4 digits - only redacted text
leaves the GB10. The mapping table stays local; only its sha256 is
recorded in the manifest for traceability.

Subcommands::

    score    Score one meeting/journal - writes per-judge JSONL +
             summary.json under eval-out/<meeting>/<tag>/.
    compare  Diff two scored runs and emit a Gate-T verdict
             (mean Δ ≥ +0.03 COMET, +0.5/10 rubric mean, no segment
             regression > 0.10 / 1.5).

Privacy posture: ``docs/eval-privacy.md``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import statistics
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from meeting_scribe.config import resolve_backend_url

# The segment-extraction cluster lives in a sibling module to keep this
# script under the size ceiling. This file is run directly AND loaded by
# tests via importlib.spec_from_file_location, neither of which puts its
# own directory on sys.path - so insert it before the sibling import.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from judge_parity import (
    load_parity_thresholds,
    parity_verdict,
)
from judge_segments import (
    Segment,
    load_journal_segments,
)

# Chart-pinned ClusterIP default; a real SCRIBE_TRANSLATE_VLLM_URL in the
# environment still wins. No localhost fallback.
DEFAULT_TRANSLATE_URL = resolve_backend_url("translate_vllm_url")
DEFAULT_OUTPUT_ROOT = Path(__file__).resolve().parent.parent.parent / "eval-out"

GATE_T_THRESHOLDS = {
    "comet_kiwi_mean_delta": 0.03,
    "rubric_mean_delta": 0.5,  # out of 10
    "comet_kiwi_per_segment_regression": -0.10,
    "rubric_per_segment_regression": -1.5,
}


# ──────────────────────────────────────────────────────────────────────
# Redaction (only invoked before sending to EXTERNAL judges)
# ──────────────────────────────────────────────────────────────────────


@dataclass
class RedactionResult:
    """Per-segment redacted (source, candidate) pair + the mapping
    table used. The mapping table stays local; only its sha256 ships
    in any manifest."""

    redacted_source: str
    redacted_candidate: str
    mapping: dict[str, str]


def build_redactor(*, attendees: list[str] | None = None, glossary_keys: list[str] | None = None):
    """Return a (redact_segment, full_mapping_table, table_sha) tuple."""
    attendees = attendees or []
    glossary_keys = glossary_keys or []
    persons = sorted({a.strip() for a in attendees if a.strip()}, key=len, reverse=True)
    orgs = sorted(
        {t.strip() for t in glossary_keys if t.strip()},
        key=len,
        reverse=True,
    )

    # One table, longest-first ACROSS both groups. _redact_one applies
    # str.replace in insertion order, so inserting all persons before all
    # orgs let a short attendee name corrupt a longer glossary term it is
    # a substring of (person "Ed" turned org "PowerEdge" into
    # "PowerPERSON_1ge", leaking most of the supposedly-redacted term to
    # the external judges). Numbering stays per-group.
    person_labels = {p: f"PERSON_{i + 1}" for i, p in enumerate(persons)}
    org_labels = {o: f"TERM_{i + 1}" for i, o in enumerate(orgs)}
    table: dict[str, str] = {}
    for src in sorted([*persons, *orgs], key=len, reverse=True):
        if src not in table:
            table[src] = person_labels.get(src) or org_labels[src]

    digit_pat = re.compile(r"\b\d{4,}\b")

    def _redact_one(text: str) -> str:
        out = text
        for src, dst in table.items():
            if not src:
                continue
            out = out.replace(src, dst)
        out = digit_pat.sub("NUM", out)
        return out

    def redact(seg: Segment) -> RedactionResult:
        return RedactionResult(
            redacted_source=_redact_one(seg.source_text),
            redacted_candidate=_redact_one(seg.candidate_translation),
            mapping=dict(table),
        )

    table_sha = hashlib.sha256(
        json.dumps(table, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()

    return redact, table, table_sha


# ──────────────────────────────────────────────────────────────────────
# Judges
# ──────────────────────────────────────────────────────────────────────


def score_comet_kiwi(segments: list[Segment]) -> list[float | None]:
    """Per-segment COMET-Kiwi 22 scores. Returns one float per segment,
    or None for that segment if the model isn't available.

    Loads the model once on first invocation; subsequent runs are
    batched. Disabled cleanly when unbabel-comet isn't importable.
    """
    try:
        from comet import download_model, load_from_checkpoint  # type: ignore
    except ImportError:
        print(
            "  [comet-kiwi] unbabel-comet not importable - install via "
            "`pip install unbabel-comet` or skip with --no-comet",
            file=sys.stderr,
        )
        return [None] * len(segments)

    print("  [comet-kiwi] loading Unbabel/wmt22-cometkiwi-da ...", file=sys.stderr)
    try:
        model_path = download_model("Unbabel/wmt22-cometkiwi-da")
        model = load_from_checkpoint(model_path)
    except Exception as exc:
        print(f"  [comet-kiwi] model load failed: {exc}", file=sys.stderr)
        return [None] * len(segments)

    data = [
        {
            "src": seg.source_text,
            "mt": seg.candidate_translation,
        }
        for seg in segments
    ]
    try:
        prediction = model.predict(data, batch_size=8, gpus=0, progress_bar=False)
    except Exception as exc:
        print(f"  [comet-kiwi] predict failed: {exc}", file=sys.stderr)
        return [None] * len(segments)

    raw_scores = list(prediction.scores) if hasattr(prediction, "scores") else list(prediction[0])
    if len(raw_scores) != len(segments):
        print(
            f"  [comet-kiwi] shape mismatch: got {len(raw_scores)} scores "
            f"for {len(segments)} segments",
            file=sys.stderr,
        )
        return [None] * len(segments)
    return [float(s) for s in raw_scores]


RUBRIC_PROMPT = """You are evaluating a machine translation of one utterance from a real \
business meeting. Score it on the following four axes (each 0-10):

  * faithfulness - does the translation preserve the speaker's meaning, \
including subtle business context? 10 = perfect, 5 = gist preserved but key \
details lost, 0 = unrelated.
  * fluency - is the English (or Japanese) target natural and \
grammatical? 10 = native-fluent, 0 = unparseable.
  * terminology - proper nouns, company names, technical terms, numbers. \
10 = all correct, 0 = all garbled.
  * usability - would a business reader trust this line in a report? \
10 = ship as-is, 5 = needs human edit, 0 = harmful / misleading.

You will see:
  - SOURCE         (the original utterance, may be noisy ASR output)
  - CANDIDATE      (the machine translation under evaluation)
  - CONTEXT_BEFORE (a few preceding utterances; for disambiguation only)
  - CONTEXT_AFTER  (a few following utterances; for disambiguation only)

The source itself may contain ASR errors. Judge the TRANSLATION's quality
given that source - do not penalise the translation for faithfully rendering
a garbled source; mention it in `notes` instead.

Respond with EXACTLY this JSON (no prose, no markdown fences):

{"faithfulness": <0-10>, "fluency": <0-10>, "terminology": <0-10>, "usability": <0-10>, "notes": "<one sentence>"}
"""


def _rubric_user_payload(seg: Segment) -> str:
    return (
        f"SOURCE ({seg.source_lang}): {seg.source_text}\n"
        f"CANDIDATE ({seg.target_lang}): {seg.candidate_translation}\n"
        f"CONTEXT_BEFORE: {seg.context_before or '(none)'}\n"
        f"CONTEXT_AFTER: {seg.context_after or '(none)'}"
    )


def _parse_rubric_json(raw: str) -> dict[str, Any] | None:
    """Be lenient: strip ```json fences, find the first {...} block."""
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n", "", text)
        text = text.rstrip("`").rstrip()
    m = re.search(r"\{[^{}]*\}", text, re.DOTALL)
    if m:
        text = m.group(0)
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict):
        return None
    required = {"faithfulness", "fluency", "terminology", "usability"}
    if not required.issubset(obj.keys()):
        return None
    return obj


def score_qwen_local(
    segments: list[Segment],
    *,
    translate_url: str = DEFAULT_TRANSLATE_URL,
    timeout: float = 60.0,
) -> list[dict[str, Any] | None]:
    """Per-segment rubric scores from the local Qwen3.6-35B on the
    autosre vLLM at translate_url. Returns one dict per segment (or
    None if the call failed)."""
    try:
        import httpx  # type: ignore
    except ImportError:
        print(
            "  [qwen-local] httpx not importable - run from the meeting-scribe venv",
            file=sys.stderr,
        )
        return [None] * len(segments)

    out: list[dict[str, Any] | None] = []
    with httpx.Client(timeout=timeout) as client:
        try:
            models = client.get(f"{translate_url}/v1/models").json()
            model_id = models["data"][0]["id"]
        except Exception:
            model_id = "default"

        for i, seg in enumerate(segments):
            try:
                resp = client.post(
                    f"{translate_url}/v1/chat/completions",
                    json={
                        "model": model_id,
                        "messages": [
                            {"role": "system", "content": RUBRIC_PROMPT},
                            {"role": "user", "content": _rubric_user_payload(seg)},
                        ],
                        "max_tokens": 300,
                        "temperature": 0.0,
                        "chat_template_kwargs": {"enable_thinking": False},
                    },
                )
                resp.raise_for_status()
                raw = resp.json()["choices"][0]["message"]["content"]
                if "</think>" in raw:
                    raw = raw.split("</think>")[-1].strip()
                parsed = _parse_rubric_json(raw)
                out.append(parsed)
            except Exception as exc:
                print(
                    f"  [qwen-local] seg {i + 1}/{len(segments)} failed: {exc}",
                    file=sys.stderr,
                )
                out.append(None)
            if (i + 1) % 20 == 0:
                print(
                    f"  [qwen-local] scored {i + 1}/{len(segments)}",
                    file=sys.stderr,
                )
    return out


def _external_judge_runner(
    segments: list[Segment],
    *,
    label: str,
    api_call,
    redact_fn,
) -> list[dict[str, Any] | None]:
    """Shared driver for Anthropic + OpenAI judges. ``api_call(messages)``
    returns the model's raw text response. Each segment is redacted
    before being passed to ``api_call``."""
    out: list[dict[str, Any] | None] = []
    for i, seg in enumerate(segments):
        red = redact_fn(seg)
        try:
            raw = api_call(
                [
                    {"role": "system", "content": RUBRIC_PROMPT},
                    {
                        "role": "user",
                        "content": (
                            f"SOURCE ({seg.source_lang}): {red.redacted_source}\n"
                            f"CANDIDATE ({seg.target_lang}): {red.redacted_candidate}\n"
                            "CONTEXT_BEFORE: (redacted)\n"
                            "CONTEXT_AFTER: (redacted)"
                        ),
                    },
                ]
            )
            parsed = _parse_rubric_json(raw or "")
            out.append(parsed)
        except Exception as exc:
            print(
                f"  [{label}] seg {i + 1}/{len(segments)} failed: {exc}",
                file=sys.stderr,
            )
            out.append(None)
        if (i + 1) % 10 == 0:
            print(f"  [{label}] scored {i + 1}/{len(segments)}", file=sys.stderr)
    return out


def score_opus_external(segments: list[Segment], *, redact_fn) -> list[dict[str, Any] | None]:
    """Claude Opus 4.7 - opt-in only, redacted text only."""
    try:
        import anthropic  # type: ignore
    except ImportError:
        print(
            "  [opus] anthropic SDK not importable - install via "
            "`pip install anthropic` or omit --allow-external-judges",
            file=sys.stderr,
        )
        return [None] * len(segments)

    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        print("  [opus] ANTHROPIC_API_KEY not set - skipping", file=sys.stderr)
        return [None] * len(segments)

    client = anthropic.Anthropic(api_key=api_key)

    def call(messages: list[dict[str, str]]) -> str:
        sys_msg = next((m["content"] for m in messages if m["role"] == "system"), "")
        user_msgs = [m for m in messages if m["role"] == "user"]
        resp = client.messages.create(
            model="claude-opus-4-8",
            max_tokens=300,
            system=sys_msg,
            messages=[{"role": "user", "content": user_msgs[0]["content"]}],
        )
        return "".join(getattr(b, "text", "") for b in resp.content)

    return _external_judge_runner(segments, label="opus", api_call=call, redact_fn=redact_fn)


def score_codex_external(segments: list[Segment], *, redact_fn) -> list[dict[str, Any] | None]:
    """Codex GPT-5.6-sol - opt-in only, redacted text only."""
    try:
        import openai  # type: ignore
    except ImportError:
        print(
            "  [codex] openai SDK not importable - install via "
            "`pip install openai` or omit --allow-external-judges",
            file=sys.stderr,
        )
        return [None] * len(segments)

    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        print("  [codex] OPENAI_API_KEY not set - skipping", file=sys.stderr)
        return [None] * len(segments)

    client = openai.OpenAI(api_key=api_key)

    def call(messages: list[dict[str, str]]) -> str:
        resp = client.chat.completions.create(
            model="gpt-5.6-sol",
            messages=messages,
            max_completion_tokens=300,
        )
        return resp.choices[0].message.content or ""

    return _external_judge_runner(segments, label="codex", api_call=call, redact_fn=redact_fn)


# ──────────────────────────────────────────────────────────────────────
# Aggregation + IO
# ──────────────────────────────────────────────────────────────────────


def _mean(xs: list[float | int]) -> float:
    return statistics.fmean(xs) if xs else 0.0


def _stdev(xs: list[float | int]) -> float:
    return statistics.pstdev(xs) if len(xs) > 1 else 0.0


def aggregate_rubric(scores: list[dict[str, Any] | None]) -> dict[str, Any]:
    axes = ("faithfulness", "fluency", "terminology", "usability")
    per_axis: dict[str, list[float]] = {a: [] for a in axes}
    coverage = 0
    for s in scores:
        if not s:
            continue
        coverage += 1
        for a in axes:
            v = s.get(a)
            if isinstance(v, (int, float)):
                per_axis[a].append(float(v))
    means = {a: _mean(per_axis[a]) for a in axes}
    overall = _mean([m for m in means.values()])
    return {
        "axes": {
            a: {"mean": means[a], "stdev": _stdev(per_axis[a]), "n": len(per_axis[a])} for a in axes
        },
        "overall_mean": overall,
        "coverage": coverage,
        "total": len(scores),
    }


def write_scorecard(
    *,
    out_dir: Path,
    meeting_id: str,
    tag: str,
    journal_path: Path,
    segments: list[Segment],
    comet_kiwi: list[float | None],
    qwen_local: list[dict[str, Any] | None],
    opus: list[dict[str, Any] | None] | None,
    codex: list[dict[str, Any] | None] | None,
    redaction_table_sha: str | None,
    judges_used: list[str],
) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)

    # Per-segment JSONLs
    (out_dir / "cometkiwi.jsonl").write_text(
        "\n".join(
            json.dumps({"segment_id": seg.segment_id, "score": s}, ensure_ascii=False)
            for seg, s in zip(segments, comet_kiwi, strict=True)
        )
    )
    (out_dir / "qwen-local.jsonl").write_text(
        "\n".join(
            json.dumps(
                {"segment_id": seg.segment_id, "scores": s},
                ensure_ascii=False,
            )
            for seg, s in zip(segments, qwen_local, strict=True)
        )
    )
    if opus is not None:
        (out_dir / "opus.jsonl").write_text(
            "\n".join(
                json.dumps(
                    {"segment_id": seg.segment_id, "scores": s},
                    ensure_ascii=False,
                )
                for seg, s in zip(segments, opus, strict=True)
            )
        )
    if codex is not None:
        (out_dir / "codex.jsonl").write_text(
            "\n".join(
                json.dumps(
                    {"segment_id": seg.segment_id, "scores": s},
                    ensure_ascii=False,
                )
                for seg, s in zip(segments, codex, strict=True)
            )
        )

    # Aggregate summary
    comet_vals = [s for s in comet_kiwi if s is not None]
    summary: dict[str, Any] = {
        "meeting_id": meeting_id,
        "tag": tag,
        "journal_sha256": _sha256(journal_path.read_bytes()),
        "scored_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "segments": len(segments),
        "judges_used": judges_used,
        "cometkiwi": {
            "mean": _mean(comet_vals),
            "stdev": _stdev(comet_vals),
            "coverage": len(comet_vals),
            "total": len(comet_kiwi),
        },
        "qwen_local": aggregate_rubric(qwen_local),
        "thresholds": GATE_T_THRESHOLDS,
    }
    if opus is not None:
        summary["opus"] = aggregate_rubric(opus)
    if codex is not None:
        summary["codex"] = aggregate_rubric(codex)
    if redaction_table_sha is not None:
        summary["redaction_table_sha256"] = redaction_table_sha

    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2))
    return out_dir / "summary.json"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ──────────────────────────────────────────────────────────────────────
# Compare (Gate T)
# ──────────────────────────────────────────────────────────────────────


def _load_jsonl_scores(path: Path) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if not path.exists():
        return out
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        sid = obj.get("segment_id")
        if sid:
            out[sid] = obj
    return out


def gate_t_verdict(baseline_dir: Path, candidate_dir: Path) -> dict[str, Any]:
    """Compute the Gate-T pass/fail."""
    b_summary = json.loads((baseline_dir / "summary.json").read_text())
    c_summary = json.loads((candidate_dir / "summary.json").read_text())

    comet_delta = c_summary["cometkiwi"]["mean"] - b_summary["cometkiwi"]["mean"]
    qwen_delta = c_summary["qwen_local"]["overall_mean"] - b_summary["qwen_local"]["overall_mean"]

    # Per-segment regressions
    b_comet = _load_jsonl_scores(baseline_dir / "cometkiwi.jsonl")
    c_comet = _load_jsonl_scores(candidate_dir / "cometkiwi.jsonl")
    b_qwen = _load_jsonl_scores(baseline_dir / "qwen-local.jsonl")
    c_qwen = _load_jsonl_scores(candidate_dir / "qwen-local.jsonl")

    comet_regressions: list[dict[str, Any]] = []
    rubric_regressions: list[dict[str, Any]] = []
    for sid in set(b_comet) & set(c_comet):
        bv = b_comet[sid].get("score")
        cv = c_comet[sid].get("score")
        if bv is None or cv is None:
            continue
        delta = cv - bv
        if delta < GATE_T_THRESHOLDS["comet_kiwi_per_segment_regression"]:
            comet_regressions.append(
                {"segment_id": sid, "baseline": bv, "candidate": cv, "delta": delta}
            )

    for sid in set(b_qwen) & set(c_qwen):
        bs = (b_qwen[sid] or {}).get("scores") or {}
        cs = (c_qwen[sid] or {}).get("scores") or {}
        if not bs or not cs:
            continue
        bm = _mean(
            [
                v
                for v in (
                    bs.get(a) for a in ("faithfulness", "fluency", "terminology", "usability")
                )
                if isinstance(v, (int, float))
            ]
        )
        cm = _mean(
            [
                v
                for v in (
                    cs.get(a) for a in ("faithfulness", "fluency", "terminology", "usability")
                )
                if isinstance(v, (int, float))
            ]
        )
        delta = cm - bm
        if delta < GATE_T_THRESHOLDS["rubric_per_segment_regression"]:
            rubric_regressions.append(
                {"segment_id": sid, "baseline": bm, "candidate": cm, "delta": delta}
            )

    passes_comet_floor = comet_delta >= GATE_T_THRESHOLDS["comet_kiwi_mean_delta"]
    passes_qwen_floor = qwen_delta >= GATE_T_THRESHOLDS["rubric_mean_delta"]
    no_comet_regressions = not comet_regressions
    no_rubric_regressions = not rubric_regressions

    verdict = (
        "PASS"
        if (
            passes_comet_floor
            and passes_qwen_floor
            and no_comet_regressions
            and no_rubric_regressions
        )
        else "FAIL"
    )

    return {
        "verdict": verdict,
        "comet_kiwi_mean_delta": comet_delta,
        "rubric_mean_delta": qwen_delta,
        "comet_per_segment_regressions": comet_regressions,
        "rubric_per_segment_regressions": rubric_regressions,
        "passes_comet_floor": passes_comet_floor,
        "passes_qwen_floor": passes_qwen_floor,
        "no_comet_regressions": no_comet_regressions,
        "no_rubric_regressions": no_rubric_regressions,
        "thresholds": GATE_T_THRESHOLDS,
    }


# ──────────────────────────────────────────────────────────────────────
# CLI
# ──────────────────────────────────────────────────────────────────────


def cmd_score(args: argparse.Namespace) -> int:
    journal_path = Path(args.journal)
    if not journal_path.exists():
        print(f"error: journal not found: {journal_path}", file=sys.stderr)
        return 1

    segments = load_journal_segments(journal_path)
    if not segments:
        print("error: no translatable segments in journal", file=sys.stderr)
        return 1
    print(f"loaded {len(segments)} segments from {journal_path}")

    out_dir = (
        Path(args.out_dir) if args.out_dir else (DEFAULT_OUTPUT_ROOT / args.meeting_id / args.tag)
    )

    # COMET-Kiwi (local default unless --no-comet)
    if args.no_comet:
        comet_kiwi: list[float | None] = [None] * len(segments)
        print("comet-kiwi: skipped (--no-comet)")
    else:
        print("scoring with COMET-Kiwi 22 ...")
        comet_kiwi = score_comet_kiwi(segments)

    # Local Qwen judge (default on unless --no-qwen-local)
    if args.no_qwen_local:
        qwen_local: list[dict[str, Any] | None] = [None] * len(segments)
        print("qwen-local: skipped (--no-qwen-local)")
    else:
        print(f"scoring with Qwen3.6-35B (local, {args.translate_url}) ...")
        qwen_local = score_qwen_local(segments, translate_url=args.translate_url)

    # External judges - gated on BOTH --allow-external-judges and consent env
    opus: list[dict[str, Any] | None] | None = None
    codex: list[dict[str, Any] | None] | None = None
    redaction_table_sha: str | None = None
    judges_used = []
    if not args.no_comet:
        judges_used.append("cometkiwi")
    if not args.no_qwen_local:
        judges_used.append("qwen-local")

    if args.allow_external_judges:
        consent = os.environ.get("SCRIBE_EXTERNAL_JUDGING_CONSENT", "")
        if consent != args.meeting_id:
            print(
                "error: --allow-external-judges requires "
                f"SCRIBE_EXTERNAL_JUDGING_CONSENT={args.meeting_id!r} (got "
                f"{consent!r}). External egress refused.",
                file=sys.stderr,
            )
            return 1
        glossary_keys: list[str] = []
        attendees: list[str] = []
        if args.glossary_file:
            gpath = Path(args.glossary_file)
            if gpath.exists():
                gj = json.loads(gpath.read_text())
                glossary_keys = list((gj.get("terms") or {}).keys())
        if args.attendees_file:
            apath = Path(args.attendees_file)
            if apath.exists():
                aj = json.loads(apath.read_text())
                attendees = list(aj.get("attendees") or [])
        redact_fn, _table, redaction_table_sha = build_redactor(
            attendees=attendees, glossary_keys=glossary_keys
        )

        if not args.no_opus:
            print("scoring with Claude Opus 4.7 (redacted, opt-in) ...")
            opus = score_opus_external(segments, redact_fn=redact_fn)
            judges_used.append("opus")
        if not args.no_codex:
            print("scoring with Codex GPT-5.5 (redacted, opt-in) ...")
            codex = score_codex_external(segments, redact_fn=redact_fn)
            judges_used.append("codex")

    summary_path = write_scorecard(
        out_dir=out_dir,
        meeting_id=args.meeting_id,
        tag=args.tag,
        journal_path=journal_path,
        segments=segments,
        comet_kiwi=comet_kiwi,
        qwen_local=qwen_local,
        opus=opus,
        codex=codex,
        redaction_table_sha=redaction_table_sha,
        judges_used=judges_used,
    )
    print(f"summary: {summary_path}")
    return 0


def cmd_freeze_baseline(args: argparse.Namespace) -> int:
    """Distill a scorecard directory into a compact baseline fixture
    (rubric means + bottom-decile segment list) so future waves know
    which segments are the "targets to beat" without reading the full
    JSONLs. Output lands at ``tests/fixtures/eval/<meeting>.baseline.json``
    unless ``--out`` overrides it."""
    scorecard_dir = Path(args.scorecard_dir)
    summary_path = scorecard_dir / "summary.json"
    qwen_path = scorecard_dir / "qwen-local.jsonl"
    if not summary_path.exists():
        print(f"error: no summary.json under {scorecard_dir}", file=sys.stderr)
        return 1
    if not qwen_path.exists():
        print(f"error: no qwen-local.jsonl under {scorecard_dir}", file=sys.stderr)
        return 1

    summary = json.loads(summary_path.read_text())
    axes = ("faithfulness", "fluency", "terminology", "usability")
    items: list[dict[str, Any]] = []
    for line in qwen_path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        obj = json.loads(line)
        sid = obj.get("segment_id")
        s = obj.get("scores") or {}
        if not s or not sid:
            continue
        vals = [float(s[a]) for a in axes if isinstance(s.get(a), (int, float))]
        if len(vals) != len(axes):
            continue
        items.append(
            {
                "segment_id": sid,
                "mean": _mean(vals),
                "scores": {a: float(s[a]) for a in axes},
                "notes": s.get("notes", ""),
            }
        )
    items.sort(key=lambda x: x["mean"])
    bottom = items[: max(1, len(items) // 10)]

    rubric = summary.get("qwen_local", {}).get("axes", {})
    comet_status = (
        "scored"
        if summary.get("cometkiwi", {}).get("coverage", 0) > 0
        else "skipped (bench extras not installed)"
    )

    out_path = (
        Path(args.out)
        if args.out
        else Path(__file__).resolve().parent.parent.parent
        / "tests"
        / "fixtures"
        / "eval"
        / f"{args.meeting_id}.baseline.json"
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out = {
        "meeting_id": args.meeting_id,
        "tag": summary.get("tag", "baseline"),
        "frozen_snapshot": args.snapshot or "",
        "scored_at_utc": summary.get("scored_at_utc"),
        "journal_sha256": summary.get("journal_sha256"),
        "segments": summary.get("segments", len(items)),
        "judges_used": summary.get("judges_used", []),
        "rubric_means": {
            "faithfulness": rubric.get("faithfulness", {}).get("mean"),
            "fluency": rubric.get("fluency", {}).get("mean"),
            "terminology": rubric.get("terminology", {}).get("mean"),
            "usability": rubric.get("usability", {}).get("mean"),
            "overall": summary.get("qwen_local", {}).get("overall_mean"),
        },
        "cometkiwi_status": comet_status,
        "cometkiwi_mean": summary.get("cometkiwi", {}).get("mean"),
        "bottom_decile_segments": bottom,
    }
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=2))
    print(f"baseline fixture: {out_path}")
    print(
        f"  segments={out['segments']}  bottom_decile={len(bottom)}  "
        f"overall_mean={out['rubric_means']['overall']}"
    )
    return 0


def _cmd_compare_parity(args: argparse.Namespace, baseline: Path, candidate: Path) -> int:
    """The ``compare --parity`` path: a bounded-regression-rate gate for
    "is this a safe lateral move" decisions, as opposed to Gate-T's
    strict improvement gate. See judge_parity.py for the math."""
    thresholds_path = (
        Path(args.thresholds) if args.thresholds else DEFAULT_OUTPUT_ROOT / "parity_thresholds.json"
    )
    thresholds = load_parity_thresholds(thresholds_path)
    verdict = parity_verdict(baseline, candidate, thresholds)

    if args.json:
        print(json.dumps(verdict, ensure_ascii=False, indent=2))
        return 0 if verdict["verdict"] == "PASS" else 1

    print(f"Parity verdict: {verdict['verdict']}  (thresholds: {thresholds_path})")
    for name, c in verdict["criteria"].items():
        mark = "ok" if c["pass"] else "FAIL"
        print(f"  [{mark}] {name}: {c}")
    print(f"  baseline scorecard sha256={verdict['baseline_scorecard_sha256']}")
    print(f"  candidate scorecard sha256={verdict['candidate_scorecard_sha256']}")
    return 0 if verdict["verdict"] == "PASS" else 1


def cmd_compare(args: argparse.Namespace) -> int:
    baseline = Path(args.baseline)
    candidate = Path(args.candidate)
    if not (baseline / "summary.json").exists():
        print(f"error: no summary.json under {baseline}", file=sys.stderr)
        return 1
    if not (candidate / "summary.json").exists():
        print(f"error: no summary.json under {candidate}", file=sys.stderr)
        return 1

    if args.parity:
        return _cmd_compare_parity(args, baseline, candidate)

    verdict = gate_t_verdict(baseline, candidate)
    if args.json:
        print(json.dumps(verdict, ensure_ascii=False, indent=2))
        return 0 if verdict["verdict"] == "PASS" else 1

    print(f"Gate-T verdict: {verdict['verdict']}")
    print(
        f"  COMET-Kiwi  mean Δ = {verdict['comet_kiwi_mean_delta']:+.4f} "
        f"(need ≥ +{GATE_T_THRESHOLDS['comet_kiwi_mean_delta']:.2f})"
    )
    print(
        f"  Rubric      mean Δ = {verdict['rubric_mean_delta']:+.4f} "
        f"(need ≥ +{GATE_T_THRESHOLDS['rubric_mean_delta']:.2f})"
    )
    print(
        f"  COMET regressions   = {len(verdict['comet_per_segment_regressions'])} "
        f"(must be 0; per-seg floor Δ ≥ "
        f"{GATE_T_THRESHOLDS['comet_kiwi_per_segment_regression']:+.2f})"
    )
    print(
        f"  Rubric regressions  = {len(verdict['rubric_per_segment_regressions'])} "
        f"(must be 0; per-seg floor Δ ≥ "
        f"{GATE_T_THRESHOLDS['rubric_per_segment_regression']:+.2f})"
    )
    return 0 if verdict["verdict"] == "PASS" else 1


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="judge_translation",
        description="Dual+ judge translation-quality harness for the JA↔EN plan.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    sc = sub.add_parser("score", help="score one journal.jsonl")
    sc.add_argument("--journal", required=True, help="path to journal.jsonl")
    sc.add_argument("--meeting-id", required=True, help="meeting id for output dir + consent gate")
    sc.add_argument("--tag", required=True, help="run tag (e.g. baseline-production, w1-glossary)")
    sc.add_argument(
        "--out-dir", default=None, help="override output dir (default eval-out/<id>/<tag>)"
    )
    sc.add_argument("--translate-url", default=DEFAULT_TRANSLATE_URL)
    sc.add_argument("--no-comet", action="store_true", help="skip COMET-Kiwi 22")
    sc.add_argument("--no-qwen-local", action="store_true", help="skip the local Qwen judge")
    sc.add_argument(
        "--allow-external-judges",
        action="store_true",
        help="enable Claude Opus 4.7 + Codex GPT-5.5 (also requires "
        "SCRIBE_EXTERNAL_JUDGING_CONSENT=<meeting_id>)",
    )
    sc.add_argument("--no-opus", action="store_true", help="when external opened, skip Opus")
    sc.add_argument("--no-codex", action="store_true", help="when external opened, skip Codex")
    sc.add_argument(
        "--glossary-file",
        default=None,
        help="path to meetings/<id>/glossary.json; keys feed the redactor",
    )
    sc.add_argument(
        "--attendees-file",
        default=None,
        help="path to meetings/<id>/attendees.json; names feed the redactor",
    )

    cmp_ = sub.add_parser("compare", help="diff two scored runs; Gate-T verdict")
    cmp_.add_argument("--baseline", required=True, help="baseline scorecard dir")
    cmp_.add_argument("--candidate", required=True, help="candidate scorecard dir")
    cmp_.add_argument("--json", action="store_true", help="machine-readable JSON output")
    cmp_.add_argument(
        "--parity",
        action="store_true",
        help="use the parity gate (bounded per-judge regression rate + "
        "coverage floor) instead of the strict Gate-T improvement gate",
    )
    cmp_.add_argument(
        "--thresholds",
        default=None,
        help="path to a parity threshold JSON config (only used with "
        f"--parity; default {DEFAULT_OUTPUT_ROOT / 'parity_thresholds.json'}, "
        "written with defaults if absent)",
    )

    fb = sub.add_parser(
        "freeze-baseline",
        help="distill a scorecard dir into tests/fixtures/eval/<id>.baseline.json",
    )
    fb.add_argument("--scorecard-dir", required=True, help="dir produced by `score`")
    fb.add_argument("--meeting-id", required=True, help="meeting id (filename + lookup key)")
    fb.add_argument(
        "--snapshot",
        default="",
        help="optional: the meetings/<id>/versions/<tag> dir name this scorecard came from",
    )
    fb.add_argument("--out", default=None, help="override output path")

    args = parser.parse_args()
    return {
        "score": cmd_score,
        "compare": cmd_compare,
        "freeze-baseline": cmd_freeze_baseline,
    }[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
