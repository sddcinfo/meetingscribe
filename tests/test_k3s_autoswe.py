"""Tests for meeting_scribe.k3s._autoswe - GPU-profile CAS + orchestrator reconcile.

All cluster I/O is driven through the injectable run/run_user seam, so no live k3s.
"""

from __future__ import annotations

import json

from meeting_scribe.k3s import _autoswe


class FakeCM:
    """A tiny ConfigMap backend that models resourceVersion + CAS replace conflicts."""

    def __init__(self, *, exists: bool = False, steal_once: bool = False) -> None:
        self.data = {"profile": "shared", "owner": "x"} if exists else None
        self.rv = 1 if exists else 0
        self.steal_once = steal_once  # simulate a competing writer bumping rv mid-CAS
        self.replaces = 0

    def run(self, argv, input=None):
        if argv[:3] == ["kubectl", "get", "configmap"]:
            if self.data is None:
                return 1, "NotFound"
            obj = {
                "metadata": {"name": "meeting-scribe-gpu-profile", "resourceVersion": str(self.rv)},
                "data": dict(self.data),
            }
            return 0, json.dumps(obj)
        if argv[:3] == ["kubectl", "create", "configmap"]:
            if self.data is not None:
                return 1, "already exists"
            self.data, self.rv = {}, 1
            for a in argv:
                if a.startswith("--from-literal="):
                    k, v = a.split("=", 1)[1].split("=", 1)
                    self.data[k] = v
            return 0, "configmap/created"
        if argv[:3] == ["kubectl", "replace", "-f"]:
            self.replaces += 1
            obj = json.loads(input)
            want = obj["metadata"]["resourceVersion"]
            if self.steal_once:
                self.rv += 1  # someone else updated first -> our CAS must conflict
                self.steal_once = False
            if want != str(self.rv):
                return (
                    1,
                    "Operation cannot be fulfilled: please apply your changes to the latest version and try again",
                )
            self.rv += 1
            self.data = obj["data"]
            return 0, "configmap/replaced"
        raise AssertionError(argv)


def test_cas_creates_when_absent() -> None:
    cm = FakeCM(exists=False)
    assert _autoswe.record_gpu_profile_cas("dedicated", "autoswe", run=cm.run) is True
    assert cm.data["profile"] == "dedicated" and cm.data["owner"] == "autoswe"


def test_cas_replace_preserves_resource_version() -> None:
    cm = FakeCM(exists=True)
    assert _autoswe.record_gpu_profile_cas("dedicated", "autoswe", run=cm.run) is True
    assert cm.data["profile"] == "dedicated"
    assert cm.replaces == 1


def test_cas_retries_on_conflict() -> None:
    cm = FakeCM(exists=True, steal_once=True)
    assert _autoswe.record_gpu_profile_cas("dedicated", "autoswe", run=cm.run) is True
    # First replace conflicts (someone bumped rv), second re-reads + succeeds.
    assert cm.replaces == 2


def test_reconcile_prefers_helm_when_release_exists(monkeypatch, tmp_path) -> None:
    (tmp_path / "Chart.yaml").write_text("name: autoswe\n")
    monkeypatch.setenv("AUTOSWE_CHART_DIR", str(tmp_path))
    calls = []

    def run(argv, input=None):
        calls.append(argv)
        if argv[:2] == ["helm", "status"]:
            return 0, "{}"
        if argv[:2] == ["helm", "upgrade"]:
            return 0, "upgraded"
        raise AssertionError(f"unexpected {argv}")

    path, ok = _autoswe.reconcile_autoswe(1, run=run)
    assert (path, ok) == ("helm", True)
    up = next(c for c in calls if c[:2] == ["helm", "upgrade"])
    assert "orchestrator.replicaCount=1" in up
    assert not any("--all" in c for c in calls)  # never scales everything


def test_reconcile_falls_back_to_label_scoped_scale(monkeypatch) -> None:
    monkeypatch.delenv("AUTOSWE_CHART_DIR", raising=False)
    monkeypatch.setattr(_autoswe, "autoswe_chart_dir", lambda: None)
    calls = []

    def run(argv, input=None):
        calls.append(argv)
        return 0, "scaled"

    path, ok = _autoswe.reconcile_autoswe(0, run=run)
    assert (path, ok) == ("kubectl", True)
    scale = calls[0]
    assert scale[:4] == ["kubectl", "scale", "-n", "autoswe"]
    assert "statefulset" in scale and "app.kubernetes.io/component=orchestrator" in scale
    assert "--replicas=0" in scale
    assert "--all" not in scale and "deploy" not in scale  # orchestrator only, not journey-server


def test_disable_host_units_stops_and_disables() -> None:
    seen = []
    _autoswe.disable_autoswe_host_units(
        ("autoswe.service", "autoswe-monitor.service"),
        run_user=lambda argv: seen.append(argv) or (0, ""),
    )
    assert ["stop", "autoswe.service"] in seen
    assert ["disable", "autoswe.service"] in seen
    assert ["disable", "autoswe-monitor.service"] in seen
