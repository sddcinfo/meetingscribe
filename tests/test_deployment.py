"""``infra.deployment`` - mode detection, atomic .env writes, k3s overlay."""

from __future__ import annotations

from pathlib import Path

import pytest

from meeting_scribe.infra import deployment


@pytest.fixture
def repo(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(deployment, "REPO_ROOT", tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.delenv("HF_TOKEN", raising=False)
    return tmp_path


# ── atomic .env replace-or-insert (the load-bearing fix) ─────────


def test_set_env_var_replaces_existing_line(repo):
    (repo / ".env").write_text("# header\nSCRIBE_DIARIZE=false\nOTHER=1\n")
    deployment.set_env_var("SCRIBE_DIARIZE", "true")
    text = (repo / ".env").read_text()
    # Exactly one SCRIBE_DIARIZE line, now true; other lines preserved.
    assert text.count("SCRIBE_DIARIZE=") == 1
    assert "SCRIBE_DIARIZE=true" in text
    assert "OTHER=1" in text and "# header" in text
    assert deployment.read_env()["SCRIBE_DIARIZE"] == "true"


def test_set_env_var_inserts_when_absent(repo):
    (repo / ".env").write_text("OTHER=1\n")
    deployment.set_env_var("HF_TOKEN", "hf_abc")
    assert deployment.read_env()["HF_TOKEN"] == "hf_abc"


def test_set_env_var_creates_file_0600(repo):
    deployment.set_env_var("SCRIBE_DIARIZE", "true")
    env = repo / ".env"
    assert env.exists()
    assert (env.stat().st_mode & 0o777) == 0o600


def test_set_env_var_rejects_bad_key(repo):
    with pytest.raises(ValueError):
        deployment.set_env_var("BAD=KEY", "x")


# ── mode detection ───────────────────────────────────────────────


def test_is_k3s_mode_always_true(repo):
    # k3s is the only backend runtime - Docker/compose was eradicated.
    (repo / ".env").write_text("SCRIBE_ASR_VLLM_URL=http://10.43.0.5:8003\n")
    assert deployment.is_k3s_mode() is True
    assert deployment.deployment_mode() == "k3s"


def test_is_k3s_mode_true_regardless_of_env(repo):
    # No localhost/compose fallback exists anymore - always k3s.
    (repo / ".env").write_text("SCRIBE_ASR_VLLM_URL=http://127.0.0.1:8003\n")
    assert deployment.is_k3s_mode() is True
    assert deployment.deployment_mode() == "k3s"


# ── HF token resolution ──────────────────────────────────────────


def test_get_hf_token_prefers_env(repo, monkeypatch):
    (repo / ".env").write_text("HF_TOKEN=from_dotenv\n")
    monkeypatch.setenv("HF_TOKEN", "from_env")
    assert deployment.get_hf_token() == "from_env"


def test_get_hf_token_falls_back_to_dotenv(repo):
    (repo / ".env").write_text("HF_TOKEN=from_dotenv\n")
    assert deployment.get_hf_token() == "from_dotenv"


# ── k3s values overlay (persistent, deep-merged) ─────────────────


def test_k3s_overlay_merge_and_perms(repo):
    deployment.write_k3s_overlay({"huggingface": {"token": "hf_x"}})
    deployment.write_k3s_overlay({"pyannote": {"enabled": True}})
    overlay = deployment.read_k3s_overlay()
    # Deep-merge keeps both top-level keys.
    assert overlay["huggingface"]["token"] == "hf_x"
    assert overlay["pyannote"]["enabled"] is True
    assert (deployment.k3s_overlay_file().stat().st_mode & 0o777) == 0o600


def test_k3s_overlay_absent_is_empty(repo):
    assert deployment.read_k3s_overlay() == {}


# ── k3s helm upgrade (token off argv) ────────────────────────────


def test_helm_upgrade_keeps_token_off_argv(repo, monkeypatch):
    import types

    deployment.write_k3s_overlay(
        {"huggingface": {"token": "hf_SECRET_TOKEN"}, "pyannote": {"enabled": True}}
    )
    captured = {}

    def fake_run(argv, **kw):
        captured["argv"] = argv
        return types.SimpleNamespace(returncode=0, stdout="release upgraded", stderr="")

    monkeypatch.setattr(deployment.subprocess, "run", fake_run)
    rc, _out = deployment.helm_upgrade(timeout=5)
    assert rc == 0
    argv = captured["argv"]
    joined = " ".join(argv)
    # The token lives ONLY inside the 0600 overlay (passed by path), never argv.
    assert "hf_SECRET_TOKEN" not in joined
    assert "--set" not in argv  # never --set the token
    assert deployment.K3S_RELEASE in argv
    assert str(deployment.k3s_overlay_file()) in argv


# ── diarization deploy helpers (authoritative, transactional) ────


@pytest.fixture
def isolated_rc(repo, monkeypatch):
    """Install a fresh runtime-config singleton backed by a tmp file."""
    from meeting_scribe import runtime_config as rc

    fresh = rc._RuntimeConfig(path=repo / "runtime-config.json")
    rc.install_singleton(fresh)
    return fresh


def test_pyannote_cluster_url(repo):
    # Derived from the release name so it can't drift from the rendered Service.
    assert deployment.pyannote_cluster_url() == "http://meeting-scribe-pyannote:8001"


def test_ensure_overlay_token_backfills_from_env(repo, monkeypatch):
    monkeypatch.setenv("HF_TOKEN", "hf_fromenv")
    assert (deployment.read_k3s_overlay().get("huggingface") or {}).get("token") is None
    assert deployment.ensure_overlay_token() is True
    assert deployment.read_k3s_overlay()["huggingface"]["token"] == "hf_fromenv"


def test_ensure_overlay_token_noop_when_present(repo, monkeypatch):
    # Already-set overlay token is authoritative; the env backfill must not clobber it.
    deployment.write_k3s_overlay({"huggingface": {"token": "hf_existing"}})
    monkeypatch.setenv("HF_TOKEN", "hf_other")
    assert deployment.ensure_overlay_token() is False
    assert deployment.read_k3s_overlay()["huggingface"]["token"] == "hf_existing"


def test_ensure_overlay_token_noop_when_unavailable(repo, monkeypatch):
    monkeypatch.delenv("HF_TOKEN", raising=False)
    assert deployment.ensure_overlay_token() is False
    assert (deployment.read_k3s_overlay().get("huggingface") or {}).get("token") is None


def test_apply_diarization_enable_backfills_token_into_overlay(repo, isolated_rc, monkeypatch):
    # The toggle path renders the token from the overlay only; enabling must
    # backfill it from .env/env so a helm render never drops a token we have.
    monkeypatch.setattr(deployment, "helm_upgrade", lambda **kw: (0, "upgraded"))
    monkeypatch.setattr(deployment, "diarization_models_present", lambda: (True, []))
    monkeypatch.setenv("HF_TOKEN", "hf_backfill")
    deployment.apply_diarization_enable()
    ovl = deployment.read_k3s_overlay()
    assert ovl["huggingface"]["token"] == "hf_backfill"
    assert ovl["pyannote"]["enabled"] is True


def test_apply_diarization_enable_commits_after_helm(repo, isolated_rc, monkeypatch):
    monkeypatch.setattr(deployment, "helm_upgrade", lambda **kw: (0, "upgraded"))
    # Models present (the local-presence gate).
    monkeypatch.setattr(deployment, "diarization_models_present", lambda: (True, []))
    deployment.apply_diarization_enable()
    # Overlay flipped on + runtime-config committed (only after helm success).
    assert deployment.read_k3s_overlay()["pyannote"]["enabled"] is True
    assert isolated_rc.get("diarize_enabled") is True
    # The endpoint is the chart-pinned constant: the diarize_url knob stays a
    # never-auto-written manual override.
    assert isolated_rc.get("diarize_url") is None


def test_diarization_models_present_ignores_eula_only_dependency(repo, monkeypatch):
    """The real preflight passes when the offline-runtime model (community-1) is
    cached, even though the EULA-only segmentation-3.0 sibling is NOT - it is
    never staged and never loaded offline. This is the regression that blocked
    enabling diarization on every box after the gate started gating on it."""
    from meeting_scribe import paths

    cache = repo / "hf"
    (cache / "models--pyannote--speaker-diarization-community-1").mkdir(parents=True)
    # segmentation-3.0 deliberately absent.
    monkeypatch.setattr(paths, "hf_hub_cache_dir", lambda: cache)

    ok, missing = deployment.diarization_models_present()
    assert ok is True
    assert missing == []


def test_diarization_models_present_missing_runtime_model(repo, monkeypatch):
    """It still fails when the actual runtime model (community-1) is absent."""
    from meeting_scribe import paths

    cache = repo / "hf"
    cache.mkdir(parents=True)
    monkeypatch.setattr(paths, "hf_hub_cache_dir", lambda: cache)

    ok, missing = deployment.diarization_models_present()
    assert ok is False
    assert "pyannote/speaker-diarization-community-1" in missing
    assert "pyannote/segmentation-3.0" not in missing


def test_apply_diarization_enable_refuses_when_models_absent(repo, isolated_rc, monkeypatch):
    # The gate: local models absent → HelmError, no helm op, no runtime-config write.
    called = {"helm": 0}
    monkeypatch.setattr(deployment, "helm_upgrade", lambda **kw: called.__setitem__("helm", 1))
    monkeypatch.setattr(
        deployment, "diarization_models_present", lambda: (False, ["pyannote/segmentation-3.0"])
    )
    with pytest.raises(deployment.HelmError, match="not staged locally"):
        deployment.apply_diarization_enable()
    assert called["helm"] == 0
    assert isolated_rc.get("diarize_enabled") is None


def test_apply_diarization_enable_rolls_back_on_helm_failure(repo, isolated_rc, monkeypatch):
    # Seed a prior overlay so we can prove rollback restores it exactly.
    deployment.write_k3s_overlay({"huggingface": {"token": "keepme"}})
    monkeypatch.setattr(deployment, "helm_upgrade", lambda **kw: (1, "chart boom"))
    monkeypatch.setattr(deployment, "diarization_models_present", lambda: (True, []))
    with pytest.raises(deployment.HelmError):
        deployment.apply_diarization_enable()
    overlay = deployment.read_k3s_overlay()
    # Overlay rolled back: pyannote.enabled NOT left true; token preserved.
    assert not overlay.get("pyannote", {}).get("enabled")
    assert overlay["huggingface"]["token"] == "keepme"
    # runtime-config untouched on failure.
    assert isolated_rc.get("diarize_enabled") is None


def test_disable_teardown_restores_enabled_on_helm_failure(repo, isolated_rc, monkeypatch):
    # Pre-state: pod deployed, but caller already flipped the knob off.
    deployment.write_k3s_overlay({"pyannote": {"enabled": True}})
    monkeypatch.setattr(deployment, "helm_upgrade", lambda **kw: (1, "teardown boom"))
    with pytest.raises(deployment.HelmError):
        deployment.apply_diarization_disable_teardown()
    # Overlay restored to enabled=True; runtime-config restored so the caller's
    # re-reconcile brings the backend back up.
    assert deployment.read_k3s_overlay()["pyannote"]["enabled"] is True
    assert isolated_rc.get("diarize_enabled") is True


def test_enable_persists_deploy_intent_true(repo, isolated_rc, monkeypatch):
    # Enabling via the toggle must sync the durable deploy INTENT, so a later
    # provision/re-deploy (which resolves from the intent file) keeps it on.
    from meeting_scribe.runtime import diarization_target

    diarization_target.persist_intent(False)
    monkeypatch.setattr(deployment, "helm_upgrade", lambda **kw: (0, "ok"))
    monkeypatch.setattr(deployment, "diarization_models_present", lambda: (True, []))
    deployment.apply_diarization_enable()
    assert diarization_target.read_persisted_intent() is True


def test_disable_teardown_persists_deploy_intent_false(repo, isolated_rc, monkeypatch):
    from meeting_scribe.runtime import diarization_target

    diarization_target.persist_intent(True)
    deployment.write_k3s_overlay({"pyannote": {"enabled": True}})
    monkeypatch.setattr(deployment, "helm_upgrade", lambda **kw: (0, "torn down"))
    deployment.apply_diarization_disable_teardown()
    assert diarization_target.read_persisted_intent() is False


def test_disable_teardown_deferred_while_inuse_lease_held(repo, isolated_rc, monkeypatch):
    import fcntl
    import os

    helm_called = {"n": 0}

    def _count(**kw):
        helm_called["n"] += 1
        return (0, "")

    monkeypatch.setattr(deployment, "helm_upgrade", _count)
    deployment.write_k3s_overlay({"pyannote": {"enabled": True}})

    # Hold the in-use lease (as a full-audio diarization job would).
    path = deployment.diarize_inuse_lock_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_SH)
    try:
        torn_down = deployment.apply_diarization_disable_teardown()
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    # Deferred: pod left up, helm never called.
    assert torn_down is False
    assert helm_called["n"] == 0
    assert deployment.read_k3s_overlay()["pyannote"]["enabled"] is True


def test_overlay_helm_lock_is_exclusive(repo):
    import fcntl
    import os

    # While the lock is held, a second open-description can't take it.
    with deployment.overlay_helm_lock():
        other = os.open(str(deployment._overlay_lock_file()), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            with pytest.raises(OSError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(other)
