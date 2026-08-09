"""PR2 contracts: hardcoded /tmp paths now honor TMPDIR + new gates.

The dev sidecar workflow needs every per-instance state path to
honor either ``TMPDIR``, an XDG variable, or a ``SCRIBE_DISABLE_*``
gate so two meeting-scribe instances on the same host can coexist
without trampling each other's crash-recovery markers, hotspot
caches, kiosk runtime files, etc.

These tests pin each migrated path against a tmp-dir override so
adding a new ``Path("/tmp/...")`` constant fails CI immediately.
"""

from __future__ import annotations

import importlib
import tempfile
from pathlib import Path

import pytest


@pytest.fixture
def tmpdir_root(tmp_path, monkeypatch):
    """Set TMPDIR + clear tempfile's cached value + reload modules so their
    module-level constants re-resolve under the new root.

    ``tempfile.gettempdir()`` memoizes its first resolution into
    ``tempfile.tempdir``; without the explicit reset, a test that flips
    ``TMPDIR`` after some other test already triggered a resolution
    sees the cached value instead of the new env var.
    """
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    tempfile.tempdir = None
    yield tmp_path
    # Restore so subsequent tests don't inherit our tmp dir as the
    # cached default once TMPDIR is unset.
    tempfile.tempdir = None


def _resolve_constant(module_name: str, attr: str) -> Path:
    """Reimport a module under the current TMPDIR and read a constant.

    Module-level constants are evaluated at import time; reload makes
    the test see the value the production process would see if it had
    booted with this ``TMPDIR``.
    """
    module = importlib.import_module(module_name)
    importlib.reload(module)
    return getattr(module, attr)


def test_active_meeting_path_honors_tmpdir(tmpdir_root):
    path = _resolve_constant("meeting_scribe.server_support.active_meeting", "_ACTIVE_MEETING_FILE")
    assert path == tmpdir_root / "meeting-scribe-active.json"


def test_hotspot_state_path_honors_tmpdir(tmpdir_root):
    path = _resolve_constant("meeting_scribe.wifi", "HOTSPOT_STATE_FILE")
    assert path == tmpdir_root / "meeting-hotspot.json"


def test_portal_pid_path_honors_tmpdir(tmpdir_root):
    path = _resolve_constant("meeting_scribe.wifi", "PORTAL_PID_FILE")
    assert path == tmpdir_root / "meeting-captive-portal.pid"


def test_meeting_scribe_portal_pid_files_honor_tmpdir(tmpdir_root):
    paths = _resolve_constant("meeting_scribe.wifi", "MEETING_SCRIBE_PORTAL_PID_FILES")
    assert tmpdir_root / "meeting-captive-80.pid" in paths
    assert tmpdir_root / "meeting-captive-443.pid" in paths


def test_ap_control_captive_pid_files_honor_tmpdir(tmpdir_root):
    pid_80 = _resolve_constant("meeting_scribe.hotspot.ap_control", "CAPTIVE_PID_80")
    pid_443 = _resolve_constant("meeting_scribe.hotspot.ap_control", "CAPTIVE_PID_443")
    sddc_pid = _resolve_constant("meeting_scribe.hotspot.ap_control", "SDDC_CLI_PORTAL_PID")
    assert pid_80 == tmpdir_root / "meeting-captive-80.pid"
    assert pid_443 == tmpdir_root / "meeting-captive-443.pid"
    assert sddc_pid == tmpdir_root / "meeting-captive-portal.pid"


def test_kiosk_runtime_hdmi_status_honors_tmpdir(tmpdir_root, monkeypatch):
    """``_HDMI_STATUS_PATH`` resolves under TMPDIR/<uid>/hdmi-status.json."""
    # Make sure the env-var override isn't set so we exercise the
    # fallback path computation.
    monkeypatch.delenv("MEETING_SCRIBE_HDMI_STATUS_PATH", raising=False)
    import os

    path = _resolve_constant("meeting_scribe.kiosk.runtime", "_HDMI_STATUS_PATH")
    assert path == tmpdir_root / f"meeting-scribe-{os.getuid()}" / "hdmi-status.json"


# ── SCRIBE_DISABLE_MDNS gate ──────────────────────────────────────


@pytest.mark.asyncio
async def test_publish_aliases_skips_when_mdns_disabled(monkeypatch):
    """``SCRIBE_DISABLE_MDNS=1`` short-circuits the publish call."""
    from meeting_scribe.server_support import mdns

    monkeypatch.setenv("SCRIBE_DISABLE_MDNS", "1")
    children = await mdns.publish_aliases(["foo.local", "bar.local"])
    assert children == []


@pytest.mark.asyncio
async def test_publish_aliases_runs_when_mdns_unset(monkeypatch):
    """Without the gate, the function attempts to spawn (we mock the spawn)."""
    from meeting_scribe.server_support import mdns

    monkeypatch.delenv("SCRIBE_DISABLE_MDNS", raising=False)

    spawned: list[list[str]] = []

    async def fake_create_subprocess_exec(*args, **kwargs):
        spawned.append(list(args))

        class _StubProcess:
            returncode = None

            async def wait(self):
                return 0

        return _StubProcess()

    async def fake_probe(child, name):
        # No-op probe so the publish path doesn't try to read stderr.
        return None

    monkeypatch.setattr("asyncio.create_subprocess_exec", fake_create_subprocess_exec)
    monkeypatch.setattr(mdns, "_probe_publish", fake_probe)

    await mdns.publish_aliases(["foo.local"])
    assert any("avahi-publish-address" in cmd for cmd in spawned)
