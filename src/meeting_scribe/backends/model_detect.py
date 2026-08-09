"""Served-model detection for the shared vLLM backends.

The served-model name is NOT a stable constant: it changes with the
deployed checkpoint. The shared 35B coder/translate backend, for
example, was promoted from an FP8 build to an NVFP4 build, which
changed the id from ``Qwen/Qwen3.6-35B-A3B-FP8`` to
``nvidia/Qwen3.6-35B-A3B-NVFP4``. Any request that pins a literal
model name gets an HTTP 404 the moment the checkpoint is swapped.

The durable fix is to ask the backend what it serves via
``GET {url}/v1/models`` and use ``data[0].id``. This helper centralises
that lookup so no caller has to guess a name. When detection fails
(backend still warming, network error, empty list) it returns ``None``
so the caller can treat the backend as not-ready and retry, rather than
sending a stale literal that would 404.
"""

from __future__ import annotations

import logging

import httpx

logger = logging.getLogger(__name__)


async def resolve_served_model(
    vllm_url: str,
    configured: str = "",
    *,
    timeout_s: float = 5.0,
) -> str | None:
    """Return the served model id for a vLLM backend.

    If ``configured`` is a non-empty string (an explicit operator
    override), it wins and is returned unchanged. Otherwise this asks
    the backend via ``GET {vllm_url}/v1/models`` and returns the first
    entry's ``id``.

    Returns ``None`` on any HTTP/parse error or an empty model list.
    Never returns a hardcoded model name: a guessed literal 404s after
    a checkpoint swap, so callers should treat ``None`` as "backend not
    ready yet" and retry.
    """
    if configured.strip():
        return configured.strip()

    base = vllm_url.rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            resp = await client.get(f"{base}/v1/models")
            resp.raise_for_status()
            models = resp.json().get("data", [])
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        logger.warning(
            "Served-model detection failed against %s: %s: %s",
            base,
            type(exc).__name__,
            exc,
        )
        return None

    if not models:
        logger.warning("Served-model detection got an empty model list from %s", base)
        return None

    try:
        return models[0]["id"]
    except (KeyError, TypeError, IndexError) as exc:
        logger.warning(
            "Served-model detection got a malformed /v1/models payload from %s: %s",
            base,
            exc,
        )
        return None
