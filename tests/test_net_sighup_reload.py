"""The shared SIGHUP reload handler - reconcile fires in BOTH serve modes.

``runtime/net.py`` used to inline an identical ``_request_config_reload`` in
``_serve_two_apps`` and ``_serve_three_apps``; the three-app copy never ran the
diarization reconcile, so a CLI toggle silently no-op'd under that listener.
The handler is now one module-level ``_handle_config_reload`` registered by
both paths - these tests pin that it reloads runtime-config AND schedules the
reconcile, and that both serve functions reference the same symbol.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from pathlib import Path

import pytest

from meeting_scribe import runtime_config as rc
from meeting_scribe.runtime import init as _init
from meeting_scribe.runtime import net


def test_both_serve_paths_use_shared_handler() -> None:
    # Neither serve function may define its own private reload closure again.
    two = inspect.getsource(net._serve_two_apps)
    three = inspect.getsource(net._serve_three_apps)
    assert "_handle_config_reload" in two
    assert "_handle_config_reload" in three
    assert "_request_config_reload" not in two
    assert "_request_config_reload" not in three


def test_handle_config_reload_reloads_and_reconciles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rc.install_singleton(rc._RuntimeConfig(path=tmp_path / "runtime-config.json"))
    # Out-of-process CLI write of a flipped knob.
    (tmp_path / "runtime-config.json").write_text(json.dumps({"diarize_enabled": True}))
    # Before reload the in-memory dict is empty.
    assert rc.get("diarize_enabled") is None

    monkeypatch.setattr(
        "meeting_scribe.server_support.page_cache.reload_cached_html", lambda: False
    )
    reconciled = {"n": 0}

    async def fake_reconcile():
        reconciled["n"] += 1

    monkeypatch.setattr(_init, "reconcile_diarization", fake_reconcile)

    async def drive():
        net._handle_config_reload()
        await asyncio.sleep(0)  # let the scheduled reconcile task run

    asyncio.run(drive())

    assert rc.get("diarize_enabled") is True  # reload happened
    assert reconciled["n"] == 1  # reconcile scheduled + ran
