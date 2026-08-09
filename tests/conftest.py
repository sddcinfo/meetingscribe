"""Shared test fixtures for GB10 production testing.

Provides pre-recorded audio fixtures so tests can run without external
TTS dependencies.

Fixtures:
    - audio_en_bytes: English s16le 16kHz PCM (from recorded meeting or synthetic)
    - audio_ja_bytes: Japanese s16le 16kHz PCM (from recorded meeting or synthetic)
    - recorded_meeting: Full 87min meeting fixture (PCM + journal + metadata)
    - gb10_available: Skip marker for tests requiring GB10 hardware
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

# Test fixture directory - configurable via env var, with sensible search paths
_FIXTURE_SEARCH = [
    Path(os.environ["SCRIBE_TEST_FIXTURES"]) if os.environ.get("SCRIBE_TEST_FIXTURES") else None,
    Path(__file__).parent.parent / "test-fixtures",  # Inside meeting-scribe repo
    Path(__file__).parent.parent.parent / "test-fixtures",  # One level up (monorepo root)
    Path(__file__).parent.parent.parent.parent / "test-fixtures",  # Two levels up
]
FIXTURE_DIR = next((p for p in _FIXTURE_SEARCH if p and p.exists()), Path("/nonexistent"))
MEETING_FIXTURE = FIXTURE_DIR / "90min_english_2026-04-07"

# Server connection defaults - use HTTPS if certs exist (GB10 production)
_certs_exist = (Path(__file__).parent.parent / "certs" / "cert.pem").exists()
_default_scheme = "https" if _certs_exist else "http"
_default_ws_scheme = "wss" if _certs_exist else "ws"
BASE_URL = os.environ.get("SCRIBE_TEST_BASE", f"{_default_scheme}://127.0.0.1:8080")
WS_URL = os.environ.get("SCRIBE_TEST_WS", f"{_default_ws_scheme}://127.0.0.1:8080/api/ws")


def pytest_configure(config: pytest.Config) -> None:
    """Register custom markers."""
    # Never let an `@operator_command`-wrapped CLI re-exec (os.execvp) during a
    # test - that would replace the pytest process. The resolver honours this.
    os.environ.setdefault("MEETING_SCRIBE_NO_REEXEC", "1")
    config.addinivalue_line("markers", "gb10: requires GB10 hardware with vLLM backends")
    config.addinivalue_line("markers", "slow: long-running tests (>30s)")
    config.addinivalue_line("markers", "system: full-stack system tests (requires autosre start)")
    config.addinivalue_line("markers", "integration: tests against real running services")


@pytest.fixture(autouse=True)
def _clear_warp_trace_cache():
    """The WARP status route caches the Cloudflare trace for a few seconds so the
    WAN card doesn't re-pay the network round-trip on every poll. Clear it around
    each test so a cached trace from one test never leaks into the next."""
    from meeting_scribe.routes import admin_warp

    admin_warp._trace_cache.clear()
    yield
    admin_warp._trace_cache.clear()


@pytest.fixture(autouse=True)
def _restore_os_environ():
    """Snapshot + restore ``os.environ`` around every test (hermetic env).

    Several code paths intentionally load the repo ``.env`` into ``os.environ``
    for standalone/CLI use (``endpoints._load_dotenv`` via ``_cfg``). In the app
    that's a no-op - systemd already sourced ``.env`` so every key is present -
    but inside the test process it *permanently* injects the dev box's real
    ``SCRIBE_*`` ClusterIPs with a raw ``os.environ[k]=v`` (no monkeypatch, no
    cleanup). Those then leak into later tests: e.g. ``from_profile('gb10')`` ->
    ``_apply_env`` reads a stray ``SCRIBE_TTS_VLLM_URL`` and the assertion flips.
    Restoring the environment per test makes the suite order-independent no
    matter which path mutated it. Defined first so it is the outermost autouse
    fixture (snapshots the true baseline before others ``setenv``).
    """
    saved = dict(os.environ)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


def _reset_host_posture_caches() -> None:
    """Drop the two lru_caches that memoize host posture."""
    from meeting_scribe import device_identity
    from meeting_scribe import host_profile as hp

    hp.reset_host_profile_cache()
    device_identity.auth_required.cache_clear()


@pytest.fixture(autouse=True)
def _reset_host_profile_between_tests():
    """Re-detect the host profile for every test.

    ``get_host_profile`` and ``auth_required`` are lru_cached, so a test that
    fakes hardware through the identity seam leaves its FAKED profile in the
    cache after monkeypatch has restored the seam. The next test then reads a
    profile that belongs to no host at all (macos capabilities on a Linux box,
    auth-on where the box is auth-off), which is the module-attr contamination
    trap in another shape. Clearing on both sides makes profile-sensitive tests
    order-independent.
    """
    _reset_host_posture_caches()
    yield
    _reset_host_posture_caches()


@pytest.fixture
def appliance_profile(monkeypatch):
    """Pin the host posture to the GB10 appliance for one test.

    A GitHub runner has no Dell DMI, so ``host_profile`` resolves it to
    ``linux-server``, whose profile default is auth-OFF and whose capability set
    omits the appliance-only ones (WIFI_AP, DELL, MDNS). Whole families of
    contracts are appliance-shaped: the captive ``hotspot_guard`` only runs on a
    WIFI_AP host; the off-box view-WS gate and the admin-cookie gates are the
    real gate only when ``auth_required`` is on; ``preflight`` and the demo gate
    branch on WIFI_AP. Those tests assert the appliance contract, so they fake
    the appliance posture through the identity seam (never a production env var,
    per ``host_profile``'s rule): a config value can preserve or reduce the
    detected profile but can never elevate one to gb10, so only the hardware
    seam expresses "this IS the appliance".
    """
    from meeting_scribe import host_profile as hp

    monkeypatch.setattr(hp, "_identity_profile", lambda: hp.GB10)
    monkeypatch.setattr(hp, "_read_machine_profile", lambda: None)
    monkeypatch.delenv("SCRIBE_PROFILE", raising=False)
    monkeypatch.delenv("SCRIBE_AUTH_REQUIRED", raising=False)
    _reset_host_posture_caches()
    yield
    _reset_host_posture_caches()


@pytest.fixture
def appliance_capabilities(monkeypatch, appliance_profile):
    """Appliance posture (see ``appliance_profile``) with every capability LIVE.

    The device-touching admin routes (``/api/admin/bt/*``, ``/api/admin/wan/*``)
    run ``capability_gate`` against the real machine: a host with no BlueZ
    adapter or no NetworkManager gets a 200 degraded envelope on reads and 503
    on mutations. That is the correct production answer, and it makes the route
    contract untestable anywhere but the appliance, so tests that assert the
    contract fake both halves: ``appliance_profile`` for what the profile
    PERMITS, and this fixture's ``_live`` patch for what is READY.
    """
    from meeting_scribe.server_support import capability_gate

    monkeypatch.setattr(capability_gate, "_live", lambda cap: True)
    _reset_host_posture_caches()
    yield
    _reset_host_posture_caches()


@pytest.fixture(autouse=True)
def _no_real_wired_metric(monkeypatch):
    """No-op the wired-metric enforcement in unit tests so no reconcile / wan_up path
    ever shells out to real nmcli and mutates the host's LAN route metric. Tests that
    assert on it (Part B) override this with their own spy."""
    import meeting_scribe.wifi_wan as _ww

    async def _noop():
        return False

    monkeypatch.setattr(_ww, "enforce_wired_preferred", _noop, raising=False)


@pytest.fixture(autouse=True)
def _scribe_state_dir(tmp_path_factory, monkeypatch):
    """Default ``SCRIBE_STATE_DIR`` to a per-test tmp dir AND write the
    ``setup-complete`` marker so the setup-mode redirect in
    ``meeting_scribe.middlewares`` short-circuits.

    Tests that exercise setup mode (``tests/test_setup_state.py``)
    override SCRIBE_STATE_DIR with their own tmp_path which doesn't
    have the marker, so they see the unconfigured state. Tests that
    use ``server.app`` directly (TestClient against the production
    routes) get the operating-mode short-circuit by default.
    """
    state_dir = tmp_path_factory.mktemp("scribe-state")
    monkeypatch.setenv("SCRIBE_STATE_DIR", str(state_dir))
    (state_dir / "setup-complete").write_text("1\n")
    # Tests don't drive the auth-gate flow; bypass the hotspot
    # guard so plain-http TestClient calls don't 302 to /auth.
    monkeypatch.setenv("SCRIBE_HOTSPOT_GUARD_BYPASS", "1")


@pytest.fixture(autouse=True)
def _scribe_data_root(tmp_path_factory, monkeypatch):
    """Pin SCRIBE_DATA_ROOT to a per-test tmp dir so bare ``ServerConfig()`` tests
    resolve meetings/diagnostics into tmp - hermetic regardless of the compiled
    default or the host's /data. Storage-separation tests clear it themselves."""
    monkeypatch.setenv("SCRIBE_DATA_ROOT", str(tmp_path_factory.mktemp("scribe-data")))


@pytest.fixture(autouse=True)
def _scribe_active_meeting_marker(tmp_path_factory, monkeypatch):
    """Pin the crash-recovery active-meeting marker to a per-test tmp file.

    ``_ACTIVE_MEETING_FILE`` resolves from ``tempfile.gettempdir()`` at import
    time, so with a default TMPDIR every test that starts or stops a meeting
    would read, write, or unlink the SAME ``/tmp/meeting-scribe-active.json``
    a live appliance on this host uses: a suite run during a real recording
    either fails on the foreign-owned file or, with permission, clobbers the
    production crash-recovery state. The PR2 reload tests rebuild the constant
    themselves, so this patch doesn't affect them.
    """
    from meeting_scribe.server_support import active_meeting as _am

    marker = tmp_path_factory.mktemp("scribe-active") / "meeting-scribe-active.json"
    monkeypatch.setattr(_am, "_ACTIVE_MEETING_FILE", marker)


@pytest.fixture(autouse=True)
def _scribe_gpu_lock_path(tmp_path_factory, monkeypatch):
    """Pin the host-global GPU admission lock to a per-test tmp file and reset
    the singleton.

    Critical for hermeticity AND safety: without this, any test that reaches a
    GPU-client call (the A0c admission boundary) would flock + write state to
    the *shared* ``/run/meeting-scribe/gpu.lock`` that a live prod appliance
    uses, and could force-take the lease out from under a real meeting. Pinning
    it per-test isolates the file and keeps prod untouched.
    """
    lock = tmp_path_factory.mktemp("scribe-gpu") / "gpu.lock"
    monkeypatch.setenv("SCRIBE_GPU_LOCK_PATH", str(lock))
    monkeypatch.delenv("SCRIBE_INSTANCE", raising=False)
    from meeting_scribe.runtime.gpu_admission import _reset_gpu_admission_for_tests

    _reset_gpu_admission_for_tests()
    yield
    _reset_gpu_admission_for_tests()


@pytest.fixture(autouse=True)
def _no_real_provision_commands(monkeypatch):
    """Fail LOUDLY if any test reaches a real provision/upgrade host command.

    On 2026-07-10 the upgrade tests patched ``upgrade._run`` but not
    ``provision._run``, so the flow's lazy import of
    ``provision._install_admin_console`` executed a REAL
    ``sddc gb10 admin install`` on whatever box ran the suite, minting a
    duplicate :4443 console in the invoking user's manager on every pre-push.
    Tests that exercise these seams patch them explicitly (``mock.patch``
    inside the test overrides this stub for its scope); everything else gets a
    hard failure instead of a silent host mutation.
    """
    from meeting_scribe.cli import provision as _provision_mod

    def _refuse(argv, **_kwargs):
        raise AssertionError(
            f"test invoked a real provision host command {argv!r}; patch "
            "meeting_scribe.cli.provision._run (or _install_admin_console) in the test"
        )

    monkeypatch.setattr(_provision_mod, "_run", _refuse)


@pytest.fixture(autouse=True)
def _enable_meeting_scribe_logger_propagation():
    """Enable log propagation for meeting_scribe during tests.

    In production, ``meeting_scribe/server.py`` attaches its own handler
    and sets ``propagate=False`` so records don't double-emit through the
    root logger's lastResort handler. Pytest's ``caplog`` fixture installs
    its capture on the root logger by default, so propagation must be on
    for tests that inspect log records via ``caplog``.
    """
    import logging

    logger_ms = logging.getLogger("meeting_scribe")
    original = logger_ms.propagate
    logger_ms.propagate = True
    try:
        yield
    finally:
        logger_ms.propagate = original


def _extract_segment_audio(pcm_path: Path, start_ms: int, end_ms: int) -> bytes:
    """Extract a segment of s16le PCM by time range."""
    sample_rate = 16000
    bytes_per_sample = 2  # s16le
    start_byte = int(start_ms / 1000 * sample_rate) * bytes_per_sample
    end_byte = int(end_ms / 1000 * sample_rate) * bytes_per_sample

    with open(pcm_path, "rb") as f:
        f.seek(start_byte)
        return f.read(end_byte - start_byte)


@pytest.fixture(scope="session")
def audio_en_bytes() -> bytes:
    """English audio as s16le 16kHz PCM (~4 seconds) from recorded meeting.

    Requires real recorded meeting fixture. Tests that use this fixture
    will be skipped if the fixture is not available - we never fall back
    to synthetic audio because ASR models can't transcribe sine waves.
    """
    if not MEETING_FIXTURE.exists():
        pytest.skip(
            f"Recorded meeting fixture not found (searched: {FIXTURE_DIR}). Set SCRIBE_TEST_FIXTURES env var."
        )

    journal = MEETING_FIXTURE / "journal.jsonl"
    pcm = MEETING_FIXTURE / "audio" / "recording.pcm"
    if not journal.exists() or not pcm.exists():
        pytest.skip(f"Fixture incomplete: journal={journal.exists()}, pcm={pcm.exists()}")

    with open(journal) as f:
        for line in f:
            seg = json.loads(line)
            if (
                seg.get("language") == "en"
                and seg.get("is_final")
                and len(seg.get("text", "")) > 20
            ):
                audio = _extract_segment_audio(pcm, seg["start_ms"], seg["end_ms"])
                if len(audio) > 16000:
                    return audio

    pytest.skip("No suitable English audio segment found in fixture")


@pytest.fixture(scope="session")
def audio_ja_bytes() -> bytes:
    """Japanese audio as s16le 16kHz PCM (~4 seconds) from recorded meeting.

    Requires real recorded meeting fixture. Skips if not available.
    """
    if not MEETING_FIXTURE.exists():
        pytest.skip(f"Recorded meeting fixture not found (searched: {FIXTURE_DIR})")

    journal = MEETING_FIXTURE / "journal.jsonl"
    pcm = MEETING_FIXTURE / "audio" / "recording.pcm"
    if not journal.exists() or not pcm.exists():
        pytest.skip("Fixture incomplete")

    with open(journal) as f:
        for line in f:
            seg = json.loads(line)
            if seg.get("language") == "ja" and seg.get("is_final"):
                audio = _extract_segment_audio(pcm, seg["start_ms"], seg["end_ms"])
                if len(audio) > 8000:
                    return audio

    pytest.skip("No suitable Japanese audio segment found in fixture")


@pytest.fixture(scope="session")
def recorded_meeting() -> dict | None:
    """Full 87-minute recorded meeting fixture.

    Returns dict with:
        - pcm_path: Path to recording.pcm (s16le 16kHz mono)
        - journal: list of TranscriptEvent dicts
        - meta: meeting metadata dict
        - segments: list of (start_ms, end_ms, text, language) tuples
        - duration_ms: total duration in milliseconds

    Returns None if fixture not available.
    """
    if not MEETING_FIXTURE.exists():
        return None

    pcm_path = MEETING_FIXTURE / "audio" / "recording.pcm"
    journal_path = MEETING_FIXTURE / "journal.jsonl"
    meta_path = MEETING_FIXTURE / "meta.json"

    if not pcm_path.exists() or not journal_path.exists():
        return None

    with open(journal_path) as f:
        journal = [json.loads(line) for line in f]

    meta = {}
    if meta_path.exists():
        with open(meta_path) as f:
            meta = json.load(f)

    segments = [
        (s["start_ms"], s["end_ms"], s["text"], s["language"]) for s in journal if s["is_final"]
    ]

    duration_ms = max(s["end_ms"] for s in journal) if journal else 0

    return {
        "pcm_path": pcm_path,
        "journal": journal,
        "meta": meta,
        "segments": segments,
        "duration_ms": duration_ms,
    }


@pytest.fixture
def gb10_available() -> bool:
    """Check if GB10 hardware is available for testing."""
    host = os.environ.get("SCRIBE_GB10_HOST", "")
    if not host:
        pytest.skip("SCRIBE_GB10_HOST not set")
    return True


# ── Integration Test Server ──────────────────────────────────────
# Import the test_server fixture so it's available to all test modules


@pytest.fixture(scope="session")
def test_server():
    """Session-scoped fixture: starts isolated test server, yields config, stops on teardown.

    The test server:
    - Runs on port 9080 (separate from production on 8080)
    - Uses a temporary meetings directory (cleaned up after tests)
    - Connects to the SAME model backends (ports 8000-8003)
    """
    from tests.test_server import TEST_PORT, start_test_server, stop_test_server

    proc = start_test_server()

    scheme = "https" if (Path(__file__).parent.parent / "certs" / "cert.pem").exists() else "http"
    ws_scheme = "wss" if scheme == "https" else "ws"

    yield {
        "base_url": f"{scheme}://127.0.0.1:{TEST_PORT}",
        "ws_url": f"{ws_scheme}://127.0.0.1:{TEST_PORT}/api/ws",
        "port": TEST_PORT,
        "pid": proc.pid,
    }

    stop_test_server()


# ── Flaky-test quarantine ─────────────────────────────────────────────
# Wires in tests/pytest_flaky_skip.py - entries in tests/.flaky.toml are
# skipped (smoke lane) or xfailed (nightly lane) at collection time.
from tests.pytest_flaky_skip import (
    pytest_collection_modifyitems as _flaky_collection_modifyitems,
)

_orig_collection_modifyitems = globals().get("pytest_collection_modifyitems")


def pytest_collection_modifyitems(config, items):
    if _orig_collection_modifyitems is not None:
        _orig_collection_modifyitems(config, items)
    _flaky_collection_modifyitems(config, items)
