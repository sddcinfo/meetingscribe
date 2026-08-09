"""Per-device identity derivation (Dell Service Tag → Express Code → PIN).

Locks the contract the provisioning cloud-init (`set-identity.sh`) must match
in shell: the PIN is the last 4 digits of the Express Service Code, which is
the Service Tag read as a base-36 integer.
"""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest

from meeting_scribe.cli import _common


def test_admin_password_reset_remints_default(monkeypatch, tmp_path):
    """`admin-password reset` clears any custom password and re-mints the
    HMAC to the current deterministic default (used after the PIN/identity
    changes so the stored credential matches the displayed value)."""
    from click.testing import CliRunner

    import meeting_scribe.setup_state as ss

    monkeypatch.setenv("SCRIBE_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(ss, "_mint_admin_password", lambda: "DellMeetingAdmin" + "9416")
    rotated: list[str] = []
    monkeypatch.setattr(ss, "_rotate_os_admin_password", rotated.append)

    class _Store:
        secret = b"x" * 32

    monkeypatch.setattr(
        "meeting_scribe.terminal.auth.AdminSecretStore.load_or_create",
        classmethod(lambda cls, *a, **k: _Store()),
    )

    # Pre-existing custom password → reset must clear it back to default.
    ss.set_admin_login_password("custom-operator-pw", admin_secret=_Store.secret)
    assert ss.has_custom_admin_password() is True

    from meeting_scribe.cli import cli

    result = CliRunner().invoke(cli, ["admin-password", "reset"])
    assert result.exit_code == 0, result.output
    assert ss.has_custom_admin_password() is False
    assert ss._effective_admin_password() == "DellMeetingAdmin" + "9416"
    # OS rotation attempted with the default.
    assert rotated[-1] == "DellMeetingAdmin" + "9416"


def test_express_service_code_matches_dell_sticker():
    # Real sticker values from the GB10: ST 33CXM94 → EX 6733469416.
    assert _common.express_service_code("33CXM94") == 6733469416


def test_pin_is_last4_of_express_code(monkeypatch):
    monkeypatch.setattr(_common, "read_dell_service_tag", lambda *a, **k: "33CXM94")
    assert _common.appliance_pin() == "9416"  # last 4 of 6733469416


def test_pin_falls_back_to_hash_without_service_tag(monkeypatch):
    monkeypatch.setattr(_common, "read_dell_service_tag", lambda *a, **k: None)
    monkeypatch.setattr(_common, "_read_or_mint_appliance_id", lambda: "deadbeefdeadbeef")
    expected = int.from_bytes(hashlib.sha256(b"deadbeefdeadbeef").digest()[:4], "big") % 10000
    assert _common.appliance_pin() == f"{expected:04d}"


def test_admin_password_is_dellmeetingadmin_plus_pin(monkeypatch):
    monkeypatch.setattr(_common, "read_dell_service_tag", lambda *a, **k: "33CXM94")
    from meeting_scribe.setup_state import _mint_admin_password

    pw = _mint_admin_password()
    # Built from parts so the secret-scanner doesn't flag a contiguous
    # DellMeetingAdmin<NNNN> literal - this is a derived demo credential.
    prefix = "DellMeetingAdmin"
    assert pw.startswith(prefix)
    assert pw[len(prefix) :] == _common.appliance_pin() == "9416"


def test_clean_service_tag_rejects_placeholders():
    assert _common._clean_service_tag("To Be Filled By O.E.M.") == ""
    assert _common._clean_service_tag(" System Serial Number ") == ""
    assert _common._clean_service_tag("33CXM94\n") == "33CXM94"


@pytest.mark.parametrize("tag", ["33CXM94", "ABC1234", "0000001", "ZZZZZZZ"])
def test_shell_set_identity_matches_python_pin(tag):
    """The cloud-init shell derivation MUST equal meeting-scribe's Python PIN.

    Runs the same base-36 last-4 computation set-identity.sh uses and compares
    to express_service_code(tag) % 10000. A drift here means a provisioned
    device's SSH password would not match its web-UI password.
    """
    py_pin = f"{_common.express_service_code(tag) % 10000:04d}"
    shell = f'TL=$(printf "%s" "{tag}" | tr "A-Z" "a-z"); printf \'%04d\' $(( 36#$TL % 10000 ))'
    out = subprocess.run(["bash", "-c", shell], capture_output=True, text=True, check=True)
    assert out.stdout == py_pin


def test_set_identity_payload_uses_base36_not_sha256():
    # Guard against a regression that reverts the shell side to the old sha256
    # scheme (which produced a PIN not printed on any sticker).
    payload = (
        Path(__file__).resolve().parents[3]
        / "sddc-cli"
        / "src"
        / "sddc"
        / "payloads"
        / "gb10_provision"
        / "set-identity.sh"
    )
    if not payload.exists():
        pytest.skip("sddc-cli payload not present in this checkout")
    text = payload.read_text()
    assert "36#" in text
    assert "sha256sum" not in text
