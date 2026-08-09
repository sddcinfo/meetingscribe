"""vLLM translation backend - multi-language translation via OpenAI-compat API.

Uses vLLM's OpenAI-compatible chat endpoint for high-quality translation.
Supports any language pair from the language registry.
Leverages vLLM's continuous batching for concurrent translation requests.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from pathlib import Path

import httpx

from meeting_scribe.backends.asr_filters import _looks_like_romaji_japanese
from meeting_scribe.backends.base import TranslateBackend
from meeting_scribe.endpoints import resolve_translate_url
from meeting_scribe.languages import get_translation_prompt, normalize_language
from meeting_scribe.runtime import state

logger = logging.getLogger(__name__)


class SourceLanguageMismatch(Exception):
    """Raised when the text submitted for translation does not match its
    declared ``source_language`` in a way the translator cannot recover
    from (e.g. romaji-of-Japanese tagged as ``en``, or Korean Hangul
    tagged as ``en``/``ja``).

    The translation queue catches this, marks the segment FAILED with a
    structured ``reason`` starting with ``source_language_mismatch:``,
    and does NOT retry - the failure is permanent for this revision of
    the text.

    Carries the rejection reason (``romaji_as_en:run=5`` etc.) and a
    short text preview so log lines and journal rows are self-describing.
    """

    def __init__(self, reason: str, *, declared: str, text: str) -> None:
        self.reason = reason
        self.declared_source = declared
        self.text_preview = text
        super().__init__(f"source_language_mismatch:{reason} (declared={declared!r})")


def _classify_source_mismatch(text: str, source_language: str) -> str | None:
    """Return a structured rejection reason if ``text`` is clearly not in
    ``source_language``, else None. Narrow by design - only fires on the
    four high-confidence patterns called out in the plan; mixed code-
    switched content (English with embedded Japanese names, or Japanese
    with embedded Latin acronyms) passes untouched."""
    # Strip BCP-47 region suffix (``en-US`` → ``en``, ``ja-JP`` → ``ja``)
    # before normalisation - the language registry only knows 2-letter
    # codes, so without this ``en-US`` falls through to ``"unknown"`` and
    # no pattern matches.
    primary = (source_language or "").split("-", 1)[0]
    src = normalize_language(primary)

    # Pattern 1 - romaji-Japanese tagged as English. Shares the same
    # classifier the ASR boundary uses, so anything that should have been
    # dropped at ASR (but slipped through, or came in via a pre-W1 path)
    # is caught here as defence in depth.
    if src == "en":
        matched, why = _looks_like_romaji_japanese(text)
        if matched:
            return f"romaji_as_en:{why}"

    # Pattern 2 - substantial Hangul content in either side of the pair.
    # Sum Hangul chars across the segment instead of requiring one
    # contiguous run; the motivating leak has 6 short Hangul runs split
    # by spaces and kana.
    if src in {"en", "ja"}:
        hangul_total = len(re.findall(r"[가-힯]", text))
        if hangul_total >= 4:
            return f"hangul_total={hangul_total}"

    # Pattern 3 - EN-tagged text with zero Latin letters and ≥4 kana/CJK
    # characters. No plausible English content; ASR was wrong about the
    # language. Excludes empty/short strings via the >=4 floor.
    if src == "en" and not re.search(r"[A-Za-z]", text):
        cjk_kana = len(re.findall(r"[぀-ヿ㐀-鿿]", text))
        if cjk_kana >= 4:
            return f"no_latin_in_en:cjk_kana={cjk_kana}"

    # Pattern 4 - JA-tagged text that's pure Latin (zero kana/CJK) AND
    # the romaji classifier fires on it. Inverse of pattern 1. Three-
    # token floor matches the romaji classifier's own threshold.
    if src == "ja" and not re.search(r"[぀-ヿ㐀-鿿]", text):
        tokens = re.findall(r"[A-Za-z]+", text)
        if len(tokens) >= 3:
            matched, why = _looks_like_romaji_japanese(text)
            if matched:
                return f"romaji_as_ja:{why}"

    return None


def build_payload(
    model: str | None,
    system: str,
    text: str,
    *,
    temperature: float = 0.3,
    max_tokens: int = 256,
    priority: int | None = None,
    seed: int | None = None,
) -> dict:
    """Build the exact ``/v1/chat/completions`` request body the live
    translate path sends. Pulled out of ``VllmTranslateBackend.translate``
    as a pure function so benchmark/replay tooling can reuse it byte-
    for-byte instead of hand-rolling a payload that can silently drift
    from production (see benchmarks/translation_benchmark.py --prod-payload
    and benchmarks/replay_translate.py).

    ``seed`` is never sent by the live path itself (stays ``None`` there,
    so the returned dict omits the key entirely, matching prior
    behavior byte-for-byte) - benchmarking tools pass a fixed value for
    reproducible repeated runs.

    LATENCY SLO: ``chat_template_kwargs.enable_thinking`` MUST stay
    False. Reasoning-mode responses add 3-5s per utterance; the live
    path has to keep pace with speaker audio (new utterance every
    ~400-600 ms). Reasoning is allowed on post-process paths (slide
    translation, summaries) - the live and post-process paths are
    split by latency budget. Any change here must be matched by a
    corresponding test update in tests/test_translate_vllm_latency_slo.py.

    ``priority`` - ordering on the shared vLLM coder (lower = higher
    priority under --scheduling-policy=priority):
    -10 live translation (default when priority is None)
    0 failed-segment replay (yields to live segments but still
      beats coding/review)
    10 background coding workload
    20 background review workload
    Live translation is highest so real-time meeting audio preempts any
    coding or review workload on the GPU; a replay supervisor passes a
    higher number so its catch-up traffic never starves the live path.
    """
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": text},
        ],
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
        "chat_template_kwargs": {"enable_thinking": False},
        "priority": priority if priority is not None else -10,
    }
    if seed is not None:
        payload["seed"] = seed
    return payload


# Shared JSONL log read by the autosre TUI Recent Requests panel.
# Same schema as anthropic_proxy's proxy-requests.jsonl.
_TRANS_LOG_PATH = Path.home() / ".local" / "share" / "autosre" / "scribe-translations.jsonl"


_TRANSLATE_LOG_SCHEMA_VERSION = 1


def _fingerprint_prior_context(
    prior_context: list[tuple[str, str]] | None,
) -> str:
    """Deterministic short hash of a ``prior_context`` list for cache keying.

    JSON-encodes the list as ``[[source, target], ...]`` with
    ``ensure_ascii=True`` so every byte that could collide (newline,
    backslash, quote, any non-ASCII) is escaped to ``\\uXXXX``.  That
    makes the serialisation lossless - two distinct context lists
    cannot ever serialise to the same bytes - and byte-identical
    across locales.  The resulting hash is truncated to 16 hex chars
    which is plenty of namespace for per-meeting LRU entries.

    Returns an empty string for ``None`` / empty context so the cache
    key reduces to the pre-B3 shape and existing short-phrase entries
    still hit.
    """
    if not prior_context:
        return ""
    payload = json.dumps(
        [[s, t] for s, t in prior_context],
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode("ascii")
    return hashlib.blake2b(payload, digest_size=8).hexdigest()


def _log_translation(
    model: str,
    source_lang: str,
    target_lang: str,
    text: str,
    translated: str,
    elapsed_ms: float,
    input_tokens: int = 0,
    output_tokens: int = 0,
    *,
    kind: str = "translate",
    source: str = "live",
    meeting_id: str = "",
) -> None:
    """Fire-and-forget JSONL logger. Never raises.

    ``kind`` - always ``"translate"`` from this path; reserved for future
    row types that may share the file.  ``source`` tags the caller
    (always ``"live"`` since the refinement worker was removed; the
    field stays so historical JSONL rows still parse).  ``meeting_id``
    is the active meeting UUID -
    empty string when no meeting is bound (e.g. warmup calls).  All three
    are required by ``translate_stats.py`` for strict filtering so any
    future row that lacks them will be rejected as malformed rather than
    silently polluting the aggregation.

    Privacy Mode: this row carries source/translated text prefixes keyed by
    meeting_id and lives outside the meeting tree (under ~/.local/share), so
    it is skipped entirely for ephemeral meetings.
    """
    from meeting_scribe.runtime.ephemeral import is_ephemeral

    if is_ephemeral(meeting_id):
        return
    try:
        _TRANS_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        entry = json.dumps(
            {
                "ts": time.time(),
                "schema_version": _TRANSLATE_LOG_SCHEMA_VERSION,
                "kind": kind,
                "source": source,
                "meeting_id": meeting_id,
                "model": model,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "elapsed_ms": round(elapsed_ms, 1),
                "tps": round(output_tokens / (elapsed_ms / 1000), 1)
                if elapsed_ms > 0 and output_tokens > 0
                else 0,
                "max_tokens": 256,
                "stream": False,
                "tools": 0,
                "thinking": False,
                "messages": 2,
                "prompt_prefix": f"[{source_lang}→{target_lang}] {text[:80]}",
                "response_prefix": translated[:200],
            }
        )
        with _TRANS_LOG_PATH.open("a") as f:
            f.write(entry + "\n")
    except Exception:
        pass  # Never let logging break translation


class VllmTranslateBackend(TranslateBackend):
    """Translation via vLLM OpenAI-compatible chat endpoint.

    Works with any LLM served by vLLM. For best JA↔EN results, use
    a multilingual model like qwen3.6 or nemotron.

    The vLLM server handles batching - multiple concurrent translate()
    calls are batched automatically for maximum throughput.
    """

    def __init__(
        self,
        base_url: str = "",
        model: str | None = None,
        timeout: float = 30.0,
        temperature: float = 0.3,
        max_tokens: int = 256,
        log_translations: bool = True,
    ) -> None:
        # ``_static_base_url`` is the value from ServerConfig at startup.
        # It's the fallback when the hot-reload ``translate_url`` knob is
        # unset. ``_base_url`` tracks the currently-active URL for the
        # model auto-detect cache - see ``_resolve_base_url`` for the
        # per-request read that drives the runtime-config rollback knob.
        self._static_base_url = base_url.rstrip("/")
        self._base_url = self._static_base_url
        self._model = model  # None = auto-detect from vLLM
        self._timeout = timeout
        self._temperature = temperature
        self._max_tokens = max_tokens
        # When False, suppress the shared autosre JSONL sink. Benchmarks that
        # translate gold reference text (e.g. gemini-xref) set this so verbatim
        # source/translation prefixes never leak to ~/.local/share/autosre.
        self._log_translations = log_translations
        self._client: httpx.AsyncClient | None = None

        # LRU over (source_lang, target_lang, normalized_text) → translation.
        # Real meetings are full of repeated short phrases ("はい", "そうそう",
        # "OK", "I see") - caching the last N saves ~15-20 % of translate
        # calls in the sample we measured. OrderedDict is cheap enough.
        from collections import OrderedDict

        # Key is (source_lang, target_lang, normalized_text, ctx_hash).
        # ctx_hash keeps an utterance with a different rolling history
        # from aliasing to the same cache slot.
        self._cache: OrderedDict[tuple[str, str, str, str], str] = OrderedDict()
        self._cache_max = 256
        self._cache_hits = 0
        self._cache_misses = 0

    async def _detect_model(self) -> str | None:
        """Query ``GET /v1/models`` and return the first served model id.

        Shared by ``start()`` (initial detect), ``_resolve_base_url()``
        (hot-reload URL switch) and the 404 self-heal retry in
        ``translate()`` (served checkpoint swapped at a stable URL).
        Raises ``httpx.HTTPError`` on a connection/status failure so each
        caller decides how to react - ``start()`` treats that as fatal,
        the other two treat it as "try again next time".  Returns
        ``None`` (not an exception) when the server answers but reports
        zero served models.
        """
        resp = await self._client.get(f"{self._base_url}/v1/models")  # type: ignore[union-attr]
        resp.raise_for_status()
        models = resp.json().get("data", [])
        if not models:
            return None
        model_id = models[0]["id"]
        logger.info("vLLM auto-detected model: %s", model_id)
        return model_id

    async def start(self) -> None:
        """Initialize HTTP client and verify vLLM is reachable."""
        self._client = httpx.AsyncClient(timeout=self._timeout)

        # Auto-detect model if not specified
        if not self._model:
            try:
                detected = await self._detect_model()
            except httpx.HTTPError as e:
                raise RuntimeError(f"Cannot connect to vLLM at {self._base_url}: {e}") from e
            if detected is None:
                raise RuntimeError("No models available on vLLM server")
            self._model = detected

        # Health check
        try:
            await self._client.get(f"{self._base_url}/health")
            logger.info("vLLM connected: %s (model=%s)", self._base_url, self._model)
        except httpx.HTTPError:
            logger.warning("vLLM health check failed (may still work)")

    async def stop(self) -> None:
        """Close HTTP client."""
        if self._client:
            await self._client.aclose()
            self._client = None

    async def _resolve_base_url(self) -> str:
        """Return the live base URL, re-detecting the model if the hot-
        reload knob switched endpoints since the last request.

        This is the per-request read that the runtime-config rollback
        procedure depends on: ``meeting-scribe config set translate_url
        ...`` + SIGHUP flips the runtime-config value, and the next
        translate() call picks it up here.  A URL change invalidates
        the cached ``self._model`` because a different endpoint likely
        serves a different model.
        """
        current = resolve_translate_url(self._static_base_url).rstrip("/")
        if current != self._base_url:
            logger.info(
                "translate backend URL changed: %s → %s (re-detecting model)",
                self._base_url,
                current,
            )
            self._base_url = current
            self._model = None
        if self._model is None and self._client is not None:
            try:
                detected = await self._detect_model()
            except httpx.HTTPError:
                logger.warning(
                    "Model auto-detect failed against %s; keeping previous id=%s",
                    self._base_url,
                    self._model,
                )
            else:
                if detected is not None:
                    self._model = detected
        return self._base_url

    async def _post_chat_completion(self, payload: dict) -> httpx.Response:
        """POST ``/v1/chat/completions``, self-healing once on a stale model id.

        A 404 here almost always means the served checkpoint changed at the
        same URL (an ops swap of the vLLM instance, e.g. NVFP4 -> FP8) since
        the last ``/v1/models`` detect - ``self._model`` still names a
        checkpoint the server no longer has loaded, and every request fails
        until the whole server restarts. Clear the cached id, re-detect, and
        retry exactly once with the fresh id before giving up; that keeps
        translation working across a live model swap instead of staying
        down until someone bounces the process. A second 404 (or a failed
        re-detect) is a real error and is left to the caller.
        """
        from meeting_scribe.runtime.gpu_admission import gpu_admission

        try:
            resp = await gpu_admission().guarded_call(
                lambda: self._client.post(  # type: ignore[union-attr]
                    f"{self._base_url}/v1/chat/completions",
                    json=payload,
                ),
                label="translate",
            )
            resp.raise_for_status()
            return resp
        except httpx.HTTPStatusError as e:
            if e.response.status_code != 404:
                raise
            self._model = None
            try:
                detected = await self._detect_model()
            except httpx.HTTPError:
                detected = None
            if detected is None:
                raise
            self._model = detected
            logger.info(
                "translate 404: served model changed, re-detected id=%s and retried",
                detected,
            )
            payload["model"] = detected

        resp = await gpu_admission().guarded_call(
            lambda: self._client.post(  # type: ignore[union-attr]
                f"{self._base_url}/v1/chat/completions",
                json=payload,
            ),
            label="translate",
        )
        resp.raise_for_status()
        return resp

    async def translate(
        self,
        text: str,
        source_language: str,
        target_language: str,
        prior_context: list[tuple[str, str]] | None = None,
        meeting_id: str | None = None,
        priority: int | None = None,
    ) -> str:
        """Translate text via vLLM chat completion.

        Uses the OpenAI-compatible /v1/chat/completions endpoint.
        vLLM's continuous batching handles concurrent requests efficiently.

        ``prior_context`` - when a non-empty list is passed, each tuple
        ``(source, translation)`` is folded into the system prompt as
        rolling meeting context by :func:`get_translation_prompt`.  The
        live path leaves this as ``None`` by default to honour the
        latency SLO; opt in by setting
        ``live_translate_context_window_ja_en`` > 0, which routes the
        live history's tail through here for JA→EN translations.

        ``meeting_id`` - optional meeting UUID that the caller (usually
        ``TranslationQueue``) supplies so the JSONL log row can be
        attributed to the correct meeting.  Left ``None`` for callers
        outside of an active meeting (startup warmup, ad-hoc tests).
        """
        if self._client is None:
            msg = "vLLM client not initialized"
            raise RuntimeError(msg)

        # Side-effect: updates self._base_url and re-detects self._model
        # if the hot-reload translate_url knob switched endpoints.
        await self._resolve_base_url()

        # Source-language sanity. Catches the cases W1's ASR guard misses
        # (or cases coming from pre-W1 journal rows being reprocessed):
        # romaji-as-en, Hangul-as-(en|ja), zero-Latin-as-en, pure-Latin-
        # as-ja. Mixed code-switched content (English with one embedded
        # Japanese name, or Japanese with one English acronym) passes.
        _mismatch = _classify_source_mismatch(text, source_language)
        if _mismatch:
            raise SourceLanguageMismatch(
                _mismatch, declared=source_language, text=(text or "")[:80]
            )

        # LRU fast-path: exact repeat of an already-translated phrase
        # skips the vLLM call entirely. Normalize by trimming +
        # collapsing inner whitespace so "はい 。" and "はい。" share a
        # cache slot.
        #
        # Context-aware cache key. The key includes a fingerprint of
        # ``prior_context`` so a repeated utterance with the same
        # surrounding history still hits the cache, but a repeated
        # utterance with a *different* history is treated as a
        # different lookup. The fingerprint uses JSON serialization
        # (``ensure_ascii=True``) before the hash so delimiter
        # characters in the utterance can never alias two distinct
        # histories to the same bytes. When ``prior_context`` is
        # ``None`` the hash slot is empty.
        normalized_text = " ".join((text or "").strip().split())
        ctx_hash = _fingerprint_prior_context(prior_context)
        cache_key = (source_language, target_language, normalized_text, ctx_hash)
        if normalized_text:
            cached = self._cache.get(cache_key)
            if cached is not None:
                self._cache.move_to_end(cache_key)
                self._cache_hits += 1
                return cached
            self._cache_misses += 1
        else:
            cache_key = None  # type: ignore[assignment]

        system = get_translation_prompt(
            source_language, target_language, prior_context=prior_context
        )

        t0 = time.monotonic()

        # See build_payload's docstring for the LATENCY SLO / priority
        # invariants this call site depends on.
        _payload = build_payload(
            self._model,
            system,
            text,
            temperature=self._temperature,
            max_tokens=self._max_tokens,
            priority=priority,
        )

        # Authoritative GPU admission (A0c): every translate caller is gated
        # here, so no path can drive the shared backend while a higher-priority
        # instance holds the lease. For the legitimate holder (prod recording /
        # finalize / reprocess / replay already opened a coarse session) this is
        # a re-entrant no-op and adds no latency: guarded_call returns the
        # instant the request completes. A dev sidecar is refused (prod busy)
        # or preempted mid-call (prod reserved), aborting the in-flight request.
        # ``_post_chat_completion`` also self-heals a stale cached model id
        # on a 404 (served checkpoint swapped at the same URL) with one
        # bounded retry - see its docstring.
        try:
            resp = await self._post_chat_completion(_payload)
            # W5: backend RTT histogram. Sampled only on successful
            # requests so failures don't pollute the percentile.
            try:
                state.metrics.translate_request_rtt_ms.append((time.monotonic() - t0) * 1000)
            except AttributeError:
                pass  # state.metrics not yet initialised at warmup time
            data = resp.json()
            translated = data["choices"][0]["message"]["content"].strip()

            # Professionalism redaction (defense-in-depth): redact before the
            # LRU cache stores it and before the value is logged/returned, so a
            # repeated phrase keeps serving the clean form. The single output
            # boundary in content_filter still sanitizes every other exit.
            from meeting_scribe import content_filter

            translated = content_filter.redact_text(translated)

            elapsed_ms = (time.monotonic() - t0) * 1000
            usage = data.get("usage", {}) or {}
            logger.debug(
                "vLLM translated [%s→%s] %.0fms: '%s' → '%s'",
                source_language,
                target_language,
                elapsed_ms,
                text[:40],
                translated[:40],
            )

            # Log to shared JSONL so autosre TUI can show translation requests.
            # Gated: benchmarks that translate gold text opt out via
            # log_translations=False so no verbatim text reaches the sink.
            if self._log_translations:
                _log_translation(
                    model=self._model or "unknown",
                    source_lang=source_language,
                    target_lang=target_language,
                    text=text,
                    translated=translated,
                    elapsed_ms=elapsed_ms,
                    input_tokens=usage.get("prompt_tokens", 0),
                    output_tokens=usage.get("completion_tokens", 0),
                    kind="translate",
                    source="live",
                    meeting_id=meeting_id or "",
                )

            if not translated:
                msg = "Empty translation from vLLM"
                raise RuntimeError(msg)

            # Stash in the LRU for next-identical-phrase hits. The
            # key is context-aware under B3 so a later call with the
            # same text AND the same rolling history can hit, while a
            # call with a different history gets a fresh vLLM
            # translation - no risk of serving a wrong-topic cached
            # answer.
            if cache_key is not None and cache_key[2]:
                self._cache[cache_key] = translated
                if len(self._cache) > self._cache_max:
                    self._cache.popitem(last=False)

            return translated

        except httpx.TimeoutException as e:
            raise TimeoutError(f"vLLM translation timed out after {self._timeout}s") from e
        except httpx.HTTPStatusError as e:
            msg = f"vLLM API error: {e.response.status_code}"
            raise RuntimeError(msg) from e
