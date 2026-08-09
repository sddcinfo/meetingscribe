"""Shared helpers for the wifi_wan orchestrator test suite (extracted from
the former tests/test_wifi_wan.py so the split test modules + conftest can
share the FakeRunner stub and profile builders without re-import churn)."""

from __future__ import annotations

import asyncio
import subprocess
from collections.abc import Awaitable, Callable
from typing import Any

import meeting_scribe.wifi_wan as wifi_wan

_VALID_UUID = "12345678-1234-4567-8901-123456789abc"
_VALID_UUID_2 = "abcdef01-2345-4789-89ab-cdef01234567"


def _build_profile(profile_id: str = _VALID_UUID, **overrides: Any) -> dict:
    base = {
        "id": profile_id,
        "ssid": "TestSSID",
        "bssid": None,
        "band": "auto",
        "psk_ref": "UPSTREAM_WIFI_PSK",
        "regdomain": "JP",
        "last_seen": None,
    }
    base.update(overrides)
    return base


class FakeRunner:
    """Records argv calls and returns staged responses keyed by argv-prefix."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        # Default stub: rc=0, empty output. Specific responders below.
        self._responders: list[tuple[Callable[[list[str]], bool], subprocess.CompletedProcess]] = []
        # Simulated NM connection set (con-name -> True). add/delete update it.
        self.nm_connections: set[str] = set()
        # Per-name field stage for _read_live_profile responses. Maps
        # connection-name → {nmcli-field-name: value}. Populate via
        # :meth:`stage_live_profile` to simulate post-reboot recovery,
        # pre-rotation stamps, etc.
        self.live_profile_stage: dict[str, dict[str, str]] = {}

    def stage_live_profile(self, name: str, **fields: str) -> None:
        """Stage the field:value response for ``_read_live_profile(name)``.

        ``fields`` keys are the bare nmcli field names, e.g.
        ``key_mgmt="wpa-psk"``, ``ssid="TestSSID"``. They get prefixed
        to the full nmcli form internally so call sites stay terse.

        ``user_data`` is a legacy alias from the old NM ``connection.user-data``
        stamping mechanism. Ubuntu 24.04's nmcli 1.46.0 strips that property,
        so stamps moved to a JSON sidecar (``_write_stamp`` /
        ``_read_stamp``). This helper parses the ``user_data`` string into
        psk-ref + psk-hash and writes them directly to the sidecar - keeping
        the test call shape stable across the migration.
        """
        prefix_map = {
            "key_mgmt": "802-11-wireless-security.key-mgmt",
            "ssid": "802-11-wireless.ssid",
            "bssid": "802-11-wireless.bssid",
            "band": "802-11-wireless.band",
        }
        staged = self.live_profile_stage.setdefault(name, {})
        for k, v in fields.items():
            if k == "user_data":
                self._stage_user_data(name, v)
                continue
            staged[prefix_map.get(k, k)] = v

    @staticmethod
    def _stage_user_data(name: str, raw: str) -> None:
        """Parse ``meeting-scribe.psk-ref = X, meeting-scribe.psk-hash = Y`` → sidecar."""
        psk_ref = ""
        psk_hash = ""
        for entry in (raw or "").split(","):
            entry = entry.strip()
            if "=" not in entry:
                continue
            k, _, v = entry.partition("=")
            k = k.strip()
            v = v.strip()
            if k == "meeting-scribe.psk-ref":
                psk_ref = v
            elif k == "meeting-scribe.psk-hash":
                psk_hash = v
        wifi_wan._write_stamp(name, psk_ref, psk_hash)

    def respond(
        self,
        match: Callable[[list[str]], bool],
        *,
        rc: int = 0,
        stdout: str = "",
        stderr: str = "",
    ) -> None:
        proc = subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr=stderr)
        self._responders.append((match, proc))

    def respond_prefix(self, prefix: list[str], **kwargs: Any) -> None:
        def _matches(argv: list[str]) -> bool:
            return argv[: len(prefix)] == prefix

        self.respond(_matches, **kwargs)

    async def __call__(self, argv: list[str], timeout: float) -> subprocess.CompletedProcess:
        self.calls.append(list(argv))

        # Auto-track simulated NM state for show/add/delete.
        if argv[:4] == ["nmcli", "-t", "-f", "NAME"] and argv[4:6] == ["con", "show"]:
            return subprocess.CompletedProcess(
                args=argv,
                returncode=0,
                stdout="\n".join(sorted(self.nm_connections)) + "\n",
                stderr="",
            )
        # ``nmcli -t -f <_LIVE_PROFILE_FIELDS> con show <name>`` - used
        # by _read_live_profile. We match the SHAPE of that query
        # specifically (multi-field list starting with
        # ``802-11-wireless-security.key-mgmt``) rather than every
        # ``nmcli -t -f`` to avoid intercepting unrelated lookups like
        # ``nmcli -t -f NAME,DEVICE con show --active`` (wired claim) or
        # ``nmcli -t -f ipv4.route-metric con show <name>`` (route
        # metric read).
        #
        # Real nmcli returns rc=10 when the connection doesn't exist;
        # rc=0 with field:value lines otherwise.
        if (
            argv[:3] == ["nmcli", "-t", "-f"]
            and len(argv) >= 7
            and argv[4:6] == ["con", "show"]
            and "," in argv[3]
            and argv[3].startswith("802-11-wireless-security.key-mgmt")
        ):
            name = argv[6]
            if name not in self.nm_connections:
                return subprocess.CompletedProcess(
                    args=argv,
                    returncode=10,
                    stdout="",
                    stderr=f"Error: {name} - no such connection profile.\n",
                )
            # Connection exists. Build a default field:value response
            # based on staged metadata (or empty values if nothing
            # was staged). Tests can override per-name via
            # ``stage_live_profile``.
            fields = argv[3].split(",")
            staged = self.live_profile_stage.get(name, {})
            lines = [f"{f}:{staged.get(f, '')}" for f in fields]
            return subprocess.CompletedProcess(
                args=argv,
                returncode=0,
                stdout="\n".join(lines) + "\n",
                stderr="",
            )
        if argv[:3] == ["nmcli", "con", "add"]:
            try:
                name_idx = argv.index("con-name") + 1
                self.nm_connections.add(argv[name_idx])
            except ValueError:
                pass
        if argv[:3] == ["nmcli", "con", "delete"]:
            name = argv[3] if len(argv) > 3 else ""
            self.nm_connections.discard(name)

        # Then any custom responder.
        for match, resp in self._responders:
            if match(argv):
                return subprocess.CompletedProcess(
                    args=argv, returncode=resp.returncode, stdout=resp.stdout, stderr=resp.stderr
                )
        # Default: rc=0, empty output.
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout="", stderr="")


def _run(coro: Awaitable[Any]) -> Any:
    return asyncio.run(coro)
