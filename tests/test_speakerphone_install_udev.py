"""Tests for the udev rule body installed by
``meeting-scribe speakerphone install``.

The rule body lives as a string constant in
``meeting_scribe.cli.speakerphone._UDEV_RULE_BODY`` and is written to
``/etc/udev/rules.d/99-sddc-speakerphone.rules``. The body covers the one supported PID (8223, the Dell SP325) with four
contracts:

  1. event* nodes get plugdev access for the button-press listener
  2. hidraw* nodes get plugdev access for LED control
  3. The USB device root gets plugdev access for libusb vendor-HID
     writes from ``sp325_hid.Sp325HidClient``
  4. USB autosuspend is disabled on the device so the kernel cannot
     suspend the SP325 during idle (resume defaults the DSP back to
     narrowband; the wideband HID commands are runtime-only and would
     need to be re-applied on every resume otherwise)

These tests pin the contract elements so a future edit cannot silently
drop one of them. The legacy SP3022 PIDs (8222 / 8205) were removed: the
appliance supports the SP325 only.
"""

from __future__ import annotations

from meeting_scribe.cli import speakerphone as sp_cli

SP_PIDS: tuple[str, ...] = ("8223",)


def test_udev_rule_grants_event_node_access_for_every_sp_pid() -> None:
    """plugdev rw on the event* node - needed by the listener daemon
    to read consumer-key button presses."""
    body = sp_cli._UDEV_RULE_BODY
    for pid in SP_PIDS:
        marker = (
            f'SUBSYSTEMS=="usb", ATTRS{{idVendor}}=="413c", '
            f'ATTRS{{idProduct}}=="{pid}", \\\n'
            f'  KERNEL=="event*", GROUP="plugdev", MODE="0660", '
            'TAG+="uaccess"'
        )
        assert marker in body, f"missing event* rule for PID {pid}"


def test_udev_rule_grants_hidraw_node_access_for_every_sp_pid() -> None:
    """plugdev rw on the hidraw* node - needed by the LED writer."""
    body = sp_cli._UDEV_RULE_BODY
    for pid in SP_PIDS:
        marker = (
            f'SUBSYSTEMS=="usb", ATTRS{{idVendor}}=="413c", '
            f'ATTRS{{idProduct}}=="{pid}", \\\n'
            f'  KERNEL=="hidraw*", GROUP="plugdev", MODE="0660", '
            'TAG+="uaccess"'
        )
        assert marker in body, f"missing hidraw* rule for PID {pid}"


def test_udev_rule_grants_usb_device_root_access_for_every_sp_pid() -> None:
    """Device-root /dev/bus/usb/*/* access - required for libusb
    SET_REPORT control transfers (sp325_hid uses libusb, not hidraw,
    because the SP325 firmware ignores vendor reports delivered via
    hidraw - sp325_hid.py:259-272)."""
    body = sp_cli._UDEV_RULE_BODY
    for pid in SP_PIDS:
        marker = (
            f'SUBSYSTEM=="usb", ATTR{{idVendor}}=="413c", '
            f'ATTR{{idProduct}}=="{pid}", \\\n'
            f'  MODE="0660", GROUP="plugdev", TAG+="uaccess"'
        )
        assert marker in body, f"missing usb-root rule for PID {pid}"


def test_udev_rule_disables_autosuspend_for_every_sp_pid() -> None:
    """USB autosuspend MUST be disabled on the SP325 family.

    Why: the SP325's wideband DSP state is runtime-only (Linux has no
    public NVRAM-write path). Kernel autosuspend can suspend the
    device after idle; on resume the DSP starts in narrowband-default
    and our HID wideband commands need to be re-applied. Disabling
    autosuspend keeps the DSP state stable across the long idle
    periods between meetings.

    The ``TEST==`` guard prevents "attribute not present" udev errors
    during the very early-boot pass before the power/ sysfs tree is
    populated.
    """
    body = sp_cli._UDEV_RULE_BODY
    for pid in SP_PIDS:
        marker = (
            f'SUBSYSTEM=="usb", ATTR{{idVendor}}=="413c", '
            f'ATTR{{idProduct}}=="{pid}", \\\n'
            f'  TEST=="power/control", ATTR{{power/control}}="on", \\\n'
            f'  ATTR{{power/autosuspend_delay_ms}}="-1"'
        )
        assert marker in body, f"missing autosuspend-disable rule for PID {pid}"


def test_udev_rule_path_is_systemwide() -> None:
    """The rule MUST live in /etc/udev/rules.d/ (system-wide).

    Per-user udev rules are not a thing; the kernel's udev daemon is
    root-owned and reads only from system paths.
    """
    assert str(sp_cli._UDEV_RULE_PATH) == "/etc/udev/rules.d/99-sddc-speakerphone.rules"
