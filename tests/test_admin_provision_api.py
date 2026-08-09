"""Phase C - ``/api/admin/provision/...`` REST surface.

Validates admin gating on every endpoint and the success-path shape of
each handler with the underlying ``sddc`` shell-outs + provision-api
httpx calls mocked, so no real CLI or LAN is touched.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.testclient import TestClient


def _build_app(*, admin_ok: bool) -> FastAPI:
    """FastAPI app with admin_provision routes registered + gate stubbed."""
    from meeting_scribe.routes import admin_provision as mod

    if admin_ok:
        mod._require_admin_response = lambda req: None
    else:
        mod._require_admin_response = lambda req: JSONResponse(
            {"error": "forbidden"}, status_code=403
        )
    app = FastAPI()
    app.include_router(mod.router)
    return app


@pytest.fixture
def admin_app() -> FastAPI:
    return _build_app(admin_ok=True)


def _fake_completed(*, stdout: str = "", stderr: str = "", returncode: int = 0):
    """Stand-in for ``subprocess.run``'s CompletedProcess."""
    return SimpleNamespace(stdout=stdout, stderr=stderr, returncode=returncode)


# ─── Admin gating ─────────────────────────────────────────────


def test_all_routes_require_admin() -> None:
    app = _build_app(admin_ok=False)
    with TestClient(app, base_url="http://test") as client:
        for verb, path in (
            ("get", "/api/admin/provision/status"),
            ("post", "/api/admin/provision/up"),
            ("post", "/api/admin/provision/down"),
            ("post", "/api/admin/provision/build-images"),
            ("get", "/api/admin/provision/clients"),
            ("get", "/api/admin/provision/manifest"),
            ("get", "/api/admin/provision/events"),
        ):
            fn = getattr(client, verb)
            resp = fn(path) if verb == "get" else fn(path, json={})
            assert resp.status_code == 403, f"{verb.upper()} {path} not gated"


# ─── status ───────────────────────────────────────────────────


def test_status_returns_cli_json(admin_app) -> None:
    payload = {
        "up": True,
        "lan_iface": "eth1",
        "staged_artifacts": {"iso": {"ubuntu_codename": "noble"}},
        "last_up_at": "2026-05-28T14:00:00Z",
        "helm_release_status": "deployed",
    }
    fake = _fake_completed(stdout=json.dumps(payload))
    with (
        patch("meeting_scribe.routes.admin_provision.subprocess.run", return_value=fake) as run,
        TestClient(admin_app, base_url="http://test") as client,
    ):
        resp = client.get("/api/admin/provision/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["up"] is True
    assert body["lan_iface"] == "eth1"
    # The CLI is invoked with the --json flag.
    argv = run.call_args[0][0]
    assert argv[1:] == ["gb10", "serve", "status", "--json"]


def test_status_nonzero_rc_is_500(admin_app) -> None:
    fake = _fake_completed(stderr="boom", returncode=2)
    with (
        patch("meeting_scribe.routes.admin_provision.subprocess.run", return_value=fake),
        TestClient(admin_app, base_url="http://test") as client,
    ):
        resp = client.get("/api/admin/provision/status")
    assert resp.status_code == 500
    assert resp.json()["error"] == "provision_status_failed"


def test_status_non_json_stdout_is_500(admin_app) -> None:
    fake = _fake_completed(stdout="not json at all")
    with (
        patch("meeting_scribe.routes.admin_provision.subprocess.run", return_value=fake),
        TestClient(admin_app, base_url="http://test") as client,
    ):
        resp = client.get("/api/admin/provision/status")
    assert resp.status_code == 500
    assert resp.json()["error"] == "provision_status_unparseable"


# ─── streamed lifecycle ───────────────────────────────────────


class _FakeStdout:
    """Async line reader yielding canned bytes lines then EOF."""

    def __init__(self, lines: list[bytes]) -> None:
        self._lines = list(lines)

    async def readline(self) -> bytes:
        return self._lines.pop(0) if self._lines else b""


class _FakeProc:
    def __init__(self, lines: list[bytes], rc: int = 0) -> None:
        self.stdout = _FakeStdout(lines)
        self.returncode = None
        self._rc = rc

    async def wait(self) -> int:
        self.returncode = self._rc
        return self._rc

    def terminate(self) -> None:  # pragma: no cover - disconnect path
        self.returncode = self._rc

    def kill(self) -> None:  # pragma: no cover - disconnect path
        self.returncode = self._rc


def _patch_subprocess_exec(lines: list[bytes], rc: int = 0):
    proc = _FakeProc(lines, rc)

    async def _create(*args, **kwargs):
        return proc

    return patch(
        "meeting_scribe.routes.admin_provision.asyncio.create_subprocess_exec", new=_create
    )


def test_up_streams_transcript_and_exit_sentinel(admin_app) -> None:
    lines = [b"staging artifacts...\n", b"helm install ok\n"]
    with (
        _patch_subprocess_exec(lines, rc=0),
        TestClient(admin_app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/provision/up", json={})
    assert resp.status_code == 200
    text = resp.text
    assert "staging artifacts..." in text
    assert "helm install ok" in text
    assert "__SDDC_EXIT__ 0" in text


def test_up_passes_base_iso_and_skip_staging(admin_app) -> None:
    captured = {}

    async def _create(*args, **kwargs):
        captured["argv"] = list(args)
        return _FakeProc([b"ok\n"], rc=0)

    with (
        patch(
            "meeting_scribe.routes.admin_provision.asyncio.create_subprocess_exec",
            new=_create,
        ),
        TestClient(admin_app, base_url="http://test") as client,
    ):
        resp = client.post(
            "/api/admin/provision/up",
            json={"base_iso": "/iso/x.iso", "skip_staging": True},
        )
    assert resp.status_code == 200
    argv = captured["argv"]
    assert argv[1:] == ["gb10", "serve", "up", "--base-iso", "/iso/x.iso", "--skip-staging"]


def test_up_rejects_non_string_base_iso(admin_app) -> None:
    with TestClient(admin_app, base_url="http://test") as client:
        resp = client.post("/api/admin/provision/up", json={"base_iso": 123})
    assert resp.status_code == 400


def test_down_streams(admin_app) -> None:
    with (
        _patch_subprocess_exec([b"tearing down\n"], rc=0),
        TestClient(admin_app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/provision/down", json={})
    assert resp.status_code == 200
    assert "tearing down" in resp.text
    assert "__SDDC_EXIT__ 0" in resp.text


def test_build_images_streams_failure_sentinel(admin_app) -> None:
    with (
        _patch_subprocess_exec([b"build step\n"], rc=1),
        TestClient(admin_app, base_url="http://test") as client,
    ):
        resp = client.post("/api/admin/provision/build-images", json={})
    assert resp.status_code == 200
    assert "__SDDC_EXIT__ 1" in resp.text


# ─── proxied reads ────────────────────────────────────────────


def _patch_httpx_get(*, json_payload=None, text=None, raise_for_status_ok=True, raises=None):
    """Patch httpx.AsyncClient so .get() returns a canned response."""

    class _Resp:
        def __init__(self):
            self._json = json_payload
            self.text = text or ""

        def raise_for_status(self):
            if not raise_for_status_ok:
                import httpx

                raise httpx.HTTPStatusError("boom", request=None, response=None)

        def json(self):
            return self._json

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url):
            if raises is not None:
                raise raises
            return _Resp()

    return patch("httpx.AsyncClient", _Client)


def test_clients_proxies_list_payload(admin_app) -> None:
    sample = [{"mac": "aa:bb:cc:dd:ee:ff", "ip": "10.88.0.100", "current_stage": "bootstrap"}]
    with (
        _patch_httpx_get(json_payload=sample),
        TestClient(admin_app, base_url="http://test") as client,
    ):
        resp = client.get("/api/admin/provision/clients")
    assert resp.status_code == 200
    body = resp.json()
    assert body["clients"][0]["mac"] == "aa:bb:cc:dd:ee:ff"


def test_clients_proxies_dict_payload(admin_app) -> None:
    sample = {"clients": [{"mac": "11:22:33:44:55:66"}]}
    with (
        _patch_httpx_get(json_payload=sample),
        TestClient(admin_app, base_url="http://test") as client,
    ):
        resp = client.get("/api/admin/provision/clients")
    assert resp.status_code == 200
    assert resp.json()["clients"][0]["mac"] == "11:22:33:44:55:66"


def test_clients_unreachable_returns_empty_list(admin_app) -> None:
    import httpx

    with (
        _patch_httpx_get(raises=httpx.ConnectError("no route")),
        TestClient(admin_app, base_url="http://test") as client,
    ):
        resp = client.get("/api/admin/provision/clients")
    assert resp.status_code == 200
    assert resp.json() == {"clients": []}


def test_manifest_proxies_yaml_as_json(admin_app) -> None:
    yaml_doc = "schema_version: 1\ntarget_python: '3.12'\nlan:\n  iface: eth1\n  ip: 10.88.0.1\n"
    with (
        _patch_httpx_get(text=yaml_doc),
        TestClient(admin_app, base_url="http://test") as client,
    ):
        resp = client.get("/api/admin/provision/manifest")
    assert resp.status_code == 200
    body = resp.json()
    assert body["target_python"] == "3.12"
    assert body["lan"]["ip"] == "10.88.0.1"


def test_manifest_unreachable_returns_503(admin_app) -> None:
    import httpx

    with (
        _patch_httpx_get(raises=httpx.ConnectError("no route")),
        TestClient(admin_app, base_url="http://test") as client,
    ):
        resp = client.get("/api/admin/provision/manifest")
    assert resp.status_code == 503
    assert resp.json()["error"] == "manifest_unreachable"


def test_manifest_unparseable_returns_502(admin_app) -> None:
    # A YAML scalar (not a mapping) → manifest_not_a_mapping 502.
    with (
        _patch_httpx_get(text="just a string"),
        TestClient(admin_app, base_url="http://test") as client,
    ):
        resp = client.get("/api/admin/provision/manifest")
    assert resp.status_code == 502
    assert resp.json()["error"] == "manifest_not_a_mapping"


# ─── events (SSE) ─────────────────────────────────────────────
#
# The events handler returns an *infinite* SSE generator (it heartbeats
# forever - correct production behaviour). A synchronous ``TestClient``
# can't cleanly cancel an infinite server-side async generator, so we
# call the handler directly and drain a bounded number of frames from the
# ``StreamingResponse.body_iterator``, then ``aclose()`` it - exactly the
# clean-shutdown path a real client disconnect triggers.


async def _drain_sse(coro_response, *, max_frames: int = 40) -> str:
    """Await the events handler, collect up to ``max_frames`` SSE frames."""
    from fastapi.responses import StreamingResponse

    resp = await coro_response
    assert isinstance(resp, StreamingResponse)
    assert resp.media_type == "text/event-stream"
    out: list[str] = []
    it = resp.body_iterator
    try:
        for _ in range(max_frames):
            try:
                frame = await anext(it)
            except StopAsyncIteration:
                break
            out.append(frame if isinstance(frame, str) else frame.decode("utf-8"))
            joined = "".join(out)
            # Stop once we've seen the heartbeat fallback - past that the
            # stream just repeats heartbeats forever.
            if "heartbeat" in joined:
                break
    finally:
        await it.aclose()
    return "".join(out)


def _fake_request():
    return SimpleNamespace(headers={}, cookies={})


def test_events_streams_kubectl_lines(admin_app) -> None:
    from meeting_scribe.routes import admin_provision as mod

    lines = [b"DHCPDISCOVER from aa:bb\n", b"sent bootaa64.efi\n"]
    proc = _FakeProc(lines, rc=0)

    async def _create(*args, **kwargs):
        return proc

    async def _instant(*_a, **_k):
        return None

    async def _scenario() -> str:
        return await _drain_sse(mod.get_provision_events(_fake_request()))

    with (
        patch(
            "meeting_scribe.routes.admin_provision.asyncio.create_subprocess_exec",
            new=_create,
        ),
        patch("meeting_scribe.routes.admin_provision.asyncio.sleep", new=_instant),
    ):
        chunk = __import__("asyncio").run(_scenario())
    assert "data: DHCPDISCOVER from aa:bb" in chunk
    assert "data: sent bootaa64.efi" in chunk
    assert "log stream ended" in chunk


def test_events_kubectl_unavailable_emits_error_then_heartbeat(admin_app) -> None:
    from meeting_scribe.routes import admin_provision as mod

    async def _boom(*args, **kwargs):
        raise OSError("kubectl: not found")

    async def _instant(*_a, **_k):
        return None

    async def _scenario() -> str:
        return await _drain_sse(mod.get_provision_events(_fake_request()))

    with (
        patch(
            "meeting_scribe.routes.admin_provision.asyncio.create_subprocess_exec",
            new=_boom,
        ),
        patch("meeting_scribe.routes.admin_provision.asyncio.sleep", new=_instant),
    ):
        chunk = __import__("asyncio").run(_scenario())
    assert "event: error" in chunk
    assert "kubectl unavailable" in chunk
