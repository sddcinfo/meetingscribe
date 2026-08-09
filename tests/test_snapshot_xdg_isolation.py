"""Per-instance isolation of the route-snapshot store.

Background: the parallel main + dev runtime relies on each instance
having its own ``XDG_CONFIG_HOME``. ``settings.json`` and the new
``route-snapshots/`` directory must both resolve under that root so a
dev sidecar's snapshot history is independent of production's. Without
this isolation, ``audio route restore`` defaulting to "latest" would be
non-deterministic across instances and the 20-bundle retention cap
would prune across instance boundaries.

These tests pin the contract directly on disk: write a snapshot under
one ``XDG_CONFIG_HOME``, switch to another, and assert the second
instance sees zero pre-existing bundles.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from meeting_scribe.server_support import settings_store


@pytest.fixture(autouse=True)
def _reset_module_state(monkeypatch):
    """Each test starts with empty caches so XDG flips take effect immediately."""
    settings_store._reset_for_tests()
    yield
    settings_store._reset_for_tests()


def _seed_settings(home: Path, payload: dict) -> None:
    """Write a settings.json under ``home`` so snapshot_route_bundle has data to capture."""
    settings_dir = home / "meeting-scribe"
    settings_dir.mkdir(parents=True, exist_ok=True)
    (settings_dir / "settings.json").write_text(json.dumps(payload, indent=2) + "\n")


def test_settings_file_resolves_per_xdg_root(tmp_path, monkeypatch):
    """``settings_file()`` follows XDG_CONFIG_HOME after a process-fresh reset.

    In production the XDG root is fixed at process start; existing-process
    flips need ``_reset_for_tests()`` to re-resolve. The autouse fixture
    above already runs that for every test - these explicit calls are
    just to make the contract obvious.
    """
    inst_a = tmp_path / "inst-a"
    inst_b = tmp_path / "inst-b"

    monkeypatch.setenv("XDG_CONFIG_HOME", str(inst_a))
    settings_store._reset_for_tests()
    assert settings_store.settings_file() == inst_a / "meeting-scribe" / "settings.json"

    monkeypatch.setenv("XDG_CONFIG_HOME", str(inst_b))
    settings_store._reset_for_tests()
    assert settings_store.settings_file() == inst_b / "meeting-scribe" / "settings.json"


def test_snapshots_dir_resolves_per_xdg_root(tmp_path, monkeypatch):
    """``_route_snapshots_dir()`` lives next to settings.json under the same XDG root."""
    inst_a = tmp_path / "inst-a"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(inst_a))
    settings_store._reset_for_tests()
    assert settings_store._route_snapshots_dir() == inst_a / "meeting-scribe" / "route-snapshots"


def test_snapshots_are_isolated_between_instances(tmp_path, monkeypatch):
    """A snapshot taken under inst-A must NOT appear when inst-B reads the latest."""
    inst_a = tmp_path / "inst-a"
    inst_b = tmp_path / "inst-b"

    # Instance A: seed a route, snapshot it.
    monkeypatch.setenv("XDG_CONFIG_HOME", str(inst_a))
    settings_store._reset_for_tests()
    _seed_settings(inst_a, {"audio_meeting_mic_node": "mic-A"})
    snap_a = settings_store.snapshot_route_bundle(reason="seeded-A")
    assert settings_store.latest_route_snapshot()["id"] == snap_a
    assert settings_store.latest_route_snapshot()["route"]["audio_meeting_mic_node"] == "mic-A"

    # Switch to instance B: different XDG root, fresh cache, different settings.
    monkeypatch.setenv("XDG_CONFIG_HOME", str(inst_b))
    settings_store._reset_for_tests()

    # B starts with no snapshots - A's bundle must NOT leak through.
    assert settings_store.list_route_snapshots() == []
    assert settings_store.latest_route_snapshot() is None
    assert settings_store.get_route_snapshot(snap_a) is None

    # B takes its own snapshot; assert the file landed under B's root.
    _seed_settings(inst_b, {"audio_meeting_mic_node": "mic-B"})
    snap_b = settings_store.snapshot_route_bundle(reason="seeded-B")
    assert (inst_b / "meeting-scribe" / "route-snapshots" / f"{snap_b}.json").is_file()
    assert not (inst_a / "meeting-scribe" / "route-snapshots" / f"{snap_b}.json").exists()

    # Snapshots dirs are disjoint.
    a_files = sorted(p.name for p in (inst_a / "meeting-scribe" / "route-snapshots").iterdir())
    b_files = sorted(p.name for p in (inst_b / "meeting-scribe" / "route-snapshots").iterdir())
    assert a_files == [f"{snap_a}.json"]
    assert b_files == [f"{snap_b}.json"]


def test_snapshot_captures_only_route_bundle_keys(tmp_path, monkeypatch):
    """Snapshots must include only ROUTE_BUNDLE_KEYS - unrelated keys are filtered out."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    settings_store._reset_for_tests()
    _seed_settings(
        tmp_path,
        {
            "audio_meeting_mic_node": "the-mic",
            "audio_room_tts_sink_node": "the-sink",
            "wifi_regdomain": "JP",  # not a route key
            "tts_voice_mode": "studio",  # not a route key
            "interpretation_pause_flush_ms": 1500,  # not a route key
        },
    )
    snap_id = settings_store.snapshot_route_bundle(reason="filter-test")

    bundle = settings_store.get_route_snapshot(snap_id)
    assert bundle is not None
    route = bundle["route"]
    assert set(route.keys()) == set(settings_store.ROUTE_BUNDLE_KEYS)
    assert route["audio_meeting_mic_node"] == "the-mic"
    assert route["audio_room_tts_sink_node"] == "the-sink"
    assert "wifi_regdomain" not in route


def test_retention_caps_at_20(tmp_path, monkeypatch):
    """The 21st snapshot prunes the oldest bundle, keeping the dir at 20."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    settings_store._reset_for_tests()
    _seed_settings(tmp_path, {"audio_meeting_mic_node": "mic"})

    snap_ids: list[str] = []
    for i in range(settings_store.ROUTE_SNAPSHOT_RETENTION + 1):
        snap_ids.append(settings_store.snapshot_route_bundle(reason=f"snap-{i}"))

    snapshots_dir = tmp_path / "meeting-scribe" / "route-snapshots"
    on_disk = sorted(p.stem for p in snapshots_dir.iterdir())
    assert len(on_disk) == settings_store.ROUTE_SNAPSHOT_RETENTION
    # The oldest (first written) should be gone; the newest must still be there.
    assert snap_ids[0] not in on_disk
    assert snap_ids[-1] in on_disk
    assert settings_store.get_route_snapshot(snap_ids[0]) is None
    assert settings_store.get_route_snapshot(snap_ids[-1]) is not None


def test_legacy_constant_still_resolves(tmp_path, monkeypatch):
    """``SETTINGS_OVERRIDE_FILE`` (PEP 562 ``__getattr__``) must still work for wifi.py et al."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    settings_store._reset_for_tests()
    legacy_path = settings_store.SETTINGS_OVERRIDE_FILE  # type: ignore[attr-defined]
    assert legacy_path == tmp_path / "meeting-scribe" / "settings.json"
