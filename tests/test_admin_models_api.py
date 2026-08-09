"""``/api/admin/diarization`` REST - token validate-then-persist, async enable, add.

Diarization is k3s-only (Docker eradicated): the token + ``pyannote.enabled``
live in the Helm overlay, and the enable toggle is an authoritative, async,
hot-reloaded deploy/teardown (202 + ``/enable/status`` poll) - no ``.env``, no
restart.
"""

from __future__ import annotations

import asyncio
import types
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.testclient import TestClient

from meeting_scribe import runtime_config as rc
from meeting_scribe.infra import deployment
from meeting_scribe.routes import admin_models


def _build_app(*, admin_ok: bool = True) -> FastAPI:
    admin_models._require_admin_response = (
        (lambda req: None)
        if admin_ok
        else (lambda req: JSONResponse({"error": "admin required"}, status_code=403))
    )
    app = FastAPI()
    app.include_router(admin_models.router)
    return app


@pytest.fixture
def models_app(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(deployment, "REPO_ROOT", tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.delenv("HF_TOKEN", raising=False)
    (tmp_path / ".env").write_text("SCRIBE_DIARIZE=false\n")
    # Isolated runtime-config singleton (the authoritative diarize knob lives here).
    rc.install_singleton(rc._RuntimeConfig(path=tmp_path / "runtime-config.json"))
    admin_models._add_models_task = None
    admin_models._add_models_state = {
        "state": "idle",
        "message": "",
        "models": [],
        "updated_at": None,
    }
    admin_models._enable_task = None
    admin_models._enable_state = {
        "state": "idle",
        "message": "",
        "enabled": None,
        "updated_at": None,
    }
    return _build_app(), tmp_path


def _fake_report(*, ok: bool, network_only: bool = False, whoami: str = "acct", statuses=None):
    statuses = statuses or [("pyannote/speaker-diarization-community-1", "OK")]
    results = [
        types.SimpleNamespace(
            model_id=mid,
            status=types.SimpleNamespace(value=st),
            detail="",
            url=f"https://huggingface.co/{mid}",
        )
        for mid, st in statuses
    ]
    return types.SimpleNamespace(
        ok=ok, has_only_network_failures=network_only, whoami=whoami, results=results
    )


# ── status ───────────────────────────────────────────────────────


def test_get_status_shape(models_app):
    app, _ = models_app
    with TestClient(app, base_url="http://test") as client:
        r = client.get("/api/admin/diarization")
    assert r.status_code == 200
    body = r.json()
    assert body["deployment_mode"] == "k3s"
    assert body["enabled"] is False
    assert body["token_set"] is False
    assert isinstance(body["gated_models"], list) and body["gated_models"]
    assert body["add_models"]["state"] == "idle"
    assert body["enable"]["state"] == "idle"
    # No more restart_required - the toggle hot-reloads.
    assert "restart_required" not in body


def test_get_status_reflects_runtime_config_enabled(models_app):
    app, _ = models_app
    rc.instance().set("diarize_enabled", True)
    with TestClient(app, base_url="http://test") as client:
        body = client.get("/api/admin/diarization").json()
    assert body["enabled"] is True
    assert body["runtime_enabled"] is True


def test_get_status_models_present_ignores_eula_only_dependency(models_app, monkeypatch):
    """models_present reflects the offline-runtime set: True when community-1 is
    cached even though the EULA-only segmentation-3.0 is absent (it is never
    staged). The gated_models acceptance list still surfaces the dependency."""
    from meeting_scribe import paths

    app, tmp_path = models_app
    cache = tmp_path / "hf"
    (cache / "models--pyannote--speaker-diarization-community-1").mkdir(parents=True)
    monkeypatch.setattr(paths, "hf_hub_cache_dir", lambda: cache)

    with TestClient(app, base_url="http://test") as client:
        body = client.get("/api/admin/diarization").json()
    assert body["models_present"] is True
    ids = {m["id"]: m["cached"] for m in body["gated_models"]}
    assert ids["pyannote/speaker-diarization-community-1"] is True
    # The dependency is still listed for EULA acceptance, shown as not cached.
    assert ids["pyannote/segmentation-3.0"] is False


# ── token: validate-then-persist (k3s overlay) ───────────────────


def test_token_validation_failure_does_not_persist(models_app, monkeypatch):
    app, _tmp = models_app
    monkeypatch.setattr(
        "meeting_scribe.hf_preflight.validate_hf_access",
        lambda token, ids: _fake_report(
            ok=False, statuses=[("pyannote/segmentation-3.0", "GATED_NOT_ACCEPTED")]
        ),
    )
    with TestClient(app, base_url="http://test") as client:
        r = client.post("/api/admin/diarization/token", json={"token": "hf_bad"})
    assert r.status_code == 422
    assert r.json()["ok"] is False
    assert "hf_bad" not in r.text  # token never echoed
    assert not (deployment.read_k3s_overlay().get("huggingface") or {}).get("token")


def test_token_ok_persists_to_overlay(models_app, monkeypatch):
    app, tmp = models_app
    monkeypatch.setattr(
        "meeting_scribe.hf_preflight.validate_hf_access",
        lambda token, ids: _fake_report(ok=True, whoami="alice"),
    )
    with TestClient(app, base_url="http://test") as client:
        r = client.post("/api/admin/diarization/token", json={"token": "hf_good"})
    assert r.status_code == 200
    assert r.json()["account"] == "alice"
    assert "hf_good" not in r.text
    assert deployment.read_k3s_overlay()["huggingface"]["token"] == "hf_good"
    assert "HF_TOKEN" not in (tmp / ".env").read_text()  # NOT the .env on k3s


def test_token_force_persists_on_network_only(models_app, monkeypatch):
    app, _tmp = models_app
    monkeypatch.setattr(
        "meeting_scribe.hf_preflight.validate_hf_access",
        lambda token, ids: _fake_report(
            ok=False, network_only=True, statuses=[("x/y", "NETWORK_ERROR")]
        ),
    )
    with TestClient(app, base_url="http://test") as client:
        no_force = client.post("/api/admin/diarization/token", json={"token": "hf_net"})
        assert no_force.status_code == 422
        forced = client.post(
            "/api/admin/diarization/token", json={"token": "hf_net", "force": True}
        )
    assert forced.status_code == 200
    assert deployment.read_k3s_overlay()["huggingface"]["token"] == "hf_net"


# ── enable toggle: async deploy/teardown (202 + poll, no .env) ───


def test_enable_returns_202(models_app):
    app, _ = models_app
    with TestClient(app, base_url="http://test") as client:
        r = client.post("/api/admin/diarization/enable", json={"enabled": True})
    assert r.status_code == 202
    body = r.json()
    assert body["enabled"] is True
    assert body["state"] == "running"


def test_run_enable_true_deploys_and_no_env_write(models_app, monkeypatch):
    """Unit-test the task body: enable commits overlay + runtime-config, no .env."""
    _app, tmp = models_app
    monkeypatch.setattr(deployment, "helm_upgrade", lambda **kw: (0, "upgraded"))
    # Local-model gate satisfied.
    monkeypatch.setattr(deployment, "diarization_models_present", lambda: (True, []))
    monkeypatch.setattr("meeting_scribe.runtime.init.reconcile_diarization", _async_noop)
    asyncio.run(admin_models._run_enable(True))
    assert admin_models._enable_state["state"] == "done"
    # Authoritative state: overlay flipped + runtime-config knob set; NO .env write.
    assert deployment.read_k3s_overlay()["pyannote"]["enabled"] is True
    assert rc.get("diarize_enabled") is True
    # The endpoint is the chart-pinned constant; the diarize_url knob stays a
    # never-auto-written manual override.
    assert rc.get("diarize_url") is None
    assert "SCRIBE_DIARIZE=true" not in (tmp / ".env").read_text()


def test_enable_rejects_bad_body(models_app):
    app, _ = models_app
    with TestClient(app, base_url="http://test") as client:
        assert client.post("/api/admin/diarization/enable", json={}).status_code == 400


def test_enable_conflict_when_running(models_app):
    app, _ = models_app
    admin_models._enable_task = types.SimpleNamespace(done=lambda: False)
    try:
        with TestClient(app, base_url="http://test") as client:
            r = client.post("/api/admin/diarization/enable", json={"enabled": True})
        assert r.status_code == 409
    finally:
        admin_models._enable_task = None


def test_enable_conflict_when_add_models_running(models_app):
    app, _ = models_app
    admin_models._add_models_task = types.SimpleNamespace(done=lambda: False)
    try:
        with TestClient(app, base_url="http://test") as client:
            r = client.post("/api/admin/diarization/enable", json={"enabled": True})
        assert r.status_code == 409
    finally:
        admin_models._add_models_task = None


def test_run_enable_disable_stops_backend_and_tears_down(models_app, monkeypatch):
    """Disable: flip knob → reconcile (stop backend) → helm teardown."""
    deployment.write_k3s_overlay({"pyannote": {"enabled": True}})
    rc.instance().set("diarize_enabled", True)
    monkeypatch.setattr(deployment, "helm_upgrade", lambda **kw: (0, "torn down"))
    reconciles = {"n": 0}

    async def fake_reconcile():
        reconciles["n"] += 1

    monkeypatch.setattr("meeting_scribe.runtime.init.reconcile_diarization", fake_reconcile)
    asyncio.run(admin_models._run_enable(False))
    assert admin_models._enable_state["state"] == "done"
    assert rc.get("diarize_enabled") is False
    assert deployment.read_k3s_overlay()["pyannote"]["enabled"] is False
    assert reconciles["n"] >= 1  # backend stop was reconciled


def test_run_enable_disable_failure_reinits_backend(models_app, monkeypatch):
    """A failed teardown must restore the enabled state AND re-reconcile."""
    deployment.write_k3s_overlay({"pyannote": {"enabled": True}})
    rc.instance().set("diarize_enabled", True)
    monkeypatch.setattr(deployment, "helm_upgrade", lambda **kw: (1, "teardown boom"))
    reconciles = {"n": 0}

    async def fake_reconcile():
        reconciles["n"] += 1

    monkeypatch.setattr("meeting_scribe.runtime.init.reconcile_diarization", fake_reconcile)
    asyncio.run(admin_models._run_enable(False))
    assert admin_models._enable_state["state"] == "error"
    # Restored to enabled, and reconciled a SECOND time to bring the backend back.
    assert rc.get("diarize_enabled") is True
    assert deployment.read_k3s_overlay()["pyannote"]["enabled"] is True
    assert reconciles["n"] >= 2


def test_run_enable_helm_failure_is_error(models_app, monkeypatch):
    monkeypatch.setattr(deployment, "helm_upgrade", lambda **kw: (1, "chart error"))
    monkeypatch.setattr("meeting_scribe.runtime.init.reconcile_diarization", _async_noop)
    asyncio.run(admin_models._run_enable(True))
    assert admin_models._enable_state["state"] == "error"
    # Overlay rolled back, runtime-config NOT committed on failure.
    assert not deployment.read_k3s_overlay().get("pyannote", {}).get("enabled")
    assert rc.get("diarize_enabled") is None


# ── add-models ───────────────────────────────────────────────────


def test_add_models_requires_token(models_app):
    app, _ = models_app
    with TestClient(app, base_url="http://test") as client:
        r = client.post("/api/admin/diarization/add-models")
    assert r.status_code == 400


def test_add_models_conflict_when_running(models_app):
    app, _ = models_app
    deployment.write_k3s_overlay({"huggingface": {"token": "hf_tok"}})
    admin_models._add_models_task = types.SimpleNamespace(done=lambda: False)
    try:
        with TestClient(app, base_url="http://test") as client:
            r = client.post("/api/admin/diarization/add-models")
        assert r.status_code == 409
    finally:
        admin_models._add_models_task = None


# ── admin gating ─────────────────────────────────────────────────


def test_diarization_routes_require_admin(models_app):
    app = _build_app(admin_ok=False)
    with TestClient(app, base_url="http://test") as client:
        assert client.get("/api/admin/diarization").status_code == 403
        assert client.post("/api/admin/diarization/token", json={"token": "x"}).status_code == 403
        assert (
            client.post("/api/admin/diarization/enable", json={"enabled": True}).status_code == 403
        )
        assert client.get("/api/admin/diarization/enable/status").status_code == 403
        assert client.post("/api/admin/diarization/add-models").status_code == 403


# ── k3s add-models (Helm overlay) ────────────────────────────────


def test_run_add_models_k3s_calls_helm_token_off_argv(models_app, monkeypatch):
    captured = {}

    def fake_run(argv, **kw):
        captured["argv"] = argv
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(deployment.subprocess, "run", fake_run)
    asyncio.run(admin_models._run_add_models("hf_SECRET", ["pyannote/x"]))
    assert admin_models._add_models_state["state"] == "done"
    overlay = deployment.read_k3s_overlay()
    assert overlay["huggingface"]["token"] == "hf_SECRET"
    assert overlay["pyannote"]["enabled"] is True
    assert "hf_SECRET" not in " ".join(captured["argv"])


def test_run_add_models_k3s_helm_failure_is_error(models_app, monkeypatch):
    monkeypatch.setattr(deployment, "helm_upgrade", lambda **kw: (1, "chart error"))
    asyncio.run(admin_models._run_add_models("hf_tok", ["pyannote/x"]))
    assert admin_models._add_models_state["state"] == "error"
    assert "helm upgrade failed" in admin_models._add_models_state["message"]


# ── helpers ──────────────────────────────────────────────────────


async def _async_noop(*_a, **_k):
    return None
