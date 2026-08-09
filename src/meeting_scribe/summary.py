"""AI-powered meeting summary generation via Qwen3.6.

Reads the meeting transcript from journal.jsonl, sends a structured prompt
to the vLLM translation endpoint (Qwen3.6-35B), and generates a comprehensive
meeting summary with key insights, named entities, categorized action items,
and speaker statistics.

Output saved as summary.json in the meeting directory.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import time
from pathlib import Path

import httpx

from meeting_scribe.backends.asr_filters import _looks_like_romaji_japanese
from meeting_scribe.backends.model_detect import resolve_served_model
from meeting_scribe.server_support.meeting_artifacts import prefer_event

logger = logging.getLogger(__name__)


def _is_hygienic(event: dict) -> bool:
    """Return False for transcript rows that should not feed the summary
    LLM. Mirrors the ASR-boundary drops in :mod:`backends.asr_vllm` so
    pre-fix journals get the same scrub at summary time, and so any new
    contamination class added at the ASR boundary automatically extends
    here too via the shared classifier.

    Drops:
      * EN-tagged text that the romaji-Japanese classifier flags
        (``Speedo, kai sen gata ni tsuite wa marukawa.``).
      * JA-tagged text with ≥4 total Hangul chars summed across the
        segment (``Ah, 운영 회사 니 쪽에 …``).
      * Any segment whose translation was rejected with a
        ``source_language_mismatch:*`` reason.
    """
    text = event.get("text") or ""
    lang = event.get("language") or ""
    if lang == "en":
        matched, _ = _looks_like_romaji_japanese(text)
        if matched:
            return False
    if lang == "ja" and len(re.findall(r"[가-힯]", text)) >= 4:
        return False
    tr = event.get("translation") or {}
    return not (
        tr.get("status") == "failed"
        and (tr.get("reason") or "").startswith("source_language_mismatch")
    )


def _load_and_dedup_events(meeting_dir: Path) -> list[dict]:
    """Load finals from journal.jsonl, dedup by segment_id keeping the
    preferred revision per :func:`prefer_event`, sort chronologically.

    Shared by :func:`build_transcript_text` and
    :func:`compute_hygiene_stats` so contamination counts and the summary
    LLM input are computed from the same set of events (avoids the
    iteration-2 reviewer concern about comparing unlike event sets).
    """
    journal_path = meeting_dir / "journal.jsonl"
    if not journal_path.exists():
        return []

    best: dict[str, dict] = {}
    for line in journal_path.read_text().splitlines():
        if not line.strip():
            continue
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not e.get("is_final") or not e.get("text"):
            continue
        sid = e.get("segment_id")
        if not sid:
            continue
        existing = best.get(sid)
        best[sid] = e if existing is None else prefer_event(existing, e)
    return sorted(best.values(), key=lambda e: e.get("start_ms", 0))


def compute_hygiene_stats(meeting_dir: Path) -> tuple[int, int]:
    """Return ``(kept_count, dropped_count)`` for transcript hygiene
    using the same dedup + filter as :func:`build_transcript_text`.

    Used by the eager-summary promotion gate in
    ``routes/meeting_lifecycle.py:_finalize_phase_b_inline`` to force
    regeneration when a non-trivial fraction of segments would be
    dropped from the summary input. Single source of truth for hygiene
    metrics: numerator and denominator come from the same deduped pass.
    """
    deduped = _load_and_dedup_events(meeting_dir)
    if not deduped:
        return 0, 0
    kept = sum(1 for e in deduped if _is_hygienic(e))
    return kept, len(deduped) - kept


# ── Shared transcript builder ────────────────────────────────────────────

# Conservative chars-per-token estimate for mixed CJK/English transcripts.
# CJK ≈ 1-2 chars/token, English ≈ 4 chars/token. 3 is a safe middle.
_CHARS_PER_TOKEN = 3

# Token budget: 128K context − 3K prompt − 8K output = 117K for transcript.
# At 3 chars/token → 100K chars max.
_DEFAULT_MAX_TRANSCRIPT_CHARS = 100_000

# Output budget for the final structured summary. The schema asks for an
# exhaustive extraction (every named entity, multi-paragraph insights, all
# topics/quotes), so a full 111-min meeting's JSON ran past the old 8192 cap
# and came back truncated (finish_reason=length) - the parse then failed and
# the whole summary was lost. 16384 holds a complete town-hall summary with
# headroom; the parser also salvages a partial if a meeting ever overruns it.
_FINAL_SUMMARY_MAX_TOKENS = 16_384

# HTTP read timeout for the final summary call. It scales with the output
# budget: a full town-hall summary already generates for ~145s, and doubling
# the token cap doubled the worst-case generation time, so the old 180s default
# left almost no margin and a busy GPU tripped a ReadTimeout. 360s keeps the
# call alive long enough to finish the larger JSON before the one retry.
_FINAL_SUMMARY_TIMEOUT_S = 360.0


def _event_cluster(e: dict) -> int | None:
    sp = e.get("speakers") or []
    if not sp:
        return None
    return sp[0].get("_raw_cluster_id", sp[0].get("cluster_id"))


def build_transcript_text(
    meeting_dir: Path,
    max_chars: int = _DEFAULT_MAX_TRANSCRIPT_CHARS,
    *,
    start_ms: int | None = None,
    drop_clusters: set[int] | None = None,
) -> tuple[list[dict], str]:
    """Load and format the meeting transcript from journal.jsonl.

    Applies the hygiene filter (:func:`_is_hygienic`) so summary prompts
    never see romaji-Japanese, Hangul-in-JA, or
    ``source_language_mismatch``-rejected segments - these would otherwise
    leak as named entities / quotes / topics in the generated summary.

    Returns:
        Tuple of (deduplicated, hygiene-filtered events sorted
        chronologically, formatted transcript text). The transcript text
        is truncated to ``max_chars`` using middle-truncation to preserve
        both the opening and closing of the meeting.
    """
    speakers_path = meeting_dir / "detected_speakers.json"

    deduped = _load_and_dedup_events(meeting_dir)
    if not deduped:
        return [], ""

    events = [e for e in deduped if _is_hygienic(e)]
    # Meeting-start boundary (v5): drop pre-meeting setup chatter so it does not
    # surface as real decisions/topics in the summary.
    if start_ms:
        events = [e for e in events if e.get("start_ms", 0) >= start_ms]
    # Interpreter-mode (v6): drop a consecutive-interpreter speaker so their
    # restated content is not double-counted alongside the original speaker.
    if drop_clusters:
        events = [e for e in events if _event_cluster(e) not in drop_clusters]
    dropped = len(deduped) - len(events)
    if dropped:
        logger.info(
            "Summary hygiene: dropped %d of %d events (%.1f%%) before LLM prompt",
            dropped,
            len(deduped),
            100.0 * dropped / max(1, len(deduped)),
        )

    if not events:
        return [], ""

    speakers: list[dict] = []
    if speakers_path.exists():
        with contextlib.suppress(json.JSONDecodeError):
            speakers = json.loads(speakers_path.read_text())

    speaker_stats = _calculate_speaker_stats(events, speakers)
    default_speaker = speaker_stats[0]["name"] if speaker_stats else "Speaker 1"

    transcript_lines = []
    for e in events:
        sp = e.get("speakers", [])
        speaker_name = (
            sp[0].get(
                "identity", sp[0].get("display_name", f"Speaker {sp[0].get('cluster_id', '?')}")
            )
            if sp
            else default_speaker
        )
        time_min = e.get("start_ms", 0) / 60000
        lang = e.get("language", "?")
        text = e.get("text", "")
        transcript_lines.append(f"[{time_min:.1f}m] [{lang.upper()}] {speaker_name}: {text}")

    transcript = "\n".join(transcript_lines)

    # Middle-truncation: keep first 40% + last 40% to preserve both
    # opening context and closing wrap-up (where action items live).
    if len(transcript) > max_chars:
        logger.warning(
            "Transcript truncated: %d chars → %d chars (middle-truncation)",
            len(transcript),
            max_chars,
        )
        head_size = int(max_chars * 0.4)
        tail_size = int(max_chars * 0.4)
        transcript = (
            transcript[:head_size]
            + "\n\n... (transcript middle section omitted for length) ...\n\n"
            + transcript[-tail_size:]
        )

    return events, transcript


# ── Summary prompt ────────────────────────────────────────────────────────

SUMMARY_SYSTEM_PROMPT = """\
You are a senior executive assistant who has sat in thousands of board meetings, \
strategy sessions, and cross-functional reviews. You produce meeting intelligence \
that executives actually read - not generic bullet points, but the kind of \
structured analysis that reveals what really happened, what was decided, and \
what needs to happen next.

You will receive a timestamped, speaker-attributed meeting transcript. Analyze it \
thoroughly and produce a JSON response with the following structure. Every field \
is required (use empty arrays/objects if nothing applies).

{
  "schema_version": 2,

  "executive_summary": "A rich 3-5 sentence overview that captures the meeting's \
purpose, key outcomes, and strategic significance. Not a list of topics - a \
narrative that an executive could read in 30 seconds and understand what happened.",

  "key_insights": [
    {
      "title": "Thematic title for this insight",
      "description": "Multi-paragraph analysis. Include specific examples, company \
names, account names, and proof points mentioned in the meeting. Provide context \
on why this matters and what the implications are. Each insight should be 2-4 \
paragraphs of substantive analysis, not a single sentence.",
      "speakers": ["Names of speakers who contributed to this insight"]
    }
  ],

  "action_items": [
    {
      "category": "A thematic category grouping related actions (e.g., 'Account \
Strategy', 'Internal Enablement', 'AI & Tooling', 'Headcount & Roles', \
'Governance & Process')",
      "task": "Detailed description of what needs to be done, with enough context \
that someone reading this weeks later would understand the action",
      "assignee": "Person name if explicitly assigned, or null",
      "due": "Date if mentioned, or null"
    }
  ],

  "named_entities": {
    "companies": ["Every company, organization, or system integrator mentioned"],
    "people": ["Every person mentioned by name"],
    "products": ["Every product, platform, technology, or tool mentioned"],
    "accounts": ["Every customer account or prospect mentioned"]
  },

  "decisions": ["Explicit decisions that were made during the meeting"],

  "questions": ["Unresolved or important questions that were raised but not answered"],

  "key_quotes": [
    {
      "text": "The exact or near-exact quote",
      "speaker": "Who said it",
      "context": "Brief context for why this quote matters"
    }
  ],

  "topics": [
    {
      "title": "Topic name",
      "description": "What was discussed under this topic",
      "timestamp_min": 0.0
    }
  ]
}

Rules:
- Extract EVERY named entity mentioned - companies, people, products, accounts. \
Do not omit any.
- Group action items by strategic theme, not chronologically. Each action item \
should have enough context to stand alone.
- Key insights should be substantive multi-paragraph analyses, not summaries. \
Include specific examples, numbers, and named entities from the transcript.
- For multilingual meetings, analyze content in all languages. Report in English.
- Only assign an action item to someone if they were explicitly asked or \
volunteered to do it.
- If no decisions, action items, or other fields exist, use empty arrays.
- Topics should be in chronological order with approximate timestamps.
- Respond ONLY with valid JSON, with no markdown, explanation, or preamble."""

SUMMARY_USER_PROMPT = """\
Meeting details:
- Duration: {duration_min:.1f} minutes
- Speakers: {num_speakers} ({speaker_names})
- Languages: {languages}
- Total segments: {num_segments}

Transcript (speaker-attributed, chronological):
{transcript}"""


# ── Summary generation ────────────────────────────────────────────────────


async def _call_vllm_summary(
    vllm_url: str,
    user_prompt: str,
    model: str | None = None,
    priority: int = -10,
    system_prompt: str | None = None,
    max_tokens: int = 8192,
    enable_thinking: bool = True,
    timeout: float = 180,
) -> tuple[dict | str | None, str | None, float, str]:
    """Low-level vLLM call for summary generation.

    Returns:
        (parsed_summary_or_raw_text, error_string, elapsed_ms, model_used)
    """
    async with httpx.AsyncClient(base_url=vllm_url, timeout=timeout) as client:
        if not model:
            # The served model id varies with the deployed checkpoint (FP8 vs
            # NVFP4), so detect it from the backend rather than guessing a
            # literal that 404s after a swap. If detection fails the backend is
            # not answering; return the error tuple the callers already handle.
            model = await resolve_served_model(vllm_url)
            if not model:
                return (
                    None,
                    "could not detect served summary model from /v1/models",
                    0.0,
                    "",
                )

        t0 = time.monotonic()
        # Authoritative GPU admission (A0c): summary generation is GPU work, so
        # it is gated like every other shared-backend call. Re-entrant no-op for
        # the legitimate holder (finalize/reprocess opened a coarse session); a
        # dev sidecar is refused while prod holds and preempted on a reservation.
        from meeting_scribe.runtime.gpu_admission import gpu_admission

        _summary_payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt or SUMMARY_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.3,
            "max_tokens": max_tokens,
            "chat_template_kwargs": {"enable_thinking": enable_thinking},
            "priority": priority,
        }
        try:
            resp = await gpu_admission().guarded_call(
                lambda: client.post("/v1/chat/completions", json=_summary_payload),
                label="summary",
            )
            resp.raise_for_status()
            _choice = resp.json()["choices"][0]
            raw = _choice["message"]["content"]
            _finish_reason = _choice.get("finish_reason")
        except Exception as e:
            elapsed_ms = (time.monotonic() - t0) * 1000
            # Some transport-level exceptions stringify to '' (e.g. a
            # `RemoteProtocolError` raised when vLLM closes the keep-alive
            # connection mid-stream), which makes the resulting
            # "LLM call failed:" log unactionable. Include the type name
            # plus repr, and - for HTTP status errors - the response
            # status + a body snippet, so the next failure tells us
            # which layer dropped the call.
            etype = type(e).__name__
            detail = repr(e)
            with contextlib.suppress(Exception):
                if isinstance(e, httpx.HTTPStatusError):
                    body = (e.response.text or "").strip()
                    detail = f"{detail} status={e.response.status_code} body={body[:200]!r}"
            msg = f"LLM call failed [{etype}]: {detail}"
            logger.warning("vLLM summary call failed: %s", msg)
            return None, msg, elapsed_ms, model

    elapsed_ms = (time.monotonic() - t0) * 1000

    # For chunk summaries (plain text), return raw text
    if system_prompt and system_prompt != SUMMARY_SYSTEM_PROMPT:
        return raw.strip(), None, elapsed_ms, model

    # For final summary, parse JSON
    summary = _parse_json_response(raw)
    if not summary:
        # The parse failure used to be opaque: we discarded the raw output, so
        # "Failed to parse summary JSON" gave no clue whether the model ran out
        # of tokens (truncated JSON), left an unclosed <think> block, or wrapped
        # the JSON in prose. Log the shape so the next failure is actionable.
        _open_think = raw.count("<think>") > raw.count("</think>")
        logger.warning(
            "Summary JSON parse failed: finish_reason=%s raw_len=%d open_think=%s head=%r tail=%r",
            _finish_reason,
            len(raw),
            _open_think,
            raw[:200],
            raw[-200:],
        )
        return None, "Failed to parse summary JSON", elapsed_ms, model

    return summary, None, elapsed_ms, model


def _build_user_prompt(
    events: list[dict],
    transcript: str,
    speakers: list[dict] | None = None,
) -> str:
    """Build the user prompt from events and transcript text."""
    speaker_stats = _calculate_speaker_stats(events, speakers or [])
    speaker_names = ", ".join(s["name"] for s in speaker_stats) if speaker_stats else "Unknown"

    duration_ms = max(e.get("end_ms", 0) for e in events) if events else 0
    languages = set(e.get("language", "unknown") for e in events)

    return SUMMARY_USER_PROMPT.format(
        duration_min=duration_ms / 60000,
        num_speakers=len(speaker_stats)
        or len(
            set(
                e.get("speakers", [{}])[0].get("cluster_id", 0) for e in events if e.get("speakers")
            )
        ),
        speaker_names=speaker_names,
        languages=", ".join(sorted(languages - {"unknown"})) or "auto-detected",
        num_segments=len(events),
        transcript=transcript,
    )


_CHUNK_SUMMARY_PROMPT = """\
Summarize this section of a meeting transcript concisely. Include:
- Key topics discussed
- Decisions made
- Action items mentioned
- Important quotes

Return a plain text summary, 200-400 words. No JSON."""


async def _summarize_chunks(
    events: list[dict],
    transcript: str,
    vllm_url: str,
    model: str | None,
    speakers: list[dict],
    priority: int,
) -> tuple[str, str | None]:
    """For large transcripts, split into chunks, summarize each, then merge.

    Returns (merged_transcript_for_final_summary, model_used).
    """
    # ~30K char chunks fit easily in context; split there.
    chunk_size = 30_000
    chunks = []
    lines = transcript.split("\n")
    current_chunk: list[str] = []
    current_len = 0
    for line in lines:
        if current_len + len(line) > chunk_size and current_chunk:
            chunks.append("\n".join(current_chunk))
            current_chunk = []
            current_len = 0
        current_chunk.append(line)
        current_len += len(line) + 1
    if current_chunk:
        chunks.append("\n".join(current_chunk))

    if len(chunks) <= 1:
        return transcript, None  # No chunking needed

    logger.info("Chunked summary: %d chunks of ~%dK chars each", len(chunks), chunk_size // 1000)

    # Summarize each chunk
    chunk_summaries = []
    for i, chunk in enumerate(chunks):
        logger.info("Summarizing chunk %d/%d (%d chars)", i + 1, len(chunks), len(chunk))
        result, error, _elapsed_ms, used_model = await _call_vllm_summary(
            vllm_url,
            f"Meeting transcript section {i + 1} of {len(chunks)}:\n\n{chunk}",
            model=model,
            priority=priority,
            system_prompt=_CHUNK_SUMMARY_PROMPT,
            max_tokens=1024,
            enable_thinking=False,
            timeout=60,
        )
        if error:
            chunk_summaries.append(f"[Section {i + 1} summary unavailable]\n{chunk[:500]}...")
            logger.warning("Chunk %d summary failed: %s", i + 1, error)
        else:
            # result is a dict from JSON parse - but we asked for plain text
            # The raw response is what we want
            chunk_summaries.append(
                f"=== Section {i + 1} ===\n{result if isinstance(result, str) else json.dumps(result)}"
            )
        model = used_model or model

    # Merge chunk summaries into a condensed transcript for the final summary
    merged = "\n\n".join(chunk_summaries)
    # Cap at 50K chars for the final summary prompt
    if len(merged) > 50_000:
        merged = merged[:25_000] + "\n\n... (sections omitted) ...\n\n" + merged[-25_000:]

    return merged, model


_GENERIC_SPEAKER_RE = re.compile(r"^\s*speaker\s+\d+\s*$", re.IGNORECASE)


def _summary_eval_hints(meeting_dir: Path) -> tuple[int | None, set[int] | None]:
    """Resolve optional meta-driven summary controls, each gated by an env flag.

    These are real meta.json-driven features (default off): a meeting-start
    boundary and an interpreter cluster to exclude. Returns (start_ms,
    drop_clusters). Both stay None unless the flag is set AND meta carries the
    value, so default behavior is unchanged.
    """
    start_ms: int | None = None
    drop_clusters: set[int] | None = None
    meta_path = meeting_dir / "meta.json"
    meta: dict = {}
    if meta_path.exists():
        with contextlib.suppress(json.JSONDecodeError):
            meta = json.loads(meta_path.read_text())
    if os.environ.get("SCRIBE_SUMMARY_USE_START_BOUNDARY") == "1":
        val = meta.get("meeting_start_ms")
        if isinstance(val, (int, float)):
            start_ms = int(val)
    if os.environ.get("SCRIBE_SUMMARY_INTERPRETER_MODE") == "1":
        cid = meta.get("interpreter_cluster_id")
        if isinstance(cid, int):
            drop_clusters = {cid}
    return start_ms, drop_clusters


def _strip_generic_speakers(summary: dict) -> None:
    """Remove generic 'Speaker N' labels the LLM mistook for named people (v4b)."""
    ents = summary.get("named_entities")
    if isinstance(ents, dict) and isinstance(ents.get("people"), list):
        ents["people"] = [p for p in ents["people"] if not _GENERIC_SPEAKER_RE.match(str(p))]


async def generate_summary(
    meeting_dir: Path,
    vllm_url: str = "",
    model: str | None = None,
    max_transcript_chars: int = _DEFAULT_MAX_TRANSCRIPT_CHARS,
    priority: int = -10,
) -> dict:
    """Generate an AI meeting summary from the transcript.

    For large transcripts (> 50K chars), uses chunked summarization:
    split into ~30K char chunks, summarize each, then generate the
    final structured summary from the chunk summaries.
    """
    start_ms, drop_clusters = _summary_eval_hints(meeting_dir)
    events, transcript = build_transcript_text(
        meeting_dir, max_transcript_chars, start_ms=start_ms, drop_clusters=drop_clusters
    )

    if not events:
        return {"error": "No transcript segments"}

    # Speaker stats
    speakers_path = meeting_dir / "detected_speakers.json"
    speakers: list[dict] = []
    if speakers_path.exists():
        with contextlib.suppress(json.JSONDecodeError):
            speakers = json.loads(speakers_path.read_text())

    # For large transcripts, chunk-summarize first to fit in context
    final_transcript = transcript
    if len(transcript) > 50_000:
        logger.info(
            "Large transcript (%d chars, %d events) - using chunked summarization",
            len(transcript),
            len(events),
        )
        final_transcript, chunk_model = await _summarize_chunks(
            events,
            transcript,
            vllm_url,
            model,
            speakers,
            priority,
        )
        if chunk_model:
            model = chunk_model

    user_prompt = _build_user_prompt(events, final_transcript, speakers)
    summary, error, elapsed_ms, model = await _call_vllm_summary(
        vllm_url,
        user_prompt,
        model=model,
        priority=priority,
        max_tokens=_FINAL_SUMMARY_MAX_TOKENS,
        timeout=_FINAL_SUMMARY_TIMEOUT_S,
    )

    if error:
        logger.error("Summary generation failed: %s", error)
        return {"error": error}

    logger.info("Summary generated in %.0fms (%d chars prompt)", elapsed_ms, len(user_prompt))

    # _call_vllm_summary returns (dict | str | None, ...); the error path
    # above has caught str + None cases, so summary is a dict from here.
    assert isinstance(summary, dict)

    summary["schema_version"] = 2

    # v4b: drop generic "Speaker N" the LLM may have listed as named people.
    # On by default after the eval-suite confirmed it removes only LLM artifacts
    # (12 -> 0 generic names on the town hall, no real names touched); set
    # SCRIBE_SUMMARY_STRIP_GENERIC_SPEAKERS=0 to keep the raw model output.
    if os.environ.get("SCRIBE_SUMMARY_STRIP_GENERIC_SPEAKERS", "1") != "0":
        _strip_generic_speakers(summary)

    speaker_stats = _calculate_speaker_stats(events, speakers)
    duration_ms = max(e.get("end_ms", 0) for e in events) if events else 0
    languages = set(e.get("language", "unknown") for e in events)
    summary["speaker_stats"] = speaker_stats
    summary["metadata"] = {
        "meeting_id": meeting_dir.name,
        "duration_min": round(duration_ms / 60000, 1),
        "num_segments": len(events),
        "num_speakers": len(speaker_stats),
        "languages": sorted(languages - {"unknown"}),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "generation_ms": round(elapsed_ms),
        "model": model,
    }

    # Professionalism redaction: the summary is user-facing output, so redact
    # every string in it before it is persisted (and thus before it is served
    # or exported).
    from meeting_scribe import content_filter

    summary = content_filter.redact_json(summary)

    summary_path = meeting_dir / "summary.json"
    summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n")
    logger.info("Summary saved: %s", summary_path)

    return summary


async def generate_draft_summary(
    meeting_dir: Path,
    vllm_url: str = "",
    model: str | None = None,
    max_transcript_chars: int = _DEFAULT_MAX_TRANSCRIPT_CHARS,
) -> tuple[dict | None, int]:
    """Generate a draft summary during live recording (medium priority).

    Uses priority -5 - just above translation's -10. Translation still
    preempts under contention so real-time UX is untouched, but TTS /
    furigana no longer block draft generation entirely. Bumped from +5
    in A2 step 3 after meeting `3db4286e-...` showed the previous
    priority left the draft far behind the actual transcript at stop
    time (531 / 1565 events).

    The draft is NOT saved to disk - the caller caches it in memory
    and decides whether to promote it at stop time.

    Returns:
        (summary_dict_or_None, event_count)
    """
    events, transcript = build_transcript_text(meeting_dir, max_transcript_chars)
    if not events:
        return None, 0

    user_prompt = _build_user_prompt(events, transcript)
    summary, error, elapsed_ms, model = await _call_vllm_summary(
        vllm_url,
        user_prompt,
        model=model,
        priority=-5,
        max_tokens=_FINAL_SUMMARY_MAX_TOKENS,
        timeout=_FINAL_SUMMARY_TIMEOUT_S,
    )

    if error:
        logger.warning("Draft summary failed (non-fatal): %s", error)
        return None, len(events)

    logger.info(
        "Draft summary generated in %.0fms (%d events, %d chars prompt)",
        elapsed_ms,
        len(events),
        len(user_prompt),
    )

    # Error path above handled the str/None cases; summary is dict here.
    assert isinstance(summary, dict)

    # Minimal metadata drives cache-hit decisions at stop time.
    summary["schema_version"] = 2
    speaker_stats = _calculate_speaker_stats(events, [])
    duration_ms = max(e.get("end_ms", 0) for e in events) if events else 0
    languages = set(e.get("language", "unknown") for e in events)
    summary["speaker_stats"] = speaker_stats
    summary["metadata"] = {
        "meeting_id": meeting_dir.name,
        "duration_min": round(duration_ms / 60000, 1),
        "num_segments": len(events),
        "num_speakers": len(speaker_stats),
        "languages": sorted(languages - {"unknown"}),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "generation_ms": round(elapsed_ms),
        "model": model,
        "is_draft": True,
    }

    return summary, len(events)


# ── Helpers ───────────────────────────────────────────────────────────────


def _calculate_speaker_stats(events: list[dict], speakers: list[dict]) -> list[dict]:
    """Calculate per-speaker statistics from transcript events."""
    stats: dict[str, dict] = {}

    for e in events:
        sp = e.get("speakers", [])
        if not sp:
            continue
        s = sp[0]
        cluster_id = s.get("cluster_id", 0)
        name = s.get("identity") or s.get("display_name") or f"Speaker {cluster_id}"

        if name not in stats:
            stats[name] = {"name": name, "cluster_id": cluster_id, "segments": 0, "speaking_ms": 0}

        stats[name]["segments"] += 1
        duration = e.get("end_ms", 0) - e.get("start_ms", 0)
        stats[name]["speaking_ms"] += max(0, duration)

    # Calculate percentages
    total_ms = sum(s["speaking_ms"] for s in stats.values())
    result = []
    for s in sorted(stats.values(), key=lambda x: -x["speaking_ms"]):
        result.append(
            {
                "name": s["name"],
                "segments": s["segments"],
                "speaking_seconds": round(s["speaking_ms"] / 1000),
                "pct": round(s["speaking_ms"] / total_ms * 100, 1) if total_ms > 0 else 0,
            }
        )

    return result


def _parse_json_response(raw: str) -> dict | None:
    """Extract JSON from LLM response, handling thinking tags, markdown code blocks."""
    raw = raw.strip()

    # Strip Qwen3.6 thinking tags
    import re

    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL).strip()
    # Also strip "Thinking Process:" preambles
    if "Thinking Process:" in raw:
        idx = raw.rfind("}")
        if idx >= 0:
            json_start = raw.find("{")
            if json_start >= 0:
                raw = raw[json_start:]

    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass

    if "```" in raw:
        start = raw.find("```json")
        if start >= 0:
            start = raw.find("\n", start) + 1
        else:
            start = raw.find("```") + 3
            start = raw.find("\n", start) + 1
        end = raw.rfind("```")
        if start > 0 and end > start:
            try:
                return json.loads(raw[start:end])
            except json.JSONDecodeError:
                pass

    first_brace = raw.find("{")
    last_brace = raw.rfind("}")
    if first_brace >= 0 and last_brace > first_brace:
        try:
            return json.loads(raw[first_brace : last_brace + 1])
        except json.JSONDecodeError:
            pass

    # Last resort: salvage a summary truncated at the model's token cap
    # (finish_reason=length). The JSON is well-formed up to the cut point, so
    # trim back to the last complete element and close the open containers. A
    # partial summary (missing the tail topics/quotes) still beats losing the
    # whole thing.
    if first_brace >= 0:
        repaired = _close_truncated_json(raw[first_brace:])
        if repaired is not None:
            with contextlib.suppress(json.JSONDecodeError):
                return json.loads(repaired)

    return None


def _close_truncated_json(s: str) -> str | None:
    """Best-effort repair of JSON cut off mid-output.

    Walks the text tracking string state and the open ``{``/``[`` stack,
    remembering the last position where the value sequence was complete (just
    before a comma, or just after a closing bracket). Trims to that point and
    appends the matching closers. Returns None when there is no safe cut point
    (nothing complete to keep)."""
    in_str = False
    esc = False
    cut: int | None = None
    for i, ch in enumerate(s):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "}]":
            cut = i + 1  # everything through this close is complete
        elif ch == ",":
            cut = i  # drop the comma; entries before it are complete

    if cut is None:
        return None

    prefix = s[:cut]
    # Re-derive the open-container stack over the kept prefix so the closers
    # match, regardless of how deep the cut landed.
    stack: list[str] = []
    in_str = False
    esc = False
    for ch in prefix:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append(ch)
        elif ch in "}]" and stack:
            stack.pop()

    if not stack:
        return prefix
    closers = "".join("}" if b == "{" else "]" for b in reversed(stack))
    return prefix.rstrip().rstrip(",") + closers
