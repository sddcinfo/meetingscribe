"""warmup_vllm_chat contract: one tiny completion, honest failure reporting."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from meeting_scribe.infra import health


class _StubClient:
    def __init__(self, *, post_status: int = 200, **_: Any) -> None:
        self._post_status = post_status
        self.posted: list[dict[str, Any]] = []

    def __enter__(self) -> _StubClient:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def get(self, url: str) -> httpx.Response:
        return httpx.Response(
            200,
            json={"data": [{"id": "Qwen/Qwen3.6-35B-A3B-FP8"}]},
            request=httpx.Request("GET", url),
        )

    def post(self, url: str, json: dict[str, Any]) -> httpx.Response:
        self.posted.append(json)
        return httpx.Response(self._post_status, json={}, request=httpx.Request("POST", url))


def test_warmup_sends_one_tiny_completion(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = _StubClient()
    monkeypatch.setattr(health.httpx, "Client", lambda **kw: stub)

    ok, elapsed, detail = health.warmup_vllm_chat("http://10.0.0.1:8010")

    assert ok
    assert detail == "Qwen/Qwen3.6-35B-A3B-FP8"
    assert elapsed >= 0
    assert len(stub.posted) == 1
    assert stub.posted[0]["max_tokens"] <= 16


def test_warmup_reports_inference_500_as_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(health.httpx, "Client", lambda **kw: _StubClient(post_status=500))

    ok, _elapsed, detail = health.warmup_vllm_chat("http://10.0.0.1:8010")

    assert not ok
    assert "HTTPStatusError" in detail
