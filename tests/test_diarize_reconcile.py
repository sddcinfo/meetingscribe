"""Hot-reload diarization reconcile - the no-restart toggle proof.

``reconcile_diarization`` (wired into the SIGHUP handler) and the boot-time
``project_diarize_runtime_config`` are what make the authoritative web/CLI
toggle take effect on the running process without a restart:

  * projects the runtime-config truth onto ``state.config`` so the 10+ live
    readers of ``state.config.diarize_*`` stay consistent;
  * inits the backend when enabled+absent, stops+clears it when disabled.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from meeting_scribe import runtime_config as rc
from meeting_scribe.config import ServerConfig
from meeting_scribe.runtime import init as _init
from meeting_scribe.runtime import state


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    rc.install_singleton(rc._RuntimeConfig(path=tmp_path / "runtime-config.json"))
    monkeypatch.setattr(state, "config", ServerConfig.from_env())
    monkeypatch.setattr(state, "diarize_backend", None, raising=False)
    return state


def test_project_overwrites_config_from_runtime(env):
    rc.instance().set("diarize_enabled", False)
    rc.instance().set("diarize_url", "http://meeting-scribe-pyannote:8001")
    cfg = ServerConfig.from_env()
    cfg.diarize_enabled = True  # stale boot value
    _init.project_diarize_runtime_config(cfg)
    assert cfg.diarize_enabled is False
    assert cfg.diarize_url == "http://meeting-scribe-pyannote:8001"


def test_project_noop_when_unset(env):
    cfg = ServerConfig.from_env()
    before_enabled = cfg.diarize_enabled
    before_url = cfg.diarize_url
    _init.project_diarize_runtime_config(cfg)  # knob unset → fallback unchanged
    assert cfg.diarize_enabled == before_enabled
    assert cfg.diarize_url == before_url


def test_reconcile_inits_when_enabled_and_absent(env, monkeypatch):
    rc.instance().set("diarize_enabled", True)
    inited = {"n": 0}

    async def fake_init():
        inited["n"] += 1
        state.diarize_backend = object()

    monkeypatch.setattr(_init, "init_diarization", fake_init)
    asyncio.run(_init.reconcile_diarization())
    assert inited["n"] == 1
    assert state.diarize_backend is not None
    # state.config tracks the toggle.
    assert state.config.diarize_enabled is True


def test_reconcile_stops_when_disabled_and_present(env):
    rc.instance().set("diarize_enabled", False)
    stopped = {"n": 0}

    class FakeBackend:
        async def stop(self):
            stopped["n"] += 1

    state.diarize_backend = FakeBackend()
    asyncio.run(_init.reconcile_diarization())
    assert stopped["n"] == 1
    assert state.diarize_backend is None
    assert state.config.diarize_enabled is False


def test_reconcile_idempotent_when_already_converged(env, monkeypatch):
    rc.instance().set("diarize_enabled", True)
    state.diarize_backend = object()  # already up
    called = {"init": 0}

    async def fake_init():
        called["init"] += 1

    monkeypatch.setattr(_init, "init_diarization", fake_init)
    asyncio.run(_init.reconcile_diarization())
    # Already converged → no re-init, backend untouched.
    assert called["init"] == 0
    assert state.diarize_backend is not None
