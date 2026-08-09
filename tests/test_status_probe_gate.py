"""/api/status must never dial the pyannote ClusterIP while diarization is off.

With diarization disabled the chart never creates the Service, so the pinned
ClusterIP is a routing blackhole (no kube-proxy rule, not even a REJECT). A
loading probe against it burns the full httpx connect timeout on every
/api/status call, which is exactly the status-latency budget blowout the
customer-flow validate caught on the 2026-07-02 R2R box.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, patch

from meeting_scribe.routes import status as status_route
from meeting_scribe.runtime import state


class _Request:
    """Minimal stand-in for fastapi.Request (only .client is read)."""

    client = None


def _install_config(monkeypatch, *, diarize_enabled: bool) -> None:
    from types import SimpleNamespace

    from meeting_scribe.config import ServerConfig

    cfg = ServerConfig.from_env()
    cfg.diarize_enabled = diarize_enabled
    monkeypatch.setattr(state, "config", cfg)
    # Server-lifetime singletons that a bare test process never constructs.
    if getattr(state, "_terminal_registry", None) is None:
        monkeypatch.setattr(
            state, "_terminal_registry", SimpleNamespace(summary=lambda: {}), raising=False
        )
    if getattr(state, "metrics", None) is None:
        monkeypatch.setattr(state, "metrics", SimpleNamespace(to_dict=lambda: {}), raising=False)


def test_disabled_diarize_reports_disabled_without_probe(monkeypatch) -> None:
    _install_config(monkeypatch, diarize_enabled=False)
    for attr in ("asr_backend", "translate_backend", "diarize_backend", "tts_backend"):
        monkeypatch.setattr(state, attr, None, raising=False)

    deep = {
        name: {"ready": False, "detail": None}
        for name in ("asr", "translate", "diarize", "tts", "furigana")
    }
    probe = AsyncMock(return_value={"ready": False, "status": "not started", "detail": None})
    with (
        patch.object(status_route, "_deep_backend_health", AsyncMock(return_value=deep)),
        patch.object(status_route, "_probe_vllm_status", probe),
    ):
        resp = asyncio.run(status_route.get_status(_Request()))

    body = json.loads(resp.body)
    assert body["backend_details"]["diarize"] == {
        "ready": False,
        "status": "disabled",
        "detail": None,
    }
    probed_urls = [call.args[0] for call in probe.call_args_list]
    assert state.config.diarize_url not in probed_urls


def test_enabled_diarize_still_probes(monkeypatch) -> None:
    _install_config(monkeypatch, diarize_enabled=True)
    for attr in ("asr_backend", "translate_backend", "diarize_backend", "tts_backend"):
        monkeypatch.setattr(state, attr, None, raising=False)

    deep = {
        name: {"ready": False, "detail": None}
        for name in ("asr", "translate", "diarize", "tts", "furigana")
    }
    probe = AsyncMock(return_value={"ready": False, "status": "loading", "detail": None})
    with (
        patch.object(status_route, "_deep_backend_health", AsyncMock(return_value=deep)),
        patch.object(status_route, "_probe_vllm_status", probe),
    ):
        asyncio.run(status_route.get_status(_Request()))

    probed_urls = [call.args[0] for call in probe.call_args_list]
    assert state.config.diarize_url in probed_urls
