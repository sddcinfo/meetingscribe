"""Admin REST for the optional, EULA-gated speaker-diarization add-on.

Lets an operator capture a HuggingFace token, validate it (token + per-model
EULA acceptance), enable diarization, and download the gated pyannote models on
demand, then roll the k3s pyannote pod via Helm.

Secret hygiene: the HF token is validated **before** it is persisted (a bad
token can never replace a working one), is written to the persistent 0600 Helm
values overlay, and is never echoed by any response.

Enabling diarization is **authoritative and hot-reloaded** - no ``.env``, no
restart. The toggle runs an async ``helm upgrade`` that deploys (enable) or
tears down (disable) the pyannote pod, persists the truth to the
``diarize_enabled`` runtime-config knob, and the SIGHUP reconciler re-inits /
stops the in-process backend live. Disable frees GPU VRAM; it defers the pod
teardown while a full-audio diarization job is in flight. The long-running helm
op returns 202 + a poll endpoint, mirroring the add-models flow.

Endpoints (all admin-gated):

* ``GET /api/admin/diarization`` - status snapshot
* ``POST /api/admin/diarization/token`` - ``{token, force?}`` validate+persist
* ``POST /api/admin/diarization/enable`` - ``{enabled}`` async deploy/teardown (202)
* ``GET /api/admin/diarization/enable/status`` - poll the enable/disable op
* ``POST /api/admin/diarization/add-models`` - start the gated pull (202)
* ``GET /api/admin/diarization/add-models/status`` - poll the pull
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import logging
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from meeting_scribe import paths
from meeting_scribe.server_support.admin_guard import _require_admin_response

logger = logging.getLogger(__name__)
router = APIRouter()

# Single in-process add-models task (one pull at a time). The UI polls
# ``/add-models/status`` to follow progress across page reloads.
_add_models_task: asyncio.Task | None = None
_add_models_state: dict = {"state": "idle", "message": "", "models": [], "updated_at": None}

# Single in-process enable/disable task. Both this and add-models mutate the
# Helm overlay + run ``helm upgrade``, so they 409 against each other (helm
# refuses concurrent ops on one release); cross-process races are handled by
# ``deployment.overlay_helm_lock``. The UI polls ``/enable/status``.
_enable_task: asyncio.Task | None = None
_enable_state: dict = {"state": "idle", "message": "", "enabled": None, "updated_at": None}


def _models_op_in_flight() -> bool:
    return _add_models_task is not None and not _add_models_task.done()


def _enable_op_in_flight() -> bool:
    return _enable_task is not None and not _enable_task.done()


def _bad_request(detail: str, *, code: int = 400, **extra) -> JSONResponse:
    payload = {"error": detail}
    payload.update(extra)
    return JSONResponse(payload, status_code=code)


def _now() -> str:
    return _dt.datetime.now(_dt.UTC).isoformat(timespec="seconds")


def _gated_model_ids() -> list[str]:
    """Full gated set incl. EULA-only dependencies - for the acceptance URL list."""
    from meeting_scribe.recipes import all_model_ids

    return all_model_ids(include_shared=True, gated_only=True)


def _offline_required_gated_ids() -> list[str]:
    """The gated models that must be cached for the offline pod to run.

    Excludes ``gated_dependencies`` (EULA-only siblings the community-1 pipeline
    never loads offline), so "models present" reflects what actually has to be
    staged - not a model that is never pulled. See ``recipes.all_model_ids``.
    """
    from meeting_scribe.recipes import all_model_ids

    return all_model_ids(include_shared=True, gated_only=True, include_gated_dependencies=False)


def _offline_models_present() -> bool:
    """True when every offline-required gated model is cached (else False, incl.
    the empty set - nothing to run means not ready)."""
    required = _offline_required_gated_ids()
    return all(_model_cached(m) for m in required) if required else False


def _hf_cache_root() -> Path:
    return paths.hf_hub_cache_dir()


def _model_cached(model_id: str) -> bool:
    """True if the repo snapshot dir exists in the local HF cache."""
    safe = "models--" + model_id.replace("/", "--")
    return (_hf_cache_root() / safe).is_dir()


def _token_set() -> bool:
    from meeting_scribe.infra import deployment

    if deployment.get_hf_token():
        return True
    # On k3s the token may live only in the values overlay.
    overlay = deployment.read_k3s_overlay()
    return bool((overlay.get("huggingface") or {}).get("token"))


# ── status ───────────────────────────────────────────────────────


@router.get("/api/admin/diarization")
async def get_diarization(request: Request) -> JSONResponse:
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    from meeting_scribe import runtime_config
    from meeting_scribe.infra import deployment
    from meeting_scribe.runtime import state

    # The runtime-config knob is the authoritative source of truth (the web
    # toggle / CLI write it); ServerConfig is only a boot fallback. The running
    # process hot-reloads it, so ``enabled`` and ``runtime_enabled`` are one
    # truth now - no ``restart_required``.
    static_default = (
        bool(getattr(state.config, "diarize_enabled", False)) if state.config else False
    )
    enabled = bool(runtime_config.get("diarize_enabled", static_default))
    gated = _gated_model_ids()
    return JSONResponse(
        {
            "deployment_mode": deployment.deployment_mode(),
            "enabled": enabled,
            "runtime_enabled": enabled,
            "token_set": _token_set(),
            "models_present": _offline_models_present(),
            "gated_models": [
                {"id": m, "url": f"https://huggingface.co/{m}", "cached": _model_cached(m)}
                for m in gated
            ],
            "add_models": dict(_add_models_state),
            "enable": dict(_enable_state),
        }
    )


# ── token (validate-then-persist) ────────────────────────────────


@router.post("/api/admin/diarization/token")
async def post_diarization_token(request: Request) -> JSONResponse:
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except ValueError, RuntimeError:
        return _bad_request("body must be JSON")
    if not isinstance(body, dict):
        return _bad_request("body must be a JSON object")
    token = body.get("token")
    force = bool(body.get("force"))
    if not isinstance(token, str) or not token.strip():
        return _bad_request("token must be a non-empty string")
    token = token.strip()

    from meeting_scribe.hf_preflight import validate_hf_access

    gated = _gated_model_ids()
    # Validate BEFORE persisting - a bad/unaccepted token must never replace a
    # working one. Network call → off the event loop.
    report = await asyncio.to_thread(validate_hf_access, token, gated)

    results = [
        {"id": r.model_id, "status": r.status.value, "detail": r.detail, "url": r.url}
        for r in report.results
    ]
    if not report.ok and not (force and report.has_only_network_failures):
        return JSONResponse(
            {
                "ok": False,
                "account": report.whoami,
                "results": results,
                "message": "token/EULA validation failed; accept the model EULAs or fix the token",
            },
            status_code=422,
        )

    # Persist to the mode-appropriate sink. Token value never echoed. On k3s,
    # hold the cross-process lock so a concurrent enable/add-models overlay
    # write can't drop the token (read-merge-write race).
    from meeting_scribe.infra import deployment

    if deployment.is_k3s_mode():
        with deployment.overlay_helm_lock():
            deployment.write_k3s_overlay({"huggingface": {"token": token}})
    else:
        deployment.set_env_var("HF_TOKEN", token)

    return JSONResponse(
        {
            "ok": True,
            "account": report.whoami,
            "results": results,
            "warning": (
                "network unverified - token saved without confirming EULA"
                if (force and report.has_only_network_failures)
                else None
            ),
        }
    )


# ── enable toggle (async deploy/teardown, hot-reload) ────────────


async def _run_enable(enabled: bool) -> None:
    """Deploy (enable) or tear down (disable) diarization, then hot-reload.

    Enable: helm-deploy the pyannote pod + commit the runtime-config knobs, then
    reconcile in-process so the backend connects to the now-Ready pod.
    Disable: flip the knob off + reconcile (stop the backend), then helm-tear
    down the pod to free VRAM - deferred if a full-audio job holds the in-use
    lease. On a teardown failure the helper restores the enabled truth and we
    re-reconcile so the backend comes back up rather than leaving it stopped.
    """
    global _enable_state
    from meeting_scribe import runtime_config
    from meeting_scribe.infra import deployment
    from meeting_scribe.runtime.init import reconcile_diarization

    verb = "Deploying" if enabled else "Stopping"
    _enable_state = {
        "state": "running",
        "message": f"{verb} diarization…",
        "enabled": enabled,
        "updated_at": _now(),
    }
    try:
        if enabled:
            await asyncio.to_thread(deployment.apply_diarization_enable)
            await reconcile_diarization()
            msg = "diarization enabled"
        else:
            runtime_config.instance().set("diarize_enabled", False)
            await reconcile_diarization()  # stop the in-process backend first
            try:
                torn_down = await asyncio.to_thread(deployment.apply_diarization_disable_teardown)
            except Exception:
                # Teardown failed; the helper restored diarize_enabled=True, so
                # bring the backend back up rather than leaving it half-stopped.
                await reconcile_diarization()
                raise
            msg = (
                "diarization disabled; pod removed (GPU memory freed)"
                if torn_down
                else "diarization disabled; pod teardown deferred (a full-audio "
                "diarization job is still running - it will free automatically)"
            )
        _enable_state = {
            "state": "done",
            "message": msg,
            "enabled": enabled,
            "updated_at": _now(),
        }
    except Exception as exc:
        logger.exception("diarization enable/disable failed")
        _enable_state = {
            "state": "error",
            "message": f"{type(exc).__name__}: {exc}",
            "enabled": enabled,
            "updated_at": _now(),
        }


@router.post("/api/admin/diarization/enable")
async def post_diarization_enable(request: Request) -> JSONResponse:
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    try:
        body = await request.json()
    except ValueError, RuntimeError:
        return _bad_request("body must be JSON")
    if not isinstance(body, dict) or not isinstance(body.get("enabled"), bool):
        return _bad_request("body must be {enabled: bool}")
    enabled = body["enabled"]

    global _enable_task
    if _enable_op_in_flight():
        return _bad_request("a diarization enable/disable op is already in progress", code=409)
    if _models_op_in_flight():
        return _bad_request("an add-models run is in progress; try again shortly", code=409)

    from meeting_scribe.infra import deployment

    _enable_task = asyncio.create_task(_run_enable(enabled))
    return JSONResponse(
        {"state": "running", "enabled": enabled, "deployment_mode": deployment.deployment_mode()},
        status_code=202,
    )


@router.get("/api/admin/diarization/enable/status")
async def get_enable_status(request: Request) -> JSONResponse:
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    return JSONResponse(dict(_enable_state))


# ── add gated models (long-running, 202 + poll) ──────────────────


async def _run_add_models(token: str, model_ids: list[str]) -> None:
    global _add_models_state
    _add_models_state = {
        "state": "running",
        "message": f"downloading {len(model_ids)} gated model(s)",
        "models": model_ids,
        "updated_at": _now(),
    }
    try:
        from meeting_scribe.infra import deployment

        if deployment.is_k3s_mode():
            # k3s: Helm (sole Secret owner) rolls the pyannote pod, which pulls
            # the gated model. Implemented in the k3s phase.
            await asyncio.to_thread(_k3s_add_models, token)
        else:
            from meeting_scribe.infra.containers import pull_models
            from meeting_scribe.infra.local import LocalRunner

            await asyncio.to_thread(pull_models, LocalRunner(), model_ids, hf_token=token)
        _add_models_state = {
            "state": "done",
            "message": "diarization models ready",
            "models": model_ids,
            "updated_at": _now(),
        }
    except Exception as exc:  # surface any failure to the UI status
        logger.exception("add-models failed")
        _add_models_state = {
            "state": "error",
            "message": f"{type(exc).__name__}: {exc}",
            "models": model_ids,
            "updated_at": _now(),
        }


def _k3s_add_models(token: str) -> None:
    """k3s add-models: persist token + pyannote.enabled to the overlay, helm upgrade.

    Helm is the sole writer of the ``-hf-token`` Secret (fed from the overlay),
    so the token never touches argv. The pyannote pod then pulls the gated
    model. Raises on a non-zero ``helm upgrade``.
    """
    from meeting_scribe.infra import deployment

    # Hold the cross-process lock across the overlay write + helm upgrade so a
    # concurrent enable/token write can't lose keys or race a second helm op.
    with deployment.overlay_helm_lock():
        deployment.write_k3s_overlay(
            {"huggingface": {"token": token}, "pyannote": {"enabled": True}}
        )
        rc, output = deployment.helm_upgrade()
    if rc != 0:
        raise RuntimeError(f"helm upgrade failed (rc={rc}): {output.strip()[:300]}")


@router.post("/api/admin/diarization/add-models")
async def post_add_models(request: Request) -> JSONResponse:
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    global _add_models_task
    if _models_op_in_flight():
        return _bad_request("an add-models run is already in progress", code=409)
    if _enable_op_in_flight():
        return _bad_request(
            "a diarization enable/disable op is in progress; try again shortly", code=409
        )

    from meeting_scribe.infra import deployment

    token = deployment.get_hf_token() or (
        (deployment.read_k3s_overlay().get("huggingface") or {}).get("token")
    )
    if not token:
        return _bad_request("no HuggingFace token configured; validate a token first", code=400)
    model_ids = _gated_model_ids()
    if not model_ids:
        return _bad_request("no gated models defined in recipes", code=400)

    _add_models_task = asyncio.create_task(_run_add_models(token, model_ids))
    return JSONResponse({"state": "running", "models": model_ids}, status_code=202)


@router.get("/api/admin/diarization/add-models/status")
async def get_add_models_status(request: Request) -> JSONResponse:
    deny = _require_admin_response(request)
    if deny is not None:
        return deny
    return JSONResponse(dict(_add_models_state))
