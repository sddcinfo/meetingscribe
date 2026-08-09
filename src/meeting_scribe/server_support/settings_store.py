"""Persisted admin-UI settings overrides + regdomain/timezone resolution.

The admin UI's settings endpoint writes a small JSON file at
``~/.config/meeting-scribe/settings.json``; reads are mtime-cached so
the ``/api/status`` poll loop doesn't re-decode JSON on every hit.

The ``_effective_*`` helpers resolve the live value for regdomain and
timezone using a fixed precedence:

  1. ``state.config.X`` (env var or programmatic override at startup)
  2. The persisted override file
  3. A built-in fallback (``"JP"`` for regdomain, ``""`` for timezone)

Pulled out of ``server.py`` so the to-be-extracted admin route module
and the WiFi subsystem can both reach these without importing the
server module itself.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from meeting_scribe.runtime import state

logger = logging.getLogger(__name__)


# Persisted overrides - survives process restart. The admin UI's
# settings endpoint writes here. Env vars still override.
#
# Resolved at module import using XDG_CONFIG_HOME so a parallel dev
# instance with its own XDG root writes to its own settings.json
# instead of clobbering main's. Existing tests already monkeypatch
# ``SETTINGS_OVERRIDE_FILE`` directly to redirect into a tmp dir;
# ``settings_file()`` reads through this attribute so that contract
# is preserved unchanged.
def _xdg_resolved_settings_file() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "meeting-scribe" / "settings.json"


SETTINGS_OVERRIDE_FILE: Path = _xdg_resolved_settings_file()


def settings_file() -> Path:
    """Path to the persisted settings.json for this instance.

    Reads the ``SETTINGS_OVERRIDE_FILE`` module attribute so existing
    tests that ``monkeypatch.setattr(settings_store, "SETTINGS_OVERRIDE_FILE", …)``
    continue to redirect writes correctly. New code can equally read
    the attribute directly.
    """
    return SETTINGS_OVERRIDE_FILE


# Canonical set of settings keys that together describe a single audio
# route. Snapshots persist this exact tuple so restore is atomic.
ROUTE_BUNDLE_KEYS: tuple[str, ...] = (
    "audio_meeting_mic_node",
    "audio_meeting_mic_active",
    "audio_meeting_mic_stable_id",
    "audio_meeting_mic_discriminator",
    "audio_admin_tts_sink_node",
    "audio_room_tts_sink_node",
    "audio_glasses_tts_sink_node",
    "admin_tts_language",
    "room_tts_language",
    "local_sink_language",
    "glasses_tts_enabled",
    "glasses_tts_language",
)

ROUTE_SNAPSHOT_RETENTION = 20

# Default regdomain used when config hasn't been initialized yet (e.g.
# during unit tests that don't run the lifespan startup).
_DEFAULT_REGDOMAIN = "JP"

_DEFAULT_TIMEZONE = ""  # empty = use the server's local time

_settings_cache: dict | None = None
_settings_cache_mtime: float = 0.0
_legacy_migration_attempted: bool = False


def _migrate_legacy_settings(current: dict) -> dict:
    """One-shot legacy-key migration.

    Today's only legacy key: ``audio_meeting_sink_node`` (pre-routing
    card). Copy the value to the new key only if the new key is empty,
    then drop the legacy key.

    Returns the migrated dict (caller is responsible for persisting it).
    Idempotent: a second call is a no-op once the legacy key is gone.
    """
    from meeting_scribe.audio.audio_routing import (
        LEGACY_SETTINGS_AUDIO_MEETING_SINK_NODE,
        SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE,
    )

    if LEGACY_SETTINGS_AUDIO_MEETING_SINK_NODE not in current:
        return current

    legacy_value = current.pop(LEGACY_SETTINGS_AUDIO_MEETING_SINK_NODE)

    # New key wins; legacy only fills an empty/missing new key.
    if not current.get(SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE) and legacy_value:
        current[SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE] = legacy_value

    logger.info(
        "settings_store: migrated %s -> %s",
        LEGACY_SETTINGS_AUDIO_MEETING_SINK_NODE,
        SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE,
    )
    return current


def _migrate_tts_enabled_default(current: dict) -> tuple[dict, bool]:
    """One-shot ``tts_enabled`` migration (PR1.I).

    Pre-PR1.I: ``audio.local_sink.should_enable_local_sink()`` auto-
    engaged TTS whenever any sink was configured. PR1.I splits that
    into an explicit ``tts_enabled`` toggle (default ``False``) so a
    fresh install never starts TTS without operator opt-in.

    To preserve behavior on UPGRADE: if ``tts_enabled`` is absent AND
    any sink was already configured, set ``tts_enabled=True`` so the
    operator's existing setup keeps working without their having to
    re-toggle. Fresh installs (no sink) get the ``False`` default and
    stay opted-out.

    Returns ``(migrated_dict, did_change)`` so the caller can decide
    whether to persist. Idempotent: a second call after the key is
    set is a no-op.
    """
    from meeting_scribe.audio.audio_routing import (
        SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE,
        SETTINGS_AUDIO_ROOM_TTS_SINK_NODE,
    )
    from meeting_scribe.audio.local_sink import SETTINGS_TTS_ENABLED

    if SETTINGS_TTS_ENABLED in current:
        return current, False

    has_sink = bool(
        (current.get(SETTINGS_AUDIO_ADMIN_TTS_SINK_NODE) or "").strip()
        or (current.get(SETTINGS_AUDIO_ROOM_TTS_SINK_NODE) or "").strip()
    )
    current[SETTINGS_TTS_ENABLED] = has_sink
    logger.info(
        "settings_store: migrated tts_enabled=%s (had sink configured: %s)",
        has_sink,
        has_sink,
    )
    return current, True


def _maybe_migrate_and_persist(current: dict) -> dict:
    """If the loaded dict contains legacy keys, migrate + write back.

    Runs at most once per process via ``_legacy_migration_attempted``;
    the cache layer also keeps it from re-running on every read.
    """
    global _legacy_migration_attempted
    from meeting_scribe.audio.audio_routing import (
        LEGACY_SETTINGS_AUDIO_MEETING_SINK_NODE,
    )

    if _legacy_migration_attempted:
        return current
    _legacy_migration_attempted = True

    migrated = dict(current)
    did_change = False

    # Legacy sink-key migration (pre-routing-card → routing-card)
    if LEGACY_SETTINGS_AUDIO_MEETING_SINK_NODE in migrated:
        migrated = _migrate_legacy_settings(migrated)
        did_change = True

    # PR1.I: tts_enabled default. Sets True for upgrades that already
    # had a sink (preserve auto-engage behavior); False for new installs.
    migrated, tts_changed = _migrate_tts_enabled_default(migrated)
    did_change = did_change or tts_changed

    if not did_change:
        return migrated

    # Persist the migrated form so subsequent reads see the new shape
    # and the next process boot doesn't re-migrate from a stale file.
    import json as _json

    target = settings_file()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + f".tmp.{os.getpid()}")
        tmp.write_text(_json.dumps(migrated, indent=2) + "\n")
        tmp.replace(target)
    except OSError:
        logger.exception("settings_store: migration write failed; keeping in-memory copy")
    return migrated


def _load_settings_override() -> dict:
    """Read persisted admin-UI settings overrides. Best-effort.

    Cached by file mtime - safe for the ``/api/status`` hot path
    (~3 s poll). Invalidated on write via ``_save_settings_override``.
    """
    global _settings_cache, _settings_cache_mtime
    import json as _json

    target = settings_file()
    if not target.exists():
        _settings_cache = {}
        return {}
    try:
        mtime = target.stat().st_mtime
        if _settings_cache is not None and mtime == _settings_cache_mtime:
            return _settings_cache
        data = _json.loads(target.read_text())
        result = data if isinstance(data, dict) else {}
        result = _maybe_migrate_and_persist(result)
        _settings_cache = result
        # Re-stat in case the migration write bumped the mtime.
        _settings_cache_mtime = target.stat().st_mtime
        return result
    except OSError, _json.JSONDecodeError:
        return _settings_cache or {}


def _read_settings_uncached() -> dict:
    """Read the settings file from disk, bypassing the mtime cache.

    Called inside ``_save_settings_override`` under flock so the merge
    sees the latest on-disk state even when the cache is stale relative
    to a concurrent writer in another process. Tolerant of missing
    file / JSON decode errors (returns ``{}``).
    """
    import json as _json

    target = settings_file()
    if not target.exists():
        return {}
    try:
        data = _json.loads(target.read_text())
        return data if isinstance(data, dict) else {}
    except OSError, _json.JSONDecodeError:
        return {}


def _save_settings_override(updates: dict) -> None:
    """Merge ``updates`` into the persisted settings override file.

    Cross-process safety: serialised via POSIX advisory ``flock`` on a
    sibling lock file. Without the flock, two processes racing in the
    read-modify-rename window would each merge their updates into a
    snapshot from BEFORE the other's write, and the last rename would
    overwrite the first writer's changes (lost-update). The flock
    holds the entire read+merge+rename window so each writer sees the
    prior writer's published state before applying its own keys.

    Cache update inside the lock is best-effort: other processes still
    discover the new value via the mtime check in
    :func:`_load_settings_override`.
    """
    global _settings_cache, _settings_cache_mtime
    import fcntl
    import json as _json

    target = settings_file()
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_suffix(target.suffix + ".lock")
    # ``open(..., "a")`` creates the lock file if absent without
    # truncating an existing one. The file itself stores no payload -
    # the kernel attaches the advisory lock to the inode + fd.
    with open(lock_path, "a") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            current = _read_settings_uncached()
            current.update(updates)
            tmp = target.with_suffix(target.suffix + f".tmp.{os.getpid()}")
            tmp.write_text(_json.dumps(current, indent=2) + "\n")
            tmp.replace(target)
            _settings_cache = current
            _settings_cache_mtime = target.stat().st_mtime
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _effective_regdomain() -> str:
    """Return the regulatory domain to enforce.

    Priority:
      1. Live ``state.config.wifi_regdomain`` (env var, profile,
         persisted settings override).
      2. Persisted override file (read directly if config isn't
         initialized).
      3. ``_DEFAULT_REGDOMAIN`` fallback.

    The returned code is upper-cased to match what ``iw`` expects.
    """
    from_config = getattr(state.config, "wifi_regdomain", None) if state.config else None
    if isinstance(from_config, str) and from_config.strip():
        return from_config.strip().upper()

    override = _load_settings_override().get("wifi_regdomain")
    if isinstance(override, str) and override.strip():
        return override.strip().upper()
    return _DEFAULT_REGDOMAIN


def _regdomain_modprobe_path(country: str) -> Path:
    """Canonical modprobe conf path for a given 2-letter country code."""
    safe = country.strip().upper() or _DEFAULT_REGDOMAIN
    return Path("/etc/modprobe.d") / f"cfg80211-{safe.lower()}.conf"


# Curated list of 2-letter ISO 3166-1 country codes the WiFi card
# supports. The MT7925e mt7925e driver + cfg80211 regdb cover every ISO
# country, but surfacing all ~250 in a dropdown is unusable. This list
# is the "useful demo deployment" subset; add a country via PR or the
# ``SCRIBE_WIFI_REGDOMAIN`` env var (the env var accepts any valid code).
_WIFI_REGDOMAIN_OPTIONS: tuple[tuple[str, str], ...] = (
    ("JP", "Japan"),
    ("US", "United States"),
    ("CA", "Canada"),
    ("GB", "United Kingdom"),
    ("IE", "Ireland"),
    ("DE", "Germany"),
    ("FR", "France"),
    ("IT", "Italy"),
    ("ES", "Spain"),
    ("PT", "Portugal"),
    ("NL", "Netherlands"),
    ("BE", "Belgium"),
    ("LU", "Luxembourg"),
    ("CH", "Switzerland"),
    ("AT", "Austria"),
    ("SE", "Sweden"),
    ("NO", "Norway"),
    ("FI", "Finland"),
    ("DK", "Denmark"),
    ("IS", "Iceland"),
    ("PL", "Poland"),
    ("CZ", "Czechia"),
    ("SK", "Slovakia"),
    ("HU", "Hungary"),
    ("GR", "Greece"),
    ("RO", "Romania"),
    ("BG", "Bulgaria"),
    ("EE", "Estonia"),
    ("LV", "Latvia"),
    ("LT", "Lithuania"),
    ("AU", "Australia"),
    ("NZ", "New Zealand"),
    ("SG", "Singapore"),
    ("HK", "Hong Kong"),
    ("TW", "Taiwan"),
    ("KR", "South Korea"),
    ("CN", "China"),
    ("IN", "India"),
    ("TH", "Thailand"),
    ("MY", "Malaysia"),
    ("ID", "Indonesia"),
    ("PH", "Philippines"),
    ("VN", "Vietnam"),
    ("AE", "United Arab Emirates"),
    ("SA", "Saudi Arabia"),
    ("IL", "Israel"),
    ("TR", "Turkey"),
    ("ZA", "South Africa"),
    ("BR", "Brazil"),
    ("MX", "Mexico"),
    ("AR", "Argentina"),
    ("CL", "Chile"),
    ("CO", "Colombia"),
)


def _is_valid_regdomain(code: str) -> bool:
    """Return True if ``code`` is in the curated supported-country list."""
    return code.upper() in {c for c, _ in _WIFI_REGDOMAIN_OPTIONS}


def _effective_timezone() -> str:
    """Return the display timezone to use (IANA name) or '' for local.

    Priority mirrors ``_effective_regdomain``:
      1. ``state.config.timezone``
      2. persisted override file
      3. default (empty string - server local time).
    """
    from_config = getattr(state.config, "timezone", None) if state.config else None
    if isinstance(from_config, str) and from_config.strip():
        return from_config.strip()

    override = _load_settings_override().get("timezone")
    if isinstance(override, str) and override.strip():
        return override.strip()
    return _DEFAULT_TIMEZONE


def _effective_tts_voice_mode() -> str:
    """Return the TTS voice mode: always ``"studio"``.

    Studio (one fixed Qwen3-TTS speaker per target language) is the only
    supported mode - the per-speaker "cloned" mode was retired so the
    room voice can never drift per participant. This is intentionally
    unconditional, not settings-backed: a ``settings.json`` written by an
    older binary may still carry ``tts_voice_mode: "cloned"``, but that
    value is never read or honored.
    """
    return "studio"


def _effective_tts_master_enabled() -> bool:
    """Master TTS kill switch (Phase 4). Default True (on).

    When False, every TTS output track is suppressed at the producer:
    ``_listener_tts_demand`` returns an empty set so no synthesis fires
    for any listener (browser or local sink), and the local-sink gate
    tears its listeners down. Canonical key name lives at
    ``audio.local_sink.SETTINGS_TTS_MASTER_ENABLED``; kept as a literal
    here to avoid importing the audio stack into the settings layer.
    """
    override = _load_settings_override().get("tts_master_enabled")
    return override if isinstance(override, bool) else True


def _effective_interpretation_enabled() -> bool:
    """Return whether bidirectional room interpretation is enabled.

    Default-off by design; the room sink keeps legacy simultaneous
    behavior until the operator explicitly enables this persisted flag.
    """
    override = _load_settings_override().get("interpretation_enabled")
    return override if isinstance(override, bool) else False


def _effective_interpretation_last_room_tts_language() -> str:
    """Return the last active room TTS direction (en/ja/.../"all").

    Persisted server-side under ``interpretation_last_room_tts_language``
    in ``settings.json`` so a long-press-off followed by a long-press-on
    (possibly across a meeting-scribe restart) restores exactly the
    direction the user had selected. Default is ``"all"`` so a brand-new
    install still has a sane fallback when no direction has been picked
    yet.
    """
    override = _load_settings_override().get("interpretation_last_room_tts_language")
    if isinstance(override, str) and override:
        return override
    return "all"


def _effective_glasses_tts_enabled() -> bool:
    """Glasses A2DP TTS toggle; default off, independent of ``tts_enabled``."""
    override = _load_settings_override().get("glasses_tts_enabled")
    return override if isinstance(override, bool) else False


def _effective_glasses_lens_display_mode() -> str:
    """Lens display filter: ``"both"`` (default), ``"en"``, or ``"ja"``.

    Display-only: both directions still translate and English glasses TTS is
    unaffected; this only selects which language column the GO3 lens renders.
    Any unrecognized persisted value falls back to ``"both"``. The write path
    (``glasses_display.set_lens_display_mode``) validates a single-language
    choice against the active meeting pair before persisting the literal here.
    """
    override = _load_settings_override().get("glasses_lens_display_mode")
    return override if override in ("both", "en", "ja") else "both"


def _effective_glasses_lens_brightness() -> int:
    """Lens brightness (0-100, write-only device state, no read-back); default 50.

    Single fresh-read accessor for callers that need just this one value (the
    brightness nudge control). ``_glasses_status_payload`` intentionally keeps
    its own inline copy of this clamp instead of calling here: it batches
    several fields off one already-loaded settings snapshot, and a second
    ``_load_settings_override()`` call here would risk reading a different
    snapshot for that one field.
    """
    override = _load_settings_override().get("glasses_lens_brightness")
    if isinstance(override, int) and not isinstance(override, bool) and 0 <= override <= 100:
        return override
    return 50


def _effective_glasses_lens_volume() -> int:
    """Lens volume (0-100, write-only device state, no read-back); default 50.
    See ``_effective_glasses_lens_brightness``."""
    override = _load_settings_override().get("glasses_lens_volume")
    if isinstance(override, int) and not isinstance(override, bool) and 0 <= override <= 100:
        return override
    return 50


def _effective_interpretation_pause_flush_ms() -> int:
    override = _load_settings_override().get("interpretation_pause_flush_ms")
    if isinstance(override, int) and 100 <= override <= 30000:
        return override
    return 2500


def _effective_interpretation_idle_drain_ms() -> int:
    override = _load_settings_override().get("interpretation_idle_drain_ms")
    if isinstance(override, int) and 100 <= override <= 60000:
        return override
    return 5000


# ── WAN (upstream WiFi / gateway) settings ──────────────────────
#
# Moved to settings_wan.py (size ceiling). Re-exported at the bottom of
# this module so `from settings_store import X` keeps working for every
# WAN symbol (SETTINGS_WAN_*, the profile validators, and the
# load/save/effective accessors).


# ── HDMI kiosk display settings ──────────────────────────────────
#
# Persisted by the admin HDMI Display tab; consumed by the
# kiosk-runtime via inotify on the settings file.
#
# Mode IDs are wlr-randr-format strings (e.g. ``3840x2160@60.000Hz``).
# The runtime publishes the current connector's modes to
# ``/run/meeting-scribe/hdmi-status.json``; admin REST validates new
# values against that list. ``"auto"`` always validates and tells the
# runtime to skip the ``--mode`` flag so cage uses the EDID-preferred
# mode.

_HDMI_ROTATION_OPTIONS: tuple[int, ...] = (0, 90, 180, 270)


def _is_valid_hdmi_rotation(value: object) -> bool:
    """True for ``0|90|180|270`` (degrees; cage / wlr-randr semantics)."""
    if not isinstance(value, int):
        return False
    return value in _HDMI_ROTATION_OPTIONS


def _is_valid_hdmi_mode(value: object) -> bool:
    """True for ``"auto"`` or a mode advertised by the kiosk-runtime.

    The runtime writes the available-modes list to
    ``/run/meeting-scribe/hdmi-status.json`` on every wlr-randr probe;
    we accept any string in that list AND ``"auto"`` (cage's
    EDID-preferred default).
    """
    if not isinstance(value, str) or not value:
        return False
    if value == "auto":
        return True
    try:
        from meeting_scribe.kiosk.hdmi_status import is_mode_supported

        return is_mode_supported(value)
    except Exception:
        # If the kiosk module is unavailable for any reason, accept
        # any non-empty string here and rely on the runtime to no-op
        # on an unknown mode. Better to persist a setting that the
        # user obviously typed correctly than to 400 because the
        # kiosk service is not up yet.
        return True


def _is_valid_hdmi_idle_sleep(value: object) -> bool:
    """True for integers in ``[0, 240]`` (minutes; 0 = never sleep)."""
    return isinstance(value, int) and 0 <= value <= 240


def _is_valid_popout_layout(value: object) -> bool:
    """Layout payload must be ``null`` (clear) or a JSON object.

    Fine-grained shape validation lives in the client storage module
    (``popout-layout-storage.js``); the server's job is to be the
    monotonic version arbiter, not to second-guess pane trees.
    """
    return value is None or isinstance(value, dict)


def _effective_hdmi_enabled() -> bool:
    """Default ``False`` so a fresh appliance leaves the normal desktop
    login (gdm) on the HDMI port. The kiosk is dormant until an operator
    opts in via Settings or ``meeting-scribe kiosk enable``, which also
    masks gdm so cage can grab the DRM seat."""
    return bool((_load_settings_override() or {}).get("hdmi_enabled", False))


def _effective_hdmi_mode() -> str:
    return str((_load_settings_override() or {}).get("hdmi_mode", "auto"))


def _effective_hdmi_rotation() -> int:
    return int((_load_settings_override() or {}).get("hdmi_rotation", 0))


def _effective_hdmi_idle_sleep_minutes() -> int:
    return int((_load_settings_override() or {}).get("hdmi_idle_sleep_minutes", 0))


# Persisted-settings key for Privacy Mode. When enabled, a meeting is
# ephemeral - no audio/transcript/artifacts written to disk.
SETTINGS_PRIVACY_MODE = "privacy_mode"


def _effective_privacy_mode() -> bool:
    """Whether Privacy Mode (ephemeral meetings) is enabled.

    Default **ON**: out of the box a meeting is ephemeral - no audio,
    transcript, summary, slides, or voice samples are written to disk
    (see runtime/ephemeral.py + storage.py). Operators opt out per
    appliance from Settings → Audio → Privacy.
    """
    return bool((_load_settings_override() or {}).get(SETTINGS_PRIVACY_MODE, True))


# ── Route bundle snapshots ─────────────────────────────────────────
#
# Snapshots persist the full audio-route tuple (mic + sinks + languages)
# atomically so ``meeting-scribe audio route restore`` can re-apply a
# previously-live route as one transactional unit. Stored under the same
# XDG_CONFIG_HOME-resolved root as settings.json (see ``_route_snapshots_dir``)
# so dev sidecars and main keep their snapshot histories isolated.
#
# File naming: ``<unix-millis>-<8-hex>.json`` so a directory listing is
# already in chronological order; ``latest_route_snapshot()`` picks the
# lexicographic max. Retention caps the directory at the last
# ``ROUTE_SNAPSHOT_RETENTION`` bundles; older ones are pruned on each
# write so the file count stays bounded under hot-reroute.


def _reset_for_tests() -> None:
    """Reset module-level cache + migration latch + SETTINGS_OVERRIDE_FILE so
    tests can flip XDG_CONFIG_HOME.

    Production code must not call this. The ``_legacy_migration_attempted``
    latch and ``_settings_cache`` are designed to live for the process
    lifetime; tests that simulate a fresh process need to clear them.
    Also re-resolves ``SETTINGS_OVERRIDE_FILE`` from the current
    ``XDG_CONFIG_HOME`` so tests that just ``monkeypatch.setenv`` get
    the new path picked up - no need to also monkeypatch the attribute.
    """
    global _settings_cache, _settings_cache_mtime, _legacy_migration_attempted
    global SETTINGS_OVERRIDE_FILE
    _settings_cache = None
    _settings_cache_mtime = 0.0
    _legacy_migration_attempted = False
    SETTINGS_OVERRIDE_FILE = _xdg_resolved_settings_file()


# Route-bundle snapshots live in settings_snapshots.py (size ceiling).
# Imported at the bottom (after settings_file / _load_settings_override are
# defined) so the snapshot module imports them without a cycle.
from meeting_scribe.server_support.settings_snapshots import (  # noqa: F401
    _new_snapshot_id,
    _prune_route_snapshots,
    _route_snapshots_dir,
    get_route_snapshot,
    latest_route_snapshot,
    list_route_snapshots,
    snapshot_route_bundle,
)

# WAN (upstream WiFi / gateway) settings live in settings_wan.py (size
# ceiling). Imported at the bottom (after settings_file / _load_settings_override
# / _save_settings_override / _is_valid_regdomain are defined) so the WAN
# module imports them without a cycle.
from meeting_scribe.server_support.settings_wan import (  # noqa: F401
    _BSSID_RE,
    _DEFAULT_PORTAL_TYPE,
    _PORTAL_ORIGIN_RE,
    _PSK_REF_RE,
    _SSID_MAX_OCTETS,
    _UUID4_RE,
    _VALID_PORTAL_TYPE,
    _VALID_WAN_BANDS,
    _VALID_WAN_CHANNEL_RANGE,
    _VALID_WAN_SECURITY,
    SETTINGS_WAN_ACTIVE_PROFILE_ID,
    SETTINGS_WAN_CAPTIVE_STATE,
    SETTINGS_WAN_PREFER_STA,
    SETTINGS_WAN_PROFILES,
    SETTINGS_WAN_WIRED_METRIC_ORIGINAL,
    SETTINGS_WAN_WIRED_PROFILE_NAME,
    _delete_wan_profile,
    _effective_wan_active_profile_id,
    _effective_wan_prefer_sta,
    _find_wan_profile_by_id,
    _find_wan_profiles_by_ssid,
    _is_valid_bssid,
    _is_valid_portal_origin,
    _is_valid_portal_type,
    _is_valid_psk_ref,
    _is_valid_ssid,
    _is_valid_uuid4_str,
    _is_valid_wan_band,
    _is_valid_wan_channel,
    _is_valid_wan_profile,
    _is_valid_wan_security,
    _load_wan_captive_state,
    _load_wan_profiles,
    _load_wan_wired_state,
    _project_legacy_open_field,
    _resolve_wan_portal_type,
    _resolve_wan_profile_security,
    _save_wan_captive_state,
    _save_wan_profile,
    _save_wan_wired_state,
    _set_wan_active_profile_id,
    _set_wan_prefer_sta,
)
