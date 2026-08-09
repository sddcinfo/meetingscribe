"""Deadline-bounded warming-vs-outage classification in /api/status.

A backend degraded mid pod-rollout used to be reported as a hard "error"
immediately, with the raw httpx exception string (URL + "Server error
'500...'") passed straight through to the browser as ``detail``. The fix:
any not-deep-ready backend (still starting, pod crash-looping, or
``degraded``) reads "loading" (warming) for up to ``WARMING_GRACE_S``
seconds after it first goes not-ready, then "error" - and ``detail`` is
always a synthesized human message, never the raw error text. See
``routes/status.py:_classify_warmup`` and ``runtime/state.backend_warming_since``.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from meeting_scribe.routes import status as status_route
from meeting_scribe.runtime import state

# The exact shape of the leak this fix closes: diarize_sortformer.py's
# ``last_error`` is httpx's raw ``raise_for_status()`` message.
RAW_ERR = "Server error '500 Internal Server Error' for url 'http://10.96.0.21:8001/v1/diarize'"

FAKE_NOW = 100_000.0  # arbitrary monotonic epoch, only relative deltas matter


class _Request:
    """Minimal stand-in for fastapi.Request (only .client is read)."""

    client = None


def _install_config(monkeypatch) -> None:
    from meeting_scribe.config import ServerConfig

    cfg = ServerConfig.from_env()
    cfg.diarize_enabled = True
    monkeypatch.setattr(state, "config", cfg)
    if getattr(state, "_terminal_registry", None) is None:
        monkeypatch.setattr(
            state, "_terminal_registry", SimpleNamespace(summary=lambda: {}), raising=False
        )
    if getattr(state, "metrics", None) is None:
        monkeypatch.setattr(state, "metrics", SimpleNamespace(to_dict=lambda: {}), raising=False)
    # Isolate the warming-stamp map per test - it is module-global mutable
    # state and must not leak between tests (see feedback_test_cross_
    # contamination_pattern).
    monkeypatch.setattr(state, "backend_warming_since", {})


def _deep_all_ready_except_diarize() -> dict:
    """Deep-health snapshot where only diarize is not deep-ready.

    Includes the raw error text in diarize's own "detail" too, mirroring
    what ``backend_health._deep_check_diarize`` actually puts there for a
    degraded backend - the fix must not leak that either.
    """
    ready = {"ready": True, "detail": None}
    return {
        "asr": dict(ready),
        "translate": dict(ready),
        "diarize": {"ready": False, "detail": RAW_ERR},
        "tts": dict(ready),
        "furigana": dict(ready),
    }


def _run_status(monkeypatch, *, deep: dict, probe_result: dict, now: float, degraded: bool):
    fake_diarize = SimpleNamespace(
        degraded=degraded,
        last_error=RAW_ERR if degraded else None,
        _url="http://10.96.0.21:8001",
    )
    monkeypatch.setattr(state, "diarize_backend", fake_diarize, raising=False)
    for attr in ("asr_backend", "translate_backend", "tts_backend", "furigana_backend"):
        monkeypatch.setattr(state, attr, None, raising=False)
    # Rebind the module-level ``time`` name inside status_route rather than
    # mutating the real time module - asyncio's own event-loop clock reads
    # the real time.monotonic under the hood, so patching it process-wide
    # would freeze scheduling for every await in this test.
    monkeypatch.setattr(status_route, "time", SimpleNamespace(monotonic=lambda: now))

    probe = AsyncMock(return_value=probe_result)
    with (
        patch.object(status_route, "_deep_backend_health", AsyncMock(return_value=deep)),
        patch.object(status_route, "_probe_vllm_status", probe),
    ):
        resp = asyncio.run(status_route.get_status(_Request()))

    body = json.loads(resp.body)
    return body, probe


def _assert_sanitized(detail: str) -> None:
    assert detail is not None
    assert "Server error" not in detail
    assert "http://" not in detail


def test_degraded_pod_loading_within_deadline_is_warming(monkeypatch) -> None:
    _install_config(monkeypatch)
    body, _probe = _run_status(
        monkeypatch,
        deep=_deep_all_ready_except_diarize(),
        probe_result={"ready": False, "status": "loading", "detail": "Starting container..."},
        now=FAKE_NOW,
        degraded=True,
    )
    d = body["backend_details"]["diarize"]
    assert d["status"] == "loading"
    assert d["ready"] is False
    _assert_sanitized(d["detail"])


def test_degraded_pod_loading_past_deadline_is_error(monkeypatch) -> None:
    _install_config(monkeypatch)
    state.backend_warming_since["diarize"] = FAKE_NOW - status_route.WARMING_GRACE_S - 1
    body, _probe = _run_status(
        monkeypatch,
        deep=_deep_all_ready_except_diarize(),
        probe_result={"ready": False, "status": "loading", "detail": "Starting container..."},
        now=FAKE_NOW,
        degraded=True,
    )
    d = body["backend_details"]["diarize"]
    assert d["status"] == "error"
    assert d["ready"] is False
    _assert_sanitized(d["detail"])


def test_crashloopbackoff_before_deadline_is_warming(monkeypatch) -> None:
    _install_config(monkeypatch)
    body, _probe = _run_status(
        monkeypatch,
        deep=_deep_all_ready_except_diarize(),
        probe_result={"ready": False, "status": "restarting", "detail": "Pod crash-looping"},
        now=FAKE_NOW,
        degraded=True,
    )
    d = body["backend_details"]["diarize"]
    assert d["status"] == "loading"
    _assert_sanitized(d["detail"])


def test_crashloopbackoff_past_deadline_is_error(monkeypatch) -> None:
    _install_config(monkeypatch)
    state.backend_warming_since["diarize"] = FAKE_NOW - status_route.WARMING_GRACE_S - 1
    body, _probe = _run_status(
        monkeypatch,
        deep=_deep_all_ready_except_diarize(),
        probe_result={"ready": False, "status": "restarting", "detail": "Pod crash-looping"},
        now=FAKE_NOW,
        degraded=True,
    )
    d = body["backend_details"]["diarize"]
    assert d["status"] == "error"
    _assert_sanitized(d["detail"])


def test_missing_pod_past_deadline_is_error(monkeypatch) -> None:
    _install_config(monkeypatch)
    state.backend_warming_since["diarize"] = FAKE_NOW - status_route.WARMING_GRACE_S - 1
    body, _probe = _run_status(
        monkeypatch,
        deep=_deep_all_ready_except_diarize(),
        probe_result={"ready": False, "status": "not started", "detail": "Pod not found"},
        now=FAKE_NOW,
        degraded=False,
    )
    d = body["backend_details"]["diarize"]
    assert d["status"] == "error"
    _assert_sanitized(d["detail"])


def test_missing_pod_within_deadline_is_warming(monkeypatch) -> None:
    _install_config(monkeypatch)
    body, _probe = _run_status(
        monkeypatch,
        deep=_deep_all_ready_except_diarize(),
        probe_result={"ready": False, "status": "down", "detail": None},
        now=FAKE_NOW,
        degraded=False,
    )
    d = body["backend_details"]["diarize"]
    assert d["status"] == "loading"
    _assert_sanitized(d["detail"])


def test_healthy_again_is_active_and_clears_warming_stamp(monkeypatch) -> None:
    _install_config(monkeypatch)
    state.backend_warming_since["diarize"] = FAKE_NOW - 30  # was warming
    deep = _deep_all_ready_except_diarize()
    deep["diarize"] = {"ready": True, "detail": None}
    body, probe = _run_status(
        monkeypatch,
        deep=deep,
        probe_result={"ready": True, "status": "active", "detail": "some-model"},
        now=FAKE_NOW,
        degraded=False,
    )
    d = body["backend_details"]["diarize"]
    assert d["status"] == "active"
    assert d["ready"] is True
    assert "diarize" not in state.backend_warming_since
    # Deep-ready means it never entered the loading-probe path.
    probe.assert_not_called()
