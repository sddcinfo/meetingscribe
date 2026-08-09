"""Unit tests for the shared backend-endpoint resolver (k3s migration).

Validates the resolution precedence the app and standalone tooling share, and
the diarize gate that neutralizes the stale checked-in localhost default.
"""

from __future__ import annotations

import pytest

from meeting_scribe import endpoints


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # Don't read the real repo .env; drive resolution purely from os.environ.
    monkeypatch.setattr(endpoints, "_load_dotenv", lambda: None)
    # A stray SCRIBE_PROFILE would pull profile defaults and mask our env.
    monkeypatch.delenv("SCRIBE_PROFILE", raising=False)
    for var in (
        "SCRIBE_TRANSLATE_VLLM_URL",
        "SCRIBE_ASR_VLLM_URL",
        "SCRIBE_TTS_VLLM_URL",
        "SCRIBE_DIARIZE",
        "SCRIBE_DIARIZE_URL",
    ):
        monkeypatch.delenv(var, raising=False)
    # Default: no runtime-config override - get() returns the caller's default
    # (so diarize resolution falls through to the env-derived ServerConfig).
    monkeypatch.setattr("meeting_scribe.runtime_config.get", lambda _key, _default=None: _default)


def _set_runtime(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    monkeypatch.setattr(
        "meeting_scribe.runtime_config.get",
        lambda key, default=None: value if key == "translate_url" else default,
    )


def test_translate_runtime_override_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_runtime(monkeypatch, "http://runtime:8010")
    monkeypatch.setenv("SCRIBE_TRANSLATE_VLLM_URL", "http://env:8010")
    # Even with a static passed, the live runtime override takes precedence.
    assert endpoints.resolve_translate_url("http://static:8010") == "http://runtime:8010"


def test_translate_static_beats_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCRIBE_TRANSLATE_VLLM_URL", "http://env:8010")
    assert endpoints.resolve_translate_url("http://static:8010") == "http://static:8010"


def test_translate_env_when_no_override_no_static(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCRIBE_TRANSLATE_VLLM_URL", "http://192.0.2.10:8010")
    assert endpoints.resolve_translate_url() == "http://192.0.2.10:8010"


def test_asr_tts_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCRIBE_ASR_VLLM_URL", "http://10.111.204.16:8003")
    monkeypatch.setenv("SCRIBE_TTS_VLLM_URL", "http://10.108.111.108:8002")
    assert endpoints.resolve_asr_url() == "http://10.111.204.16:8003"
    assert endpoints.resolve_tts_url() == "http://10.108.111.108:8002"


def test_diarize_disabled_returns_none_despite_localhost_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The exact root-cause case: SCRIBE_DIARIZE=false but the stale checked-in
    # SCRIBE_DIARIZE_URL=localhost:8001 is still present → must resolve to None,
    # NOT the dead localhost endpoint.
    monkeypatch.setenv("SCRIBE_DIARIZE", "false")
    monkeypatch.setenv("SCRIBE_DIARIZE_URL", "http://localhost:8001")
    assert endpoints.resolve_diarize_url() is None


def test_diarize_pinned_default(monkeypatch: pytest.MonkeyPatch, appliance_profile) -> None:
    # When enabled with no override anywhere, the chart-pinned constant is used.
    # ``K3S_DIARIZE_URL`` is the gb10 ClusterIP; the linux-server profile's
    # last-resort default is loopback (a different cluster's CIDR is dead there),
    # so this "chart-pinned default" contract is gb10's - pin the appliance.
    from meeting_scribe import cluster_ips

    monkeypatch.setenv("SCRIBE_DIARIZE", "true")
    assert endpoints.resolve_diarize_url() == cluster_ips.K3S_DIARIZE_URL


def test_diarize_env_override_wins_over_pin(monkeypatch: pytest.MonkeyPatch) -> None:
    # A SCRIBE_DIARIZE_URL env line is an explicit manual override of the pin.
    monkeypatch.setenv("SCRIBE_DIARIZE", "true")
    monkeypatch.setenv("SCRIBE_DIARIZE_URL", "http://10.96.0.9:8001")
    assert endpoints.resolve_diarize_url() == "http://10.96.0.9:8001"


def test_diarize_runtime_config_wins_over_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # The authoritative web toggle (runtime-config) overrides the boot env, so
    # standalone tooling (health, validate) reflects the live state; a manually
    # set diarize_url knob outranks both the env line and the pinned constant.
    monkeypatch.setenv("SCRIBE_DIARIZE", "false")  # stale boot env
    knobs = {"diarize_enabled": True, "diarize_url": "http://10.96.0.99:8001"}
    monkeypatch.setattr(
        "meeting_scribe.runtime_config.get",
        lambda key, default=None: knobs.get(key, default),
    )
    assert endpoints.resolve_diarize_enabled() is True
    assert endpoints.resolve_diarize_url() == "http://10.96.0.99:8001"


def test_diarize_runtime_disabled_overrides_enabled_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCRIBE_DIARIZE", "true")  # stale boot env says on
    monkeypatch.setattr(
        "meeting_scribe.runtime_config.get",
        lambda key, default=None: False if key == "diarize_enabled" else default,
    )
    assert endpoints.resolve_diarize_enabled() is False
    assert endpoints.resolve_diarize_url() is None
