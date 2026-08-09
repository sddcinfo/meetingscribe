"""ASR / translate seam for reprocess - DELIBERATELY NOT shared with the live path.

``_transcribe_chunk`` and ``_translate_event`` (plus the ``_encode_wav``
helper and ``SAMPLE_RATE``) live here, split out of ``reprocess.py`` to keep
that module under the file-size ceiling. They look like duplicates of
``backends.asr_vllm`` and ``backends.translate_vllm`` but they are not
unifiable. The two paths solve different problems:

* **Live ASR** (``backends/asr_vllm.py``) is stateful and incremental.
  It buffers ~3.5 s of audio between ASR calls, builds a system prompt
  naming the meeting's expected languages (kills Germanic->English bias
  on the live buffer length), and runs at vLLM ``priority=-20`` so it
  preempts every other request on the box. It also tracks
  ``segment_id`` / ``revision`` for partial-result updates and drops
  out-of-pair-language segments aggressively because the user hears the
  TTS within ~600 ms.

* **Reprocess ASR** (``_transcribe_chunk``) is stateless and one-shot.
  Chunks are diarize-window-sized (4 s), strictly larger than the live
  buffers, and **the language-naming system prompt regresses
  segment counts by 56 %** on those chunks (caught by ``meeting-scribe
  versions diff`` after run #2 against e5b376b2). So reprocess deliberately
  does NOT send the prompt, keeps temperature unconstrained, and runs
  at default priority (live ASR/TTS/translate at -20 / -10 always
  preempt it, so a meeting in progress is never delayed).

* **Live translate** uses ``translation.queue.TranslationQueue`` +
  ``backends.translate_vllm.TranslateVllmBackend``: bounded queue with
  per-segment cancellation, multi-worker concurrency, dedup against the
  cache, and a per-replica retry/quarantine policy. Reprocess does not
  need any of that (there are no users waiting and segments arrive in
  one batch), so ``_translate_event`` is a thin one-shot HTTP wrapper.

Pulling these into a shared seam was tried and rejected: the live path's
state-keeping and SLA discipline drag every shared call site into
ceremony reprocess does not need, and the prompt difference would have to
be an else-branch on a parameter that is always set to the opposite
value in the two callers, i.e. zero shared logic, just a different name
for two different things. The shared parts that DO unify cleanly already
live in ``meeting_scribe.pipeline.{diarize,quality,speaker_attach}``.
"""

from __future__ import annotations

import base64
import io
import logging
import uuid
import wave
from typing import Any

import httpx
import numpy as np

logger = logging.getLogger(__name__)

SAMPLE_RATE = 16000


def _encode_wav(pcm_chunk: bytes) -> str:
    """Encode s16le PCM bytes to base64 WAV."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm_chunk)
    return base64.b64encode(buf.getvalue()).decode()


async def _transcribe_chunk(
    client: httpx.AsyncClient,
    asr_url: str,
    asr_model: str,
    chunk: bytes,
    start_ms: int,
    end_ms: int,
    language_pair: list[str] | tuple[str, ...] | None = None,
    *,
    temperature: float = 0.01,
    seed: int | None = None,
    dell_active: bool = False,
) -> dict | None:
    """Transcribe a single audio chunk. Returns event dict or None.

    ``language_pair`` enables the lingua post-correction (same as the
    live ASR path). Accepts 1 or 2 codes. Without it, Qwen3-ASR's
    English bias on Germanic speech (Dutch/German/etc.) goes
    uncorrected.
    """
    import os

    from meeting_scribe.asr_request import pick_language_hint, transcribe_audio_chunk
    from meeting_scribe.backends.asr_filters import _is_hallucination

    audio = np.frombuffer(chunk, dtype=np.int16).astype(np.float32) / 32768.0
    if float(np.sqrt(np.mean(audio**2))) < 0.005:
        return None  # Silence

    wav_b64 = _encode_wav(chunk)

    # NOTE: Tried adding a system prompt naming the meeting languages here
    # (matching the live ASR backend) and it caused a 56% segment-count
    # regression on the e5b376b2 dataset. The diarize-window-sized chunks
    # used in reprocess are shorter and noisier than the live backend's
    # 3.5s buffered ones - Qwen3-ASR with the prompt rejects more of
    # them. Caught by `meeting-scribe versions diff` after run #2.
    # The lingua post-correction below remains since it's free (~0.6ms)
    # and per-segment, so it works even without the prompt.
    #
    # Transport selection honors the SCRIBE_ASR_TRANSPORT env var so a
    # reprocess can be A/B'd between chat-completions and
    # /v1/audio/transcriptions for Phase 2 of the upgrade plan.
    transport = os.environ.get("SCRIBE_ASR_TRANSPORT", "chat")
    if transport not in ("chat", "transcriptions"):
        transport = "chat"
    # Reprocess runs chunks in parallel (no sequential rolling history
    # to consult), so we pass an empty history. `pick_language_hint`
    # then degrades to "monolingual pinning only" - a 1-language pair
    # gets pinned, bilingual gets None (auto-detect). That's the right
    # behavior here: we can't replicate the live backend's per-segment
    # rolling-history bias without serializing chunks, which would cost
    # 10x reprocess wall time.
    language_hint = None
    if transport == "transcriptions":
        language_hint = pick_language_hint([], language_pair)
    try:
        text, detected_lang = await transcribe_audio_chunk(
            client=client,
            asr_url=asr_url,
            model=asr_model,
            audio_b64=wav_b64,
            transport=transport,  # type: ignore[arg-type]
            language=language_hint,
            max_tokens=500,
            temperature=temperature,
            seed=seed,
        )
    except Exception as e:
        logger.debug("ASR chunk at %dms failed: %s", start_ms, e)
        return None

    if not text or len(text) < 2 or _is_hallucination(text):
        return None

    # Second-opinion the language tag against lingua, constrained to the
    # meeting's pair. Same correction step the live ASR backend runs.
    if language_pair:
        try:
            from meeting_scribe.language_correction import correct_segment_language

            detected_lang = correct_segment_language(text, detected_lang, language_pair)
        except Exception:
            logger.debug("lingua correction failed in reprocess", exc_info=True)

    # Opt-in Dell mishear correction, mirroring the live ASR backend so a
    # reprocess (and the eval-suite) sees the same canonical spellings.
    if dell_active and text:
        from meeting_scribe import dell_corrections

        text = dell_corrections.correct_text(text, active=True)

    return {
        "segment_id": str(uuid.uuid4()),
        "revision": 0,
        "is_final": True,
        "start_ms": start_ms,
        "end_ms": end_ms,
        "language": detected_lang,
        "text": text,
        "speakers": [],
        "translation": None,
    }


async def _translate_event(
    client: httpx.AsyncClient,
    translate_url: str,
    trans_model: str,
    event: dict,
    language_pair: list[str] | tuple[str, ...],
    *,
    temperature: float = 0.1,
    seed: int | None = None,
    furigana_backend: Any = None,
) -> None:
    """Translate a single event in-place. No-op for monolingual meetings
    (``get_translation_target`` returns ``None``).

    When ``furigana_backend`` is supplied and the target is Japanese, the
    translated text is ruby-annotated so reprocessed JA translations carry
    ``furigana_html`` exactly like the live path."""
    from meeting_scribe.languages import get_translation_prompt, get_translation_target

    target = get_translation_target(event["language"], language_pair)
    if not target:
        return

    prompt = get_translation_prompt(event["language"], target)
    body: dict = {
        "model": trans_model,
        "messages": [
            {"role": "system", "content": prompt},
            {"role": "user", "content": event["text"]},
        ],
        "max_tokens": 200,
        "temperature": temperature,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    if seed is not None:
        body["seed"] = seed
    try:
        resp = await client.post(
            f"{translate_url}/v1/chat/completions",
            json=body,
        )
        resp.raise_for_status()
        raw = resp.json()["choices"][0]["message"]["content"].strip()
        if "</think>" in raw:
            raw = raw.split("</think>")[-1].strip()
        # Reprocess translates via direct HTTP, bypassing the translate backend's
        # redaction, so apply the professionalism filter here too. furigana below
        # is generated from the redacted text, so it stays clean as well.
        from meeting_scribe import content_filter

        raw = content_filter.redact_text(raw)
        event["translation"] = {"status": "done", "text": raw, "target_language": target}
        if furigana_backend is not None:
            html = await furigana_backend.annotate_for_target(raw, target)
            if html:
                event["translation"]["furigana_html"] = html
    except Exception as e:
        logger.debug("Translation failed for %s: %s", event["segment_id"], e)
