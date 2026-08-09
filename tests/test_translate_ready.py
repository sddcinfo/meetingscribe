"""WS1b: default bring-up of the shared translate vLLM backend + queue.

``ensure_translate_backend_ready`` makes translate bring-up the default: scale
the shared ``autosre-vllm-local`` deployment up (prod only), build the in-process
backend client, and create the queue the live pipeline submits to. These pin the
contract:

* readiness needs BOTH the backend client and the queue (endpoint health alone is
  not enough - the pipeline only enqueues through ``state.translation_queue``);
* a warm backend is never re-initialised (idempotent no-op);
* a scaled-to-0 deployment is scaled up, then the backend + queue are built;
* concurrent callers coalesce (singleflight) so init runs once;
* a dev sidecar never mutates the shared deployment (no scale).
"""

from __future__ import annotations

import asyncio

import pytest

import meeting_scribe.k3s._core as k3s_core
import meeting_scribe.runtime.gpu_admission as gpu_admission
import meeting_scribe.runtime.init as rt_init
import meeting_scribe.runtime.translate_ready as tr
import meeting_scribe.translation.queue as queue_mod
from meeting_scribe.config import ServerConfig
from meeting_scribe.runtime import state


class _FakeBackend:
    pass


class _FakeQueue:
    """Stands in for TranslationQueue so no real worker tasks spin up."""

    def __init__(self, **_kwargs) -> None:
        self.started_with = None

    async def start(self, backend) -> None:
        self.started_with = backend


@pytest.fixture
def env(monkeypatch):
    """Fresh state.config + cleared backend/queue + reset singleflight globals."""
    monkeypatch.setattr(state, "config", ServerConfig(), raising=False)
    monkeypatch.setattr(state, "translate_backend", None, raising=False)
    monkeypatch.setattr(state, "translation_queue", None, raising=False)
    monkeypatch.setattr(tr, "_lock_obj", None, raising=False)
    monkeypatch.setattr(tr, "_bringup_task", None, raising=False)
    # Prod by default; the dev-guard test overrides this.
    monkeypatch.setattr(gpu_admission, "dev_no_backend_recovery", lambda: False)
    monkeypatch.setattr(queue_mod, "TranslationQueue", _FakeQueue)

    scale_calls: list[tuple] = []

    def _fake_scale(namespace, name, replicas=1):
        scale_calls.append((namespace, name, replicas))
        return True, f"scaled {namespace}/{name}"

    monkeypatch.setattr(k3s_core, "scale_deploy_up", _fake_scale)

    init_calls: list[int] = []

    async def _fake_init(default_pair=("en", "ja")):
        init_calls.append(1)
        state.translate_backend = _FakeBackend()

    monkeypatch.setattr(rt_init, "init_translation", _fake_init)

    return type("Env", (), {"scale_calls": scale_calls, "init_calls": init_calls})


def test_noop_when_backend_and_queue_present(env) -> None:
    state.translate_backend = _FakeBackend()
    state.translation_queue = _FakeQueue()
    assert asyncio.run(tr.ensure_translate_backend_ready()) is True
    # A warm backend is never re-initialised or re-scaled.
    assert env.init_calls == []
    assert env.scale_calls == []


def test_scales_then_builds_backend_and_queue(env) -> None:
    assert asyncio.run(tr.ensure_translate_backend_ready()) is True
    assert env.scale_calls == [("autosre", "autosre-vllm-local", 1)]
    assert env.init_calls == [1]
    assert isinstance(state.translate_backend, _FakeBackend)
    assert isinstance(state.translation_queue, _FakeQueue)
    assert state.translation_queue.started_with is state.translate_backend


def test_builds_queue_when_backend_present_but_queue_missing(env) -> None:
    # Endpoint-healthy backend with NO queue is NOT ready: the pipeline submits
    # only through the queue. ensure must build the queue without re-initialising.
    state.translate_backend = _FakeBackend()
    assert tr.translate_ready() is False
    assert asyncio.run(tr.ensure_translate_backend_ready()) is True
    assert env.init_calls == []  # backend already present, no re-init
    assert isinstance(state.translation_queue, _FakeQueue)


def test_singleflight_coalesces_concurrent_callers(env, monkeypatch) -> None:
    # A slow init lets the second caller pile up on the lock; it must see the
    # finished result and not init a second time.
    async def _slow_init(default_pair=("en", "ja")):
        env.init_calls.append(1)
        await asyncio.sleep(0.05)
        state.translate_backend = _FakeBackend()

    monkeypatch.setattr(rt_init, "init_translation", _slow_init)

    async def _race():
        return await asyncio.gather(
            tr.ensure_translate_backend_ready(),
            tr.ensure_translate_backend_ready(),
        )

    results = asyncio.run(_race())
    assert results == [True, True]
    assert env.init_calls == [1]  # init ran exactly once
    assert env.scale_calls == [("autosre", "autosre-vllm-local", 1)]  # scaled once


def test_dev_sidecar_never_scales_shared_deploy(env, monkeypatch) -> None:
    monkeypatch.setattr(gpu_admission, "dev_no_backend_recovery", lambda: True)
    assert asyncio.run(tr.ensure_translate_backend_ready()) is True
    # The in-process backend + queue still build (dev shares the deployment),
    # but the deployment itself is never mutated from a sidecar.
    assert env.scale_calls == []
    assert env.init_calls == [1]
    assert isinstance(state.translation_queue, _FakeQueue)


def test_disabled_translate_is_noop(env, monkeypatch) -> None:
    monkeypatch.setattr(state.config, "translate_enabled", False)
    assert asyncio.run(tr.ensure_translate_backend_ready()) is False
    assert env.init_calls == []
    assert env.scale_calls == []


def test_translate_ready_requires_both(env) -> None:
    assert tr.translate_ready() is False
    state.translate_backend = _FakeBackend()
    assert tr.translate_ready() is False  # backend alone is not enough
    state.translation_queue = _FakeQueue()
    assert tr.translate_ready() is True
