"""Configuration for meeting-scribe server (GB10-only).

Backend selection, quotas, and runtime settings. All configurable
via environment variables with sensible defaults for GB10 production.

Backends:
    ASR:        Qwen3-ASR-1.7B via vLLM
    Translate:  the shared 35B coder/translate vLLM (served-model name is
                auto-detected; the quantization varies by deployed checkpoint)
    Diarize:    pyannote.audio
    TTS:        Qwen3-TTS via faster-qwen3-tts

Profiles:
    SCRIBE_PROFILE=gb10 sets all backends to GB10 production mode.
    Individual env vars override profile defaults.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from meeting_scribe import cluster_ips, paths

logger = logging.getLogger(__name__)

# Repo root - config.py lives at src/meeting_scribe/config.py.
PROJECT_ROOT = Path(__file__).resolve().parents[2]

# Keys the server's `start` path derives itself (bind host/port); the legacy
# .env carries stale values for these that crash startup if injected.
_LISTENER_OWNED = frozenset({"SCRIBE_PORT", "SCRIBE_HOST", "SCRIBE_CAPTIVE_HTTP_PORT"})


def load_deployment_env(skip_keys: frozenset[str] = frozenset()) -> None:
    """Load ``PROJECT_ROOT/.env`` into ``os.environ`` (``setdefault`` - a real
    environment variable always wins).

    ``.env`` carries genuine settings (``HF_TOKEN``, ``SCRIBE_LANGUAGE_PAIR``,
    ``SCRIBE_DIARIZE``, tuning knobs) and ad-hoc operator overrides. Backend
    URLs are NOT mirrored here anymore: the charts pin static ClusterIPs and
    :class:`ServerConfig` defaults to the :mod:`meeting_scribe.cluster_ips`
    constants, so a ``SCRIBE_*_URL`` line in ``.env`` is an explicit manual
    override, never machinery output.

    Skipped under pytest so the suite never picks up the real repo ``.env``
    (secrets, overrides) and stays hermetic.
    """
    if "PYTEST_CURRENT_TEST" in os.environ:
        return
    dotenv = PROJECT_ROOT / ".env"
    if not dotenv.exists():
        return
    for raw in dotenv.read_text().splitlines():
        line = raw.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, val = line.partition("=")
            key = key.strip()
            if key in skip_keys:
                continue
            os.environ.setdefault(key, val.strip())


def resolve_backend_url(field: str) -> str:
    """Resolve a backend URL for a standalone tool (benchmark/probe/eval script).

    Loads ``.env`` then returns the named :class:`ServerConfig` field - one of
    ``asr_vllm_url`` / ``translate_vllm_url`` / ``tts_vllm_url`` / ``diarize_url``.
    Defaults are the pinned ClusterIP constants (:mod:`meeting_scribe.cluster_ips`);
    a ``SCRIBE_*_URL`` env var or ``.env`` line overrides for experiments.
    """
    load_deployment_env()
    return str(getattr(ServerConfig.from_env(), field))


def _resolve_captive_http_port(default_value: int) -> int:
    """Resolve ``captive_http_port`` from ``SCRIBE_CAPTIVE_HTTP_PORT``.
    Invalid values fall back to ``default_value`` rather than crashing
    startup. (The legacy ``SCRIBE_GUEST_PORT`` fallback was retired
    after one warning-release cycle.)"""
    candidate = os.environ.get("SCRIBE_CAPTIVE_HTTP_PORT", "").strip()
    if not candidate:
        return default_value
    try:
        return int(candidate)
    except ValueError:
        logger.warning(
            "Invalid captive HTTP port %r; falling back to default %d",
            candidate,
            default_value,
        )
        return default_value


# GB10 profile defaults - highest-end settings
_GB10_DEFAULTS: dict[str, object] = {
    "backend_mode": "prod",
    "host": "0.0.0.0",  # noqa: S104
    "asr_model": "Qwen/Qwen3-ASR-1.7B",
    # Backend endpoints default to the pinned ClusterIP constants: the charts
    # pin static Service IPs, so k3s (the only runtime) is dialable without any
    # .env mirroring. There is still no localhost fallback; a SCRIBE_*_URL env
    # var overrides for experiments.
    "asr_vllm_url": cluster_ips.K3S_ASR_URL,
    # Default OFF: a box with no pyannote pod deployed must not retry-storm a
    # dead endpoint. Enabling is operator-driven (web/CLI toggle) and gated on
    # local model presence; the enable flow deploys the pod.
    "diarize_enabled": False,
    "diarize_backend": "sortformer",
    "diarize_url": cluster_ips.K3S_DIARIZE_URL,
    "translate_backend": "vllm",
    "translate_vllm_url": cluster_ips.K3S_TRANSLATE_URL,  # shared autosre vLLM
    # TTS endpoint. The backend still accepts a comma-separated pool for
    # experiments, but GB10 reliability mode defaults to one resident
    # faster-qwen3-tts container. 2026-05-09 live testing showed two
    # resident TTS models can push the full ASR/translation/diarize stack
    # into CUDA-OOM territory.
    "tts_vllm_url": cluster_ips.K3S_TTS_URL,
    "name_extraction_backend": "auto",
    "translate_queue_concurrency": 4,
}


# linux-server (amd-gaming): serving is k3s ONLY (no podman anywhere), so the
# backend URLs are this host's cluster ClusterIPs, supplied by the amd helm
# overlay and injected via SCRIBE_*_URL (the env always wins). These defaults
# exist only so a field the overlay does not set never falls back to the gb10
# 10.96.x ClusterIPs (a different cluster's CIDR, dead here); they are the
# loopback last-resort, not the intended runtime path.
_LINUX_SERVER_DEFAULTS: dict[str, object] = {
    "backend_mode": "prod",
    "host": "0.0.0.0",  # noqa: S104
    "asr_model": "Qwen/Qwen3-ASR-1.7B",
    "asr_vllm_url": "http://127.0.0.1:8003",
    "diarize_enabled": False,
    "diarize_backend": "sortformer",
    "diarize_url": "http://127.0.0.1:8001",
    "translate_backend": "vllm",
    "translate_vllm_url": "http://127.0.0.1:8011",
    "tts_vllm_url": "http://127.0.0.1:8002",
    "name_extraction_backend": "auto",
    # 12 GB sm_86 card: keep translate concurrency modest (mirrors the sm86 ASR
    # recipe's near-serial posture); env overrides for tuning.
    "translate_queue_concurrency": 2,
}


# macOS (future): MLX serving exposes OpenAI-compatible URLs on loopback. Stub
# values only; nothing launches these yet (backend_launcher == mlx).
_MACOS_DEFAULTS: dict[str, object] = {
    "backend_mode": "prod",
    "host": "127.0.0.1",
    "asr_vllm_url": "http://127.0.0.1:8003",
    "diarize_enabled": False,
    "translate_vllm_url": "http://127.0.0.1:8011",
    "tts_vllm_url": "http://127.0.0.1:8002",
}


# Keyed by HostProfile.name. Unknown name -> bare cls() (+ warning) in from_profile.
_PROFILE_DEFAULTS: dict[str, dict[str, object]] = {
    "gb10": _GB10_DEFAULTS,
    "linux-server": _LINUX_SERVER_DEFAULTS,
    "macos": _MACOS_DEFAULTS,
}


@dataclass
class ServerConfig:
    """Main server configuration."""

    # Network
    #
    # v1.0 unified single-listener model:
    #
    # Main app: HTTPS bound to ``0.0.0.0:443`` so admin
    # reaches the appliance from the AP
    # (``10.42.0.1``) AND the LAN at the same
    # port (``IP_FREEBIND`` so the socket pre-binds
    # before NetworkManager activates the AP IP).
    # Captive sub-app: HTTP bound to the AP IP on
    # ``captive_http_port`` (default 80). Issues 308
    # redirects to the canonical HTTPS URL plus the
    # OS captive-portal probe paths. Stays AP-IP-
    # scoped because LAN clients have no reason to
    # hit the captive surface.
    #
    # ``host`` is retained for tests that spin up uvicorn through
    # paths other than ``server.main()`` (which uses its own bind).
    host: str = "0.0.0.0"  # noqa: S104
    port: int = 443
    # Captive HTTP listener port. Override via
    # ``SCRIBE_CAPTIVE_HTTP_PORT``. Was ``guest_port`` /
    # ``SCRIBE_GUEST_PORT`` under the dead dual-listener model;
    # both have been retired.
    captive_http_port: int = 80

    # Backend selection: "prod"
    backend_mode: str = "prod"

    # ASR - Qwen3-ASR via vLLM
    asr_model: str = "Qwen/Qwen3-ASR-1.7B"
    # Pinned ClusterIP (chart-enforced); SCRIBE_ASR_VLLM_URL overrides.
    asr_vllm_url: str = cluster_ips.K3S_ASR_URL
    asr_language: str = "auto"  # auto-detect; supports all languages in LANGUAGE_REGISTRY
    # Default meeting languages. Accepts "en" (monolingual) or "en,ja"
    # (bilingual pair). Configurable per meeting via SCRIBE_LANGUAGE_PAIR.
    # Invalid values log a loud WARNING at startup and fall back to the
    # built-in default - see ``parse_languages`` in languages.py.
    default_language_pair: str = "en,ja"

    # Diarization
    diarize_enabled: bool = False  # default OFF; operator enables (deploys pod) - see DEFAULTS note
    diarize_backend: str = "sortformer"  # "sortformer" (pyannote server uses same API)
    # Pinned pyannote ClusterIP; only dialed when diarize_enabled is True.
    diarize_url: str = cluster_ips.K3S_DIARIZE_URL

    # Translation
    translate_enabled: bool = True
    translate_backend: str = "vllm"  # "vllm" (LLM, GPU)
    # Pinned shared autosre coder/translation vLLM ClusterIP.
    translate_vllm_url: str = cluster_ips.K3S_TRANSLATE_URL
    translate_vllm_model: str = ""  # auto-detect from vLLM if empty
    translate_realtime_vllm_url: str = (
        ""  # Optional: smaller model for live translation (falls back to translate_vllm_url)
    )

    # Screen streaming (WebRTC over the AP). See meeting_scribe.screen /
    # routes/screen.py. ``present`` = laptop desktop -> GB10 HDMI (Dir A);
    # ``desktop`` = GB10 headless X11 desktop -> admin browser (Dir B).
    screencast_enabled: bool = True
    remote_desktop_enabled: bool = True
    remote_encoder: str = "nvh264enc"  # NVENC H.264 (proven on GB10); no AV1
    remote_bitrate_kbps: int = 8000
    remote_fps: int = 30
    remote_resolution: str = "1920x1080"
    # Shared secret authorizing the unprivileged ``ms-remote`` daemon to
    # register as the Dir-B desktop *source* on the loopback signaling
    # route ONLY (never reusable as a cookie / admin session).
    screen_source_secret_path: str = "/etc/meeting-scribe/screen-source.key"  # noqa: S105

    # Rolling context window size for selected live translate directions.
    # Default 0 = OFF (stateless per-utterance prompt, current
    # behaviour). Meeting-scoped history is bound / cleared by
    # ``TranslationQueue.bind_meeting`` to prevent cross-meeting
    # utterance leakage. ``live_translate_context_directions`` is a
    # comma-separated list like ``ja:en,en:ja``. The default keeps the
    # measured 2026-04-19 win for JA→EN without silently changing EN→JA.
    live_translate_context_window_ja_en: int = 0
    live_translate_context_directions: str = "ja:en"

    # Fragment-gated context: when True, only fragmentary JA
    # utterances receive prior_context; short affirmatives ("はい",
    # "OK", "そうですね") stay stateless and cache-eligible. Preserves
    # the 15-20 % LRU cache hit rate the backend earns on repeated
    # short phrases (see ``backends/translate_vllm.py:99-107``) while
    # still anchoring the fragmentary utterances that are the actual
    # hallucination target. Only has an effect when
    # ``live_translate_context_window_ja_en`` > 0; independently
    # toggleable from the window-size knob.
    live_translate_context_fragment_gated: bool = False

    # Slide render parallelism - number of concurrent LibreOffice
    # invocations the express-batch render path is allowed to run.
    # Serial renders (=1) waste the GB10's other 19 cores while one LO
    # process serializes. 2026-04-20 bench on a 50-slide deck measured:
    # parallelism 1 → 14.4s total (20 slides)
    # parallelism 2 → 10.5s (1.37x)
    # parallelism 4 → 7.0s (2.06x) ← sweet spot
    # parallelism 8 → 6.9s (diminishing returns; font cache / disk IO
    # contention caps the gain)
    # Default 4 drops translated-slide-visible wall clock ~3x with no
    # effect on first-paint latency. Bench script lives at
    # ``scripts/slide_batch_bench/bench_parallel.py`` - rerun after any
    # LibreOffice upgrade or GB10 hardware change.
    # Override via SCRIBE_SLIDE_RENDER_PARALLELISM. Clamped to [1, 16]
    # at load time to avoid a fork bomb from a bad env value.
    slide_render_parallelism: int = 4

    # TTS - single endpoint by default; comma-separated pools are still
    # supported explicitly for experiments. Pinned ClusterIP default.
    tts_vllm_url: str = cluster_ips.K3S_TTS_URL

    # Speaker name extraction
    name_extraction_backend: str = "auto"  # "regex" | "llm" | "auto"

    # GB10 infrastructure
    gb10_host: str = ""  # GB10 IP address for remote management

    # WiFi hotspot
    # Regulatory domain - 2-letter ISO 3166 country code (JP, US, DE, ...).
    # Set before every AP rotation; kernel caps 5 GHz TX power under the
    # default world domain (00), which prevents phones from associating.
    # Overridable via SCRIBE_WIFI_REGDOMAIN env var or PUT /api/admin/settings.
    wifi_regdomain: str = "JP"

    # Display timezone - IANA name (Asia/Tokyo, America/Los_Angeles, ...).
    # Empty string means "use the server's local time". Set via
    # SCRIBE_TIMEZONE env var or PUT /api/admin/settings.
    timezone: str = ""

    # Storage - resolved through the single durable-DATA-root resolver
    # (paths.meetings_dir) so even a directly-constructed ServerConfig() agrees
    # with the server/CLI/preflight on where DATA lives. See paths.py.
    meetings_dir: Path = field(default_factory=paths.meetings_dir)
    journal_fsync_seconds: int = 5
    retention_days: int = 30

    # Translation queue
    # This is the EFFECTIVE cap: production sizes ``TranslationQueue`` from this
    # value, not from the constructor default, so raising it here (not just the
    # constructor) is what actually gives the queue headroom. Kept large enough
    # that a real meeting burst is absorbed and shed by the baseline-preserving
    # backpressure path rather than by dropping whole segments; the merge gate +
    # per-segment revision cancellation keep the logical depth far below this in
    # practice. Overridable via SCRIBE_TRANSLATE_QUEUE_MAXSIZE.
    translate_queue_maxsize: int = 256
    translate_queue_concurrency: int = 4
    translate_timeout_seconds: int = 30  # vLLM translation is fast

    @classmethod
    def from_profile(cls, profile: str) -> ServerConfig:
        """Create config from a named host profile (gb10 / linux-server / macos).

        Profile defaults set the backends for that target; individual env vars
        override. An unknown name falls back to the bare dataclass defaults
        (which are gb10-shaped ClusterIPs) with a warning - callers should pass
        a validated HostProfile.name.
        """
        defaults = _PROFILE_DEFAULTS.get(profile)
        if defaults is None:
            if profile:
                logger.warning("unknown config profile %r; using bare defaults", profile)
            cfg = cls()
        else:
            cfg = cls(**defaults)  # type: ignore[arg-type]
        return cls._apply_env(cfg)

    @classmethod
    def from_env(cls) -> ServerConfig:
        """Load configuration for the detected (or SCRIBE_PROFILE-selected) host.

        The profile name comes from the validated host_profile detector (which
        is fail-closed on misconfiguration), so a linux-server never silently
        inherits the gb10 ClusterIP defaults.
        """
        from meeting_scribe.host_profile import get_host_profile

        return cls.from_profile(get_host_profile().name)

    @classmethod
    def _apply_env(cls, cfg: ServerConfig) -> ServerConfig:
        """Apply environment variable overrides to an existing config."""

        def _env(key: str, default: str) -> str:
            return os.environ.get(key, default)

        def _env_bool(key: str, default: bool) -> bool:
            val = os.environ.get(key)
            if val is None:
                return default
            return val.lower() == "true"

        return cls(
            host=_env("SCRIBE_HOST", cfg.host),
            port=int(_env("SCRIBE_PORT", str(cfg.port))),
            captive_http_port=_resolve_captive_http_port(cfg.captive_http_port),
            backend_mode=_env("SCRIBE_BACKEND", cfg.backend_mode),
            asr_model=_env("SCRIBE_ASR_MODEL", cfg.asr_model),
            asr_vllm_url=_env("SCRIBE_ASR_VLLM_URL", cfg.asr_vllm_url),
            asr_language=_env("SCRIBE_ASR_LANGUAGE", cfg.asr_language),
            default_language_pair=_env("SCRIBE_LANGUAGE_PAIR", cfg.default_language_pair),
            diarize_enabled=_env_bool("SCRIBE_DIARIZE", cfg.diarize_enabled),
            diarize_backend=_env("SCRIBE_DIARIZE_BACKEND", cfg.diarize_backend),
            diarize_url=_env("SCRIBE_DIARIZE_URL", cfg.diarize_url),
            translate_enabled=_env_bool("SCRIBE_TRANSLATE", cfg.translate_enabled),
            translate_backend=_env("SCRIBE_TRANSLATE_BACKEND", cfg.translate_backend),
            translate_vllm_url=_env("SCRIBE_TRANSLATE_VLLM_URL", cfg.translate_vllm_url),
            translate_vllm_model=_env("SCRIBE_TRANSLATE_VLLM_MODEL", cfg.translate_vllm_model),
            translate_realtime_vllm_url=_env(
                "SCRIBE_TRANSLATE_REALTIME_VLLM_URL", cfg.translate_realtime_vllm_url
            ),
            tts_vllm_url=_env("SCRIBE_TTS_VLLM_URL", cfg.tts_vllm_url),
            name_extraction_backend=_env("SCRIBE_NAME_EXTRACTION", cfg.name_extraction_backend),
            gb10_host=_env("SCRIBE_GB10_HOST", cfg.gb10_host),
            wifi_regdomain=_env("SCRIBE_WIFI_REGDOMAIN", cfg.wifi_regdomain),
            timezone=_env("SCRIBE_TIMEZONE", cfg.timezone),
            meetings_dir=paths.meetings_dir(),
            translate_queue_concurrency=int(
                _env("SCRIBE_TRANSLATE_CONCURRENCY", str(cfg.translate_queue_concurrency))
            ),
            translate_queue_maxsize=int(
                _env("SCRIBE_TRANSLATE_QUEUE_MAXSIZE", str(cfg.translate_queue_maxsize))
            ),
            translate_timeout_seconds=int(
                _env("SCRIBE_TRANSLATE_TIMEOUT_SECONDS", str(cfg.translate_timeout_seconds))
            ),
            live_translate_context_window_ja_en=int(
                _env(
                    "SCRIBE_LIVE_TRANSLATE_CONTEXT_WINDOW_JA_EN",
                    str(cfg.live_translate_context_window_ja_en),
                )
            ),
            live_translate_context_directions=_env(
                "SCRIBE_LIVE_TRANSLATE_CONTEXT_DIRECTIONS",
                cfg.live_translate_context_directions,
            ),
            live_translate_context_fragment_gated=_env_bool(
                "SCRIBE_LIVE_TRANSLATE_CONTEXT_FRAGMENT_GATED",
                cfg.live_translate_context_fragment_gated,
            ),
            slide_render_parallelism=max(
                1,
                min(
                    16,
                    int(
                        _env(
                            "SCRIBE_SLIDE_RENDER_PARALLELISM",
                            str(cfg.slide_render_parallelism),
                        )
                    ),
                ),
            ),
            screencast_enabled=_env_bool("SCRIBE_SCREENCAST_ENABLED", cfg.screencast_enabled),
            remote_desktop_enabled=_env_bool(
                "SCRIBE_REMOTE_DESKTOP_ENABLED", cfg.remote_desktop_enabled
            ),
            remote_encoder=_env("SCRIBE_REMOTE_ENCODER", cfg.remote_encoder),
            remote_bitrate_kbps=int(
                _env("SCRIBE_REMOTE_BITRATE_KBPS", str(cfg.remote_bitrate_kbps))
            ),
            remote_fps=int(_env("SCRIBE_REMOTE_FPS", str(cfg.remote_fps))),
            remote_resolution=_env("SCRIBE_REMOTE_RESOLUTION", cfg.remote_resolution),
            screen_source_secret_path=_env(
                "SCRIBE_SCREEN_SOURCE_SECRET_PATH", cfg.screen_source_secret_path
            ),
        )
