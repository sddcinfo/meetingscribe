"""CODE / DATA / CONFIG separation - resolver, migration, guards, invariants.

Covers the durable-storage work: the single DATA-root resolver + its always-usable
fallback, the release-scoped compiled default (R1 legacy vs R2 /data), stamp-on-
establish + crash-safe self-heal migration, the conditional boot preflight, the
upgrade rollback floor, and the no-stray-literal grep guard.
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from meeting_scribe import paths
from meeting_scribe.server_support import storage_migration

SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "meeting_scribe"


@pytest.fixture
def world(monkeypatch, tmp_path):
    """A hermetic durable/legacy/config world.

    Defaults to **R1** (compiled default == legacy repo-local). Tests flip
    ``compiled_default`` to ``durable`` to exercise R2.
    """
    legacy = tmp_path / "repo"  # stands in for PROJECT_ROOT (the code tree)
    durable = tmp_path / "data" / "meeting-scribe"
    config = tmp_path / "config"
    legacy.mkdir()
    config.mkdir()

    for var in ("SCRIBE_DATA_ROOT", "SCRIBE_MEETINGS_DIR", "HF_HOME", "HF_HUB_CACHE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))

    monkeypatch.setattr(paths, "PROJECT_ROOT", legacy)
    monkeypatch.setattr(paths, "_LEGACY_DATA_ROOT", legacy)
    monkeypatch.setattr(paths, "_COMPILED_DEFAULT_DATA_ROOT", legacy)  # R1 by default

    class World:
        pass

    w = World()
    w.legacy = legacy
    w.durable = durable
    w.config = config
    w.set_r2 = lambda: monkeypatch.setattr(paths, "_COMPILED_DEFAULT_DATA_ROOT", durable)
    return w


def _seed_meeting(meetings_dir: Path, meeting_id: str = "m1") -> Path:
    d = meetings_dir / meeting_id
    d.mkdir(parents=True)
    (d / "meta.json").write_text('{"id": "m1"}')
    (d / "journal.jsonl").write_text('{"t": 0}\n')
    return d


# ---------------------------------------------------------------------------
# resolver
# ---------------------------------------------------------------------------
def test_r1_default_is_legacy_repo_local(world):
    assert paths.resolve_data_root() == world.legacy
    assert paths.meetings_dir() == world.legacy / "meetings"
    assert paths.diagnostics_dir() == world.legacy / "diagnostics"
    assert paths.is_inside_project_root(paths.resolve_data_root())


def test_r2_default_is_durable_outside_repo(world):
    world.durable.mkdir(parents=True)
    world.set_r2()
    assert paths.resolve_data_root() == world.durable
    assert paths.meetings_dir() == world.durable / "meetings"
    assert paths.diagnostics_dir() == world.durable / "diagnostics"
    assert not paths.is_inside_project_root(paths.resolve_data_root())


def test_env_overrides_outrank_default(world, monkeypatch, tmp_path):
    override = tmp_path / "override"
    monkeypatch.setenv("SCRIBE_DATA_ROOT", str(override))
    assert paths.resolve_data_root() == override


def test_scribe_meetings_dir_kept_as_direct_meetings_path(world, monkeypatch, tmp_path):
    m = tmp_path / "custom" / "meet"
    monkeypatch.setenv("SCRIBE_MEETINGS_DIR", str(m))
    # legacy contract: the env points at the meetings dir itself ...
    assert paths.meetings_dir() == m
    # ... and the data root is its parent (so diagnostics sits beside it).
    assert paths.resolve_data_root() == m.parent
    assert paths.diagnostics_dir() == m.parent / "diagnostics"


def test_stamp_outranks_compiled_default(world):
    world.set_r2()  # default would be durable
    stamped = world.config / "stamped-root"
    stamped.mkdir(parents=True)
    paths.write_stamp(stamped)
    assert paths.resolve_data_root() == stamped


# ---------------------------------------------------------------------------
# always-usable resolver
# ---------------------------------------------------------------------------
def test_unprovisioned_r2_falls_back_to_legacy_when_data_present(world, monkeypatch):
    # Durable default is unusable (under an unwritable, non-creatable parent) ...
    unusable = Path("/proc/meeting-scribe-nope/data")
    monkeypatch.setattr(paths, "_COMPILED_DEFAULT_DATA_ROOT", unusable)
    # ... and legacy holds data → resolver returns legacy (serve, no brick).
    _seed_meeting(world.legacy / "meetings")
    assert paths.resolve_data_root() == world.legacy


def test_unprovisioned_fresh_box_returns_default_for_preflight(world, monkeypatch):
    unusable = Path("/proc/meeting-scribe-nope/data")
    monkeypatch.setattr(paths, "_COMPILED_DEFAULT_DATA_ROOT", unusable)
    # No legacy data → resolver returns the (unusable) default; preflight reports it.
    assert paths.resolve_data_root() == unusable


# ---------------------------------------------------------------------------
# HF cache
# ---------------------------------------------------------------------------
def test_hf_cache_resolution(world, monkeypatch):
    assert paths.hf_cache_dir() == paths.DEFAULT_HF_CACHE_DIR
    assert paths.hf_hub_cache_dir() == paths.DEFAULT_HF_CACHE_DIR / "hub"
    monkeypatch.setenv("HF_HOME", "/tmp/hf")
    assert paths.hf_cache_dir() == Path("/tmp/hf")
    assert paths.hf_hub_cache_dir() == Path("/tmp/hf/hub")
    monkeypatch.setenv("HF_HUB_CACHE", "/tmp/hub")
    assert paths.hf_hub_cache_dir() == Path("/tmp/hub")


def test_ensure_hf_home_env_sets_iff_unset(world, monkeypatch):
    monkeypatch.delenv("HF_HOME", raising=False)
    paths.ensure_hf_home_env()
    assert os.environ["HF_HOME"] == str(paths.DEFAULT_HF_CACHE_DIR)
    monkeypatch.setenv("HF_HOME", "/already/set")
    paths.ensure_hf_home_env()
    assert os.environ["HF_HOME"] == "/already/set"


# ---------------------------------------------------------------------------
# migration + stamp-on-establish
# ---------------------------------------------------------------------------
def test_self_heal_noop_on_r1(world):
    storage_migration.run_startup_self_heal()
    assert paths.read_stamp() is None  # R1: resolved root inside repo → no stamp


def test_self_heal_skipped_when_meetings_dir_env_set(world, monkeypatch):
    world.durable.mkdir(parents=True)
    world.set_r2()
    monkeypatch.setenv("SCRIBE_MEETINGS_DIR", str(world.legacy / "meetings"))
    _seed_meeting(world.legacy / "meetings")
    storage_migration.run_startup_self_heal()
    assert paths.read_stamp() is None  # explicit override → never relocate/stamp


def test_stamp_on_establish_fresh_r2(world):
    world.durable.mkdir(parents=True)
    world.set_r2()  # no legacy data
    storage_migration.run_startup_self_heal()
    assert paths.read_stamp() == world.durable  # stamped even with nothing to migrate


def test_self_heal_migrates_and_stamps(world):
    world.durable.mkdir(parents=True)
    world.set_r2()
    _seed_meeting(world.legacy / "meetings")
    storage_migration.run_startup_self_heal()
    assert (world.durable / "meetings" / "m1" / "meta.json").exists()
    assert not (world.legacy / "meetings").exists()  # source GC'd after stamp
    assert paths.read_stamp() == world.durable


def test_self_heal_idempotent(world):
    world.durable.mkdir(parents=True)
    world.set_r2()
    _seed_meeting(world.legacy / "meetings")
    storage_migration.run_startup_self_heal()
    storage_migration.run_startup_self_heal()  # second run must be a clean no-op
    assert (world.durable / "meetings" / "m1" / "meta.json").exists()
    assert paths.read_stamp() == world.durable


def test_rollback_resolves_via_stamp(world, monkeypatch):
    # After R2 migrates + stamps, "roll back" code to R1 (compiled default legacy).
    world.durable.mkdir(parents=True)
    world.set_r2()
    _seed_meeting(world.legacy / "meetings")
    storage_migration.run_startup_self_heal()
    # Simulate rollback: compiled default reverts to legacy, but the stamp persists.
    monkeypatch.setattr(paths, "_COMPILED_DEFAULT_DATA_ROOT", world.legacy)
    assert paths.resolve_data_root() == world.durable  # stamp keeps DATA visible


def test_migrate_tree_idempotent_skips_populated_dst(world):
    src = world.legacy / "meetings"
    dst = world.durable / "meetings"
    _seed_meeting(src)
    dst.mkdir(parents=True)
    (dst / "existing").mkdir()
    storage_migration.migrate_tree(src, dst)
    # dst already had data → no-op; source untouched.
    assert (src / "m1").exists()
    assert not (dst / "m1").exists()


# ---------------------------------------------------------------------------
# idle gate
# ---------------------------------------------------------------------------
def test_scan_busy_detects_inflight_work(world):
    meetings = world.legacy / "meetings"
    assert storage_migration.scan_busy(meetings) == []  # absent dir → idle
    d = _seed_meeting(meetings)
    assert storage_migration.scan_busy(meetings) == []  # plain meeting → idle
    (d / "phase_b_progress.json").write_text("{}")
    assert any("Phase B" in r for r in storage_migration.scan_busy(meetings))
    (d / "phase_b_progress.json").unlink()
    (d / ".reprocess.lock").write_text(f'{{"pid": {os.getpid()}}}')
    assert any("reprocess" in r for r in storage_migration.scan_busy(meetings))


# ---------------------------------------------------------------------------
# conditional preflight
# ---------------------------------------------------------------------------
def _run_data_root_check():
    from meeting_scribe.preflight import CheckContext, _check_data_root_durable

    ctx = CheckContext(
        repo_root=paths.PROJECT_ROOT,
        env_file=Path("/nonexistent.env"),
        deadline=time.monotonic() + 30,
    )
    return _check_data_root_durable(ctx)


def test_preflight_allows_legacy_unmigrated(world):
    res = _run_data_root_check()  # R1: in-repo, no stamp
    assert res.passed
    assert res.warn_only


def test_preflight_hard_fails_stamp_vs_inrepo(world):
    # Stamp points outside, but resolution lands inside the repo → inconsistency.
    paths.write_stamp(world.legacy)  # stamp INSIDE repo == genuine inconsistency
    res = _run_data_root_check()
    assert not res.passed


def test_preflight_hard_fails_unwritable_root(world, monkeypatch):
    unusable = Path("/proc/meeting-scribe-nope/data")
    monkeypatch.setattr(paths, "_COMPILED_DEFAULT_DATA_ROOT", unusable)
    # fresh box, no legacy data → resolver returns the unusable /proc root.
    res = _run_data_root_check()
    assert not res.passed


# ---------------------------------------------------------------------------
# upgrade rollback floor
# ---------------------------------------------------------------------------
def test_rollback_floor_refuses_pre_stamp_target(monkeypatch, tmp_path):
    from meeting_scribe.cli import upgrade

    monkeypatch.setattr(upgrade.paths, "read_stamp", lambda: tmp_path / "stamp")
    monkeypatch.setattr(upgrade, "fetch_main", lambda *a, **k: None)
    monkeypatch.setattr(upgrade, "_ref_is_stamp_aware", lambda *a, **k: False)
    with pytest.raises(Exception, match="predates the durable-storage stamp"):
        upgrade._assert_target_above_floor("meetingscribe", tmp_path)


def test_rollback_floor_allows_stamp_aware_target(monkeypatch, tmp_path):
    from meeting_scribe.cli import upgrade

    monkeypatch.setattr(upgrade.paths, "read_stamp", lambda: tmp_path / "stamp")
    monkeypatch.setattr(upgrade, "fetch_main", lambda *a, **k: None)
    monkeypatch.setattr(upgrade, "_ref_is_stamp_aware", lambda *a, **k: True)
    upgrade._assert_target_above_floor("meetingscribe", tmp_path)  # no raise


def test_rollback_floor_skips_when_unstamped(monkeypatch, tmp_path):
    from meeting_scribe.cli import upgrade

    monkeypatch.setattr(upgrade.paths, "read_stamp", lambda: None)
    upgrade._assert_target_above_floor("meetingscribe", tmp_path)  # no fetch, no raise


# ---------------------------------------------------------------------------
# grep guard - no stray literals outside paths.py
# ---------------------------------------------------------------------------
def test_no_stray_data_path_literals():
    bad: list[str] = []
    for py in SRC_ROOT.rglob("*.py"):
        if py.name == "paths.py":
            continue
        text = py.read_text(encoding="utf-8", errors="replace")
        for needle in ('PROJECT_ROOT / "meetings"', '"/data/huggingface"'):
            if needle in text:
                bad.append(f"{py.relative_to(SRC_ROOT)}: {needle}")
    assert not bad, "stray DATA-path literals (use paths.py resolvers):\n" + "\n".join(bad)


# ---------------------------------------------------------------------------
# helm render invariants (integration)
# ---------------------------------------------------------------------------
@pytest.mark.integration
def test_helm_render_no_pvc_no_settings_has_hostpath():
    import shutil as _sh

    if _sh.which("helm") is None:
        pytest.skip("helm not installed")
    chart = Path(__file__).resolve().parents[1] / "helm" / "meeting-scribe"
    out = subprocess.run(
        ["helm", "template", str(chart)], capture_output=True, text=True, check=True
    ).stdout
    assert "PersistentVolumeClaim" not in out
    assert "-settings" not in out
    assert "hostPath" in out


# --- is_writable_for: pod-identity write check (HF-cache deploy gate) ----


def test_is_writable_for_root_always_passes(tmp_path):
    assert paths.is_writable_for(tmp_path, 0, 0) is True


def test_is_writable_for_owner_bit(tmp_path):
    st = tmp_path.stat()
    tmp_path.chmod(0o700)
    assert paths.is_writable_for(tmp_path, st.st_uid, st.st_gid) is True
    tmp_path.chmod(0o500)
    try:
        assert paths.is_writable_for(tmp_path, st.st_uid, st.st_gid) is False
    finally:
        tmp_path.chmod(0o700)


def test_is_writable_for_other_uid_uses_other_bits(tmp_path):
    # A uid that is neither owner nor group member falls through to the
    # world bits. 65534 (nobody) is unresolvable-safe for the group walk.
    tmp_path.chmod(0o775)
    assert paths.is_writable_for(tmp_path, 65534, 65534) is False
    tmp_path.chmod(0o777)
    try:
        assert paths.is_writable_for(tmp_path, 65534, 65534) is True
    finally:
        tmp_path.chmod(0o700)


def test_is_writable_for_walks_to_existing_ancestor(tmp_path):
    st = tmp_path.stat()
    tmp_path.chmod(0o700)
    missing = tmp_path / "not" / "yet" / "created"
    assert paths.is_writable_for(missing, st.st_uid, st.st_gid) is True
    tmp_path.chmod(0o500)
    try:
        assert paths.is_writable_for(missing, st.st_uid, st.st_gid) is False
    finally:
        tmp_path.chmod(0o700)
