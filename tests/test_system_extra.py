"""System gzip/backend/hotspot tests (split from test_system.py to keep both
files under the size ceiling)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import httpx
import pytest

# All tests require the full stack running
pytestmark = [pytest.mark.integration, pytest.mark.system]


# ── Helpers ──────────────────────────────────────────────────────

from tests.test_system import _get


class TestGzipCompression:
    """Validate GZip is active - critical for hotspot page load speed."""

    def test_gzip_on_html(self):
        """HTML responses are gzipped when client supports it."""
        with httpx.Client(verify=False, timeout=5) as c:
            r = c.get(
                "https://localhost:8080/",
                headers={"Accept-Encoding": "gzip"},
            )
        assert r.status_code == 200
        # httpx auto-decompresses, so check the original encoding header
        assert r.headers.get("content-encoding") == "gzip", (
            "GZip not active - page will be 4x larger over WiFi"
        )

    def test_gzip_on_json_api(self):
        """JSON API responses are gzipped."""
        with httpx.Client(verify=False, timeout=5) as c:
            r = c.get(
                "https://localhost:8080/api/status",
                headers={"Accept-Encoding": "gzip"},
            )
        assert r.status_code == 200
        # API responses should also be compressed
        assert r.headers.get("content-encoding") == "gzip"


# ── Backend Consistency ─────────────────────────────────────


class TestBackendConsistency:
    """Backend status must be honest - never show green when broken."""

    def test_all_backend_details_have_required_fields(self):
        """Every backend detail entry has ready, status, detail."""
        r = _get("https://localhost:8080/api/status")
        assert r is not None
        data = r.json()
        details = data.get("backend_details", {})
        for name in ("asr", "translate", "diarize", "tts"):
            assert name in details, f"Missing backend_details for '{name}'"
            d = details[name]
            assert "ready" in d, f"backend_details['{name}'] missing 'ready'"
            assert "status" in d, f"backend_details['{name}'] missing 'status'"
            assert "detail" in d, f"backend_details['{name}'] missing 'detail'"

    def test_backend_booleans_match_details(self):
        """backends.X boolean == backend_details.X.ready - no lying."""
        r = _get("https://localhost:8080/api/status")
        assert r is not None
        data = r.json()
        backends = data["backends"]
        details = data.get("backend_details", {})
        for name in ("asr", "translate", "diarize", "tts"):
            bool_state = backends[name]
            detail_ready = details.get(name, {}).get("ready", False)
            assert bool_state == detail_ready, (
                f"Backend '{name}' inconsistent: backends={bool_state}, "
                f"details.ready={detail_ready}"
            )

    def test_active_backends_actually_respond(self):
        """Every backend marked 'active' can actually handle a request."""
        r = _get("https://localhost:8080/api/status")
        assert r is not None
        data = r.json()
        details = data.get("backend_details", {})

        checks = {
            "asr": ("http://localhost:8003/health", 200),
            "translate": ("http://localhost:8010/v1/models", 200),
            "diarize": ("http://localhost:8001/health", 200),
            "tts": ("http://localhost:8002/health", 200),
        }

        for name, (url, expected_code) in checks.items():
            d = details.get(name, {})
            if d.get("status") != "active":
                continue  # Only verify backends claiming to be active

            r = _get(url, timeout=5)
            assert r is not None, f"Backend '{name}' claims active but {url} unreachable"
            assert r.status_code == expected_code, (
                f"Backend '{name}' claims active but {url} returned {r.status_code}"
            )

    def test_no_hardcoded_ips_in_server(self):
        """Server should use env vars for configurable IPs, not hardcoded values."""
        server_py = Path(__file__).parent.parent / "src" / "meeting_scribe" / "server.py"
        content = server_py.read_text()
        lines = content.splitlines()
        for i, line in enumerate(lines, 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if 'HOTSPOT_SUBNET = "10.42.0.' in stripped:
                pytest.fail(
                    f"server.py:{i} has hardcoded subnet: {stripped}. Should use os.environ.get()"
                )

    def test_meetings_list_includes_summary(self):
        """Meetings list API returns executive_summary + topics for meetings with summary.json."""
        r = _get("https://localhost:8080/api/meetings")
        assert r is not None
        data = r.json()
        meetings = data.get("meetings", [])
        with_summary = [m for m in meetings if m.get("has_summary")]
        if not with_summary:
            pytest.skip("No meetings with summary available")
        m = with_summary[0]
        assert "executive_summary" in m, (
            "Meetings list missing executive_summary field - "
            "requires second fetch per meeting, slows UI"
        )
        assert m["executive_summary"], "executive_summary is empty for meeting with summary.json"
        assert "topics" in m
        assert isinstance(m["topics"], list)

    def test_single_canonical_speaker_color_function(self):
        """All runtime speaker color assignments must use getSpeakerColor(cluster_id).

        Catches the bug where timeline lanes, transcript blocks, and seat strips
        used different color logic, causing the same speaker to appear in three
        different colors across the UI.

        Exception: design-time room setup (before speakers exist) uses seat index.
        Those call sites are tagged with `// design-time:` comments.
        """
        # `getSpeakerColor` was migrated out of the original scribe-app.js
        # to features/speaker-palette.js (lib/speaker-palette.js) in Phase
        # 3 Tier 1. Update the assertion to look there.
        js = (
            Path(__file__).parent.parent / "static" / "js" / "scribe" / "lib" / "speaker-palette.js"
        ).read_text()

        assert "function getSpeakerColor(clusterId)" in js, (
            "Missing canonical getSpeakerColor() helper - speaker colors will drift"
        )

        import re

        lines = js.splitlines()
        violations = []
        for i, line in enumerate(lines, 1):
            stripped = line.strip()
            if stripped.startswith("//") or stripped.startswith("const SPEAKER_COLORS"):
                continue
            # Allow inside getSpeakerColor itself (line < 120 is the helper)
            if i < 120:
                continue
            if re.search(r"SPEAKER_COLORS\[[^]]*%\s*SPEAKER_COLORS\.length\]", stripped):
                prev = lines[i - 2].strip() if i >= 2 else ""
                if "design-time" in prev.lower():
                    continue
                # Allow as a fallback after a ternary where getSpeakerColor is also used
                if "getSpeakerColor" in stripped:
                    continue
                violations.append(f"line {i}: {stripped}")

        assert not violations, (
            "Found runtime SPEAKER_COLORS indexing without getSpeakerColor(). "
            "Use getSpeakerColor(cluster_id) so the same speaker gets the same "
            "color across timeline lanes, transcript blocks, and seat strips. "
            "For design-time code where no cluster_id exists, add "
            "`// design-time: no cluster_id yet` on the line above:\n  " + "\n  ".join(violations)
        )

    def test_no_external_font_dependencies_in_guest(self):
        """guest.html must not depend on external resources - hotspot is isolated."""
        guest = Path(__file__).parent.parent / "static" / "guest.html"
        content = guest.read_text()
        # No external font services
        assert "fonts.googleapis.com" not in content, "Guest page has Google Fonts dependency"
        assert "fonts.gstatic.com" not in content, "Guest page has Google Fonts dependency"
        # No external CDN links
        assert "cdn.jsdelivr.net" not in content, "Guest page has CDN dependency"
        assert "cdnjs.cloudflare.com" not in content, "Guest page has CDN dependency"


# ── Hotspot Internet Isolation ──────────────────────────────


class TestHotspotIsolation:
    """Validate hotspot clients are isolated from the internet."""

    def test_forward_reject_rule_exists(self):
        """iptables FORWARD chain REJECTs hotspot traffic - no internet access."""
        r = subprocess.run(
            ["sudo", "iptables", "-S", "FORWARD"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        lines = [l for l in r.stdout.splitlines() if "meeting-scribe-hotspot" in l]
        assert any("REJECT" in l for l in lines), (
            "No FORWARD REJECT rule for hotspot subnet - "
            "guests can access the internet! Rules:\n" + r.stdout
        )

    def test_input_reject_catchall(self):
        """iptables INPUT has a catch-all REJECT for hotspot (not DROP)."""
        r = subprocess.run(
            ["sudo", "iptables", "-S", "INPUT"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        hotspot_rules = [l for l in r.stdout.splitlines() if "meeting-scribe-hotspot" in l]
        assert any("REJECT" in l and "--dport" not in l for l in hotspot_rules), (
            "No catch-all INPUT REJECT for hotspot - only port-specific rules found. "
            "Guests may access unexpected services."
        )

    def test_only_allowed_ports_open(self):
        """Only ports 80, 443, 8080, DNS(53), DHCP(67) are ACCEPTed."""
        r = subprocess.run(
            ["sudo", "iptables", "-S", "INPUT"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        hotspot_accept = [
            l for l in r.stdout.splitlines() if "meeting-scribe-hotspot" in l and "ACCEPT" in l
        ]
        allowed_ports = {"80", "443", "8080", "53", "67"}
        for rule in hotspot_accept:
            if "--dport" in rule:
                parts = rule.split()
                dport_idx = parts.index("--dport") + 1
                port = parts[dport_idx]
                assert port in allowed_ports, (
                    f"Unexpected port {port} ACCEPTed for hotspot clients: {rule}"
                )

    def test_nat_redirects_to_captive_portal(self):
        """NAT PREROUTING redirects ports 80 and 443 to local captive portal."""
        r = subprocess.run(
            ["sudo", "iptables", "-t", "nat", "-S", "PREROUTING"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        hotspot_nat = [l for l in r.stdout.splitlines() if "meeting-scribe-hotspot" in l]
        assert len(hotspot_nat) >= 2, (
            f"Expected NAT redirects for ports 80 and 443, got {len(hotspot_nat)} rules"
        )

    def test_all_three_ports_listening(self):
        """Ports 80, 443, and 8080 must ALL be listening during a meeting.

        Captive portal on 80/443 is started/stopped with the meeting lifecycle,
        so skip this check if no meeting is active. Main server on 8080 must
        always be up.
        """
        import socket

        # Main server is always required
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(2)
        try:
            result = sock.connect_ex(("127.0.0.1", 8080))
            assert result == 0, "Port 8080 (main-server) is NOT listening"
        finally:
            sock.close()

        # Captive portal only runs when a meeting is active - check status
        r = _get("https://localhost:8080/api/status")
        if r is None or r.json().get("meeting", {}).get("state") != "recording":
            pytest.skip("Captive portal is only active during recording")

        for port, name in [(80, "captive-portal-http"), (443, "captive-portal-https")]:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(2)
            try:
                result = sock.connect_ex(("127.0.0.1", port))
                assert result == 0, (
                    f"Port {port} ({name}) is NOT listening during an "
                    f"active meeting - hotspot guests will get connection errors"
                )
            finally:
                sock.close()
