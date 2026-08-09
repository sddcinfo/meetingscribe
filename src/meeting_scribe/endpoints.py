"""Shared backend-endpoint resolution for the app and the standalone tooling.

Backend endpoints default to the chart-pinned ClusterIP constants
(:mod:`meeting_scribe.cluster_ips`), so the app and standalone tooling agree
without any env plumbing. ``SCRIBE_*_URL`` env vars / ``.env`` lines and the
``runtime_config`` URL knobs remain supported as explicit MANUAL overrides
(experiments, rollbacks); nothing writes them automatically.

Precedence:
  * translate : ``runtime_config['translate_url']`` (manual hot-reload
    override) → caller's static value / env override → pinned constant.
  * asr / tts : caller's static value / env override → pinned constant.
  * diarize : ``runtime_config['diarize_enabled']`` (the authoritative
    web-toggle knob, persisted to ``runtime-config.json`` and readable
    cross-process) gates; URL is ``runtime_config['diarize_url']`` (manual
    override) → env override → pinned constant. Returns ``None`` when
    disabled, so tooling skips diarize instead of dialing a dead endpoint.
"""

from __future__ import annotations

from meeting_scribe.config import ServerConfig, load_deployment_env


def _load_dotenv() -> None:
    """Load the repo ``.env`` for keys not already set, via the SINGLE canonical
    loader. Kept as a thin shim (a test monkeypatches this name) so its semantics,
    setdefault AND the pytest-skip that keeps the suite hermetic, can never drift
    from config.load_deployment_env. Previously this was a second hand-rolled
    parser that did NOT skip under pytest, so the test suite could pick up the
    real repo .env (secrets/overrides)."""
    load_deployment_env()


def _cfg() -> ServerConfig:
    _load_dotenv()
    return ServerConfig.from_env()


def resolve_translate_url(static: str | None = None) -> str:
    """Live-translation endpoint, resolved exactly as the running app does.

    ``runtime_config['translate_url']`` (the hot-reload rollback knob) wins;
    then ``static`` (the caller's ``ServerConfig.translate_vllm_url``) when
    provided; otherwise the ``.env``/config value, falling back to localhost.
    The app passes its ``static`` so behavior is bit-identical; standalone
    tools pass nothing and get full ``.env``-backed resolution.
    """
    from meeting_scribe import runtime_config

    override = runtime_config.get("translate_url")
    if override:
        return str(override)
    if static is not None:
        return static
    return _cfg().translate_vllm_url


def resolve_asr_url(static: str | None = None) -> str:
    """ASR vLLM endpoint (``static`` override, else ``.env``/config)."""
    return static if static is not None else _cfg().asr_vllm_url


def resolve_tts_url(static: str | None = None) -> str:
    """TTS vLLM endpoint (``static`` override, else ``.env``/config)."""
    return static if static is not None else _cfg().tts_vllm_url


def resolve_diarize_enabled() -> bool:
    """Whether diarization is on, per the authoritative runtime-config knob.

    The web Settings toggle / ``diarization enable`` persist ``diarize_enabled``
    to ``runtime-config.json``; this is readable in any process, so standalone
    tooling (health, validate) reflects the live toggle, not the boot env.
    Falls back to ``ServerConfig.diarize_enabled`` when the knob is unset.
    """
    from meeting_scribe import runtime_config

    return bool(runtime_config.get("diarize_enabled", _cfg().diarize_enabled))


def resolve_diarize_url() -> str | None:
    """Diarize endpoint, or ``None`` when diarization is disabled.

    The endpoint is the chart-pinned ClusterIP constant (via the config
    default); the ``diarize_url`` runtime-config knob is a manual override
    that nothing writes automatically. Returns ``None`` when disabled, so
    tooling skips diarize instead of dialing a dead endpoint.
    """
    from meeting_scribe import runtime_config

    if not resolve_diarize_enabled():
        return None
    override = runtime_config.get("diarize_url")
    if override:
        return str(override)
    return _cfg().diarize_url


def resolve_tts_enabled() -> bool:
    """Whether TTS output is on, per the authoritative ``tts_enabled`` setting.

    The web Settings toggle / ``audio tts`` persist ``tts_enabled`` to the
    settings override (operator intent). Reading it here lets standalone
    tooling (health, validate, the E2E flow) reflect that intent and skip TTS
    rather than probing a backend the operator turned off. Defaults to False
    (TTS off) when unset, matching the runtime gate in ``local_sink``.
    """
    from meeting_scribe.audio.local_sink import SETTINGS_TTS_ENABLED
    from meeting_scribe.server_support.settings_store import _load_settings_override

    return bool(_load_settings_override().get(SETTINGS_TTS_ENABLED, False))
