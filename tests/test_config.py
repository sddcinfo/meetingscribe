"""Tests for ServerConfig profiles and environment variable loading."""

from __future__ import annotations

from meeting_scribe import cluster_ips
from meeting_scribe.config import ServerConfig


class TestConfigDefaults:
    """GB10 production defaults."""

    def test_default_backend_mode(self):
        cfg = ServerConfig()
        assert cfg.backend_mode == "prod"

    def test_default_translate_backend(self):
        cfg = ServerConfig()
        assert cfg.translate_backend == "vllm"

    def test_default_diarize_disabled(self):
        # Default OFF: no pyannote pod is deployed on a fresh box, so the runtime
        # must not retry-storm a dead endpoint. Operator enables it (web/CLI).
        cfg = ServerConfig()
        assert cfg.diarize_enabled is False

    def test_default_name_extraction(self):
        cfg = ServerConfig()
        assert cfg.name_extraction_backend == "auto"


class TestGB10Profile:
    """GB10 production profile."""

    def test_gb10_profile_sets_prod_mode(self):
        cfg = ServerConfig.from_profile("gb10")
        assert cfg.backend_mode == "prod"

    def test_gb10_profile_diarize_off_by_default(self):
        # Even the GB10 profile ships diarization OFF - enabling is a runtime
        # toggle that deploys the pod, not a boot-time static default.
        cfg = ServerConfig.from_profile("gb10")
        assert cfg.diarize_enabled is False
        assert cfg.diarize_backend == "sortformer"

    def test_gb10_profile_uses_vllm(self):
        cfg = ServerConfig.from_profile("gb10")
        assert cfg.translate_backend == "vllm"
        # Backend defaults are the chart-pinned ClusterIP constants.
        assert cfg.translate_vllm_url == cluster_ips.K3S_TRANSLATE_URL

    def test_gb10_profile_uses_qwen3_asr(self):
        cfg = ServerConfig.from_profile("gb10")
        assert cfg.asr_model == "Qwen/Qwen3-ASR-1.7B"
        assert cfg.asr_vllm_url == cluster_ips.K3S_ASR_URL

    def test_gb10_profile_tts_url(self):
        cfg = ServerConfig.from_profile("gb10")
        assert cfg.tts_vllm_url == cluster_ips.K3S_TTS_URL

    def test_gb10_profile_diarize_url(self):
        cfg = ServerConfig.from_profile("gb10")
        assert cfg.diarize_url == cluster_ips.K3S_DIARIZE_URL

    def test_pinned_constants_have_no_localhost(self):
        # The old contract was "no localhost fallback"; its replacement is
        # "defaults are the pinned ClusterIPs and never loopback".
        for name in (
            "K3S_ASR_URL",
            "K3S_TTS_URL",
            "K3S_DIARIZE_URL",
            "K3S_TTS_TRIAL_URL",
            "K3S_TRANSLATE_URL",
        ):
            url = getattr(cluster_ips, name)
            assert "localhost" not in url and "127.0.0.1" not in url
            assert url.startswith("http://10.96.0.")

    def test_gb10_profile_env_override_sets_clusterip(self):
        # A SCRIBE_*_URL env var stays an explicit manual override.
        import os
        from unittest import mock

        with mock.patch.dict(os.environ, {"SCRIBE_TRANSLATE_VLLM_URL": "http://10.109.6.230:8010"}):
            cfg = ServerConfig.from_profile("gb10")
        assert cfg.translate_vllm_url == "http://10.109.6.230:8010"

    def test_gb10_profile_auto_name_extraction(self):
        cfg = ServerConfig.from_profile("gb10")
        assert cfg.name_extraction_backend == "auto"

    def test_gb10_profile_binds_all_interfaces(self):
        cfg = ServerConfig.from_profile("gb10")
        assert cfg.host == "0.0.0.0"

    def test_gb10_higher_translation_concurrency(self):
        cfg = ServerConfig.from_profile("gb10")
        assert cfg.translate_queue_concurrency == 4


class TestEnvOverrides:
    """Environment variable overrides.

    ``SCRIBE_PROFILE`` has a single authoritative reader: ``host_profile``, which
    reconciles it against the immutable hardware identity and is fail-closed
    (``SCRIBE_PROFILE=gb10`` on non-gb10 hardware RAISES, never elevates - see
    test_host_profile.py::test_env_cannot_elevate_to_gb10). ``ServerConfig.from_
    env`` does not read the var independently; it takes the resolved profile from
    ``get_host_profile().name``. So a test that wants the gb10 ServerConfig
    profile must make the gb10 profile legitimate by faking gb10 hardware
    (``appliance_profile``, the identity seam), not by forcing the env var onto
    whatever box runs the suite. With the seam pinned, ``SCRIBE_PROFILE=gb10``
    now AGREES with identity and exercises the honored-when-hardware-agrees path.
    """

    def test_profile_env_var(self, monkeypatch, appliance_profile):
        monkeypatch.setenv("SCRIBE_PROFILE", "gb10")
        cfg = ServerConfig.from_env()
        assert cfg.backend_mode == "prod"

    def test_env_overrides_profile(self, monkeypatch, appliance_profile):
        monkeypatch.setenv("SCRIBE_PROFILE", "gb10")
        monkeypatch.setenv("SCRIBE_TRANSLATE_BACKEND", "vllm")
        cfg = ServerConfig.from_env()
        # Profile sets vllm, env override also vllm
        assert cfg.translate_backend == "vllm"

    def test_gb10_host_env(self, monkeypatch):
        monkeypatch.setenv("SCRIBE_GB10_HOST", "192.168.1.100")
        cfg = ServerConfig.from_env()
        assert cfg.gb10_host == "192.168.1.100"

    def test_diarize_env(self, monkeypatch):
        monkeypatch.setenv("SCRIBE_DIARIZE", "true")
        cfg = ServerConfig.from_env()
        assert cfg.diarize_enabled is True

    def test_tts_vllm_url_env(self, monkeypatch):
        monkeypatch.setenv("SCRIBE_TTS_VLLM_URL", "http://gb10:8002")
        cfg = ServerConfig.from_env()
        assert cfg.tts_vllm_url == "http://gb10:8002"

    def test_name_extraction_env(self, monkeypatch):
        monkeypatch.setenv("SCRIBE_NAME_EXTRACTION", "llm")
        cfg = ServerConfig.from_env()
        assert cfg.name_extraction_backend == "llm"

    def test_slide_render_parallelism_default(self):
        cfg = ServerConfig.from_env()
        assert cfg.slide_render_parallelism == 4

    def test_slide_render_parallelism_env(self, monkeypatch):
        monkeypatch.setenv("SCRIBE_SLIDE_RENDER_PARALLELISM", "8")
        cfg = ServerConfig.from_env()
        assert cfg.slide_render_parallelism == 8

    def test_slide_render_parallelism_clamped_low(self, monkeypatch):
        monkeypatch.setenv("SCRIBE_SLIDE_RENDER_PARALLELISM", "0")
        cfg = ServerConfig.from_env()
        assert cfg.slide_render_parallelism == 1

    def test_slide_render_parallelism_clamped_high(self, monkeypatch):
        monkeypatch.setenv("SCRIBE_SLIDE_RENDER_PARALLELISM", "99")
        cfg = ServerConfig.from_env()
        assert cfg.slide_render_parallelism == 16


class TestCaptiveHttpPort:
    """``captive_http_port`` env-var resolution. The legacy
    ``SCRIBE_GUEST_PORT`` fallback was retired after one warning-
    release cycle - only ``SCRIBE_CAPTIVE_HTTP_PORT`` is honored now."""

    def test_default_is_80(self, monkeypatch):
        monkeypatch.delenv("SCRIBE_CAPTIVE_HTTP_PORT", raising=False)
        cfg = ServerConfig.from_env()
        assert cfg.captive_http_port == 80

    def test_new_env_wins(self, monkeypatch):
        monkeypatch.setenv("SCRIBE_CAPTIVE_HTTP_PORT", "8888")
        cfg = ServerConfig.from_env()
        assert cfg.captive_http_port == 8888

    def test_invalid_value_falls_back(self, monkeypatch):
        """Non-numeric value → default 80, no crash."""
        monkeypatch.setenv("SCRIBE_CAPTIVE_HTTP_PORT", "not-a-port")
        cfg = ServerConfig.from_env()
        assert cfg.captive_http_port == 80
