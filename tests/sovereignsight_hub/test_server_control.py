"""ServerControlClient: canonical-Origin admin POSTs with one reauth on 401/403.

Production fails closed on CSRF: a state-changing ``/api/admin/*`` request
without an allow-listed ``Origin`` is rejected, and urllib adds none. These
tests run with ``SCRIBE_CANONICAL_ORIGINS`` set (matching production) and mock
the urllib opener so the request the client builds can be inspected directly:
the Origin header must be present + allow-listed, and a 401/403 must trigger
exactly one reauthorize + retry, then give up.
"""

from __future__ import annotations

import urllib.error

import pytest

from sovereignsight_hub.server_control import ServerControlClient


class _FakeResp:
    def __init__(
        self, status: int = 200, body: bytes = b"{}", content_type: str = "application/json"
    ):
        self.status = status
        self._body = body
        self.headers = {"content-type": content_type}

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _RecordingOpener:
    """Hands out queued responses in order and records every request built."""

    def __init__(self, responses):
        self.requests = []
        self._responses = list(responses)

    def open(self, req, timeout=None):
        self.requests.append(req)
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url="https://10.42.0.1:443/x", code=code, msg="denied", hdrs=None, fp=None
    )


@pytest.fixture(autouse=True)
def _prod_like_env(monkeypatch):
    # Match production: an Origin allowlist is configured, and an explicit admin
    # password short-circuits the on-box password mint (no sysfs / file lookup).
    monkeypatch.setenv("SCRIBE_CANONICAL_ORIGINS", "https://10.42.0.1,https://10.42.0.1:443")
    monkeypatch.setenv("SCRIBE_ADMIN_PASSWORD", "test-admin-pw")


async def test_post_carries_canonical_origin_header():
    client = ServerControlClient()
    opener = _RecordingOpener([_FakeResp(200, b'{"mode": "en"}')])
    client._opener = opener

    result = await client.post_json("/api/admin/audio/glasses/display-mode/cycle", {})

    assert result == {"mode": "en"}
    assert len(opener.requests) == 1
    origin = opener.requests[0].get_header("Origin")
    assert origin == client._origin
    # The Origin the client sends is one production allow-lists.
    from meeting_scribe.middlewares import _origin_allowlist

    assert origin in _origin_allowlist()


async def test_401_triggers_exactly_one_reauthorize_and_retry():
    client = ServerControlClient()
    # First POST 401 -> ONE authorize (200) -> ONE retry POST (200).
    opener = _RecordingOpener(
        [_http_error(401), _FakeResp(200), _FakeResp(200, b'{"enabled": true}')]
    )
    client._opener = opener

    result = await client.post_json("/api/admin/audio/tts/track/toggle", {"track": "glasses"})

    assert result == {"enabled": True}
    assert len(opener.requests) == 3  # 401 POST, ONE authorize, ONE retry POST
    urls = [r.full_url for r in opener.requests]
    assert urls[0].endswith("/api/admin/audio/tts/track/toggle")
    assert urls[1].endswith("/api/admin/authorize")
    assert urls[2].endswith("/api/admin/audio/tts/track/toggle")
    # Every request (authorize included) carried the canonical Origin.
    assert all(r.get_header("Origin") == client._origin for r in opener.requests)


async def test_persistent_403_gives_up_after_one_retry_and_returns_none():
    client = ServerControlClient()
    opener = _RecordingOpener([_http_error(403), _FakeResp(200), _http_error(403)])
    client._opener = opener

    result = await client.post_json("/api/admin/audio/glasses/volume/adjust", {"direction": "up"})

    assert result is None
    assert len(opener.requests) == 3  # POST, authorize, retry POST - no third attempt


# --- get_json: the admin-only read mirror the sidecar pulls slide notes with ---


async def test_get_carries_canonical_origin_header():
    client = ServerControlClient()
    opener = _RecordingOpener([_FakeResp(200, b'{"notes": ["a", "b"]}')])
    client._opener = opener

    result = await client.get_json("/api/meetings/m1/slides/notes")

    assert result == {"notes": ["a", "b"]}
    assert len(opener.requests) == 1
    req = opener.requests[0]
    assert req.get_method() == "GET"
    origin = req.get_header("Origin")
    assert origin == client._origin
    from meeting_scribe.middlewares import _origin_allowlist

    assert origin in _origin_allowlist()


async def test_get_401_triggers_exactly_one_reauthorize_and_retry():
    client = ServerControlClient()
    # First GET 401 -> ONE authorize (200) -> ONE retry GET (200).
    opener = _RecordingOpener(
        [_http_error(401), _FakeResp(200), _FakeResp(200, b'{"notes": ["x"]}')]
    )
    client._opener = opener

    result = await client.get_json("/api/meetings/m1/slides/notes")

    assert result == {"notes": ["x"]}
    assert len(opener.requests) == 3  # 401 GET, ONE authorize, ONE retry GET
    urls = [r.full_url for r in opener.requests]
    assert urls[0].endswith("/api/meetings/m1/slides/notes")
    assert urls[1].endswith("/api/admin/authorize")
    assert urls[2].endswith("/api/meetings/m1/slides/notes")
    assert all(r.get_header("Origin") == client._origin for r in opener.requests)


async def test_get_returns_none_on_persistent_403():
    client = ServerControlClient()
    opener = _RecordingOpener([_http_error(403), _FakeResp(200), _http_error(403)])
    client._opener = opener

    result = await client.get_json("/api/meetings/m1/slides/notes")

    assert result is None
    assert len(opener.requests) == 3  # GET, authorize, retry GET - no third attempt


async def test_get_returns_none_on_transport_error():
    client = ServerControlClient()
    opener = _RecordingOpener([OSError("connection refused")])
    client._opener = opener

    assert await client.get_json("/api/meetings/m1/slides/notes") is None
