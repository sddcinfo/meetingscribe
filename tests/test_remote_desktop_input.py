"""Keyboard keysym resolution for the remote-desktop input injector.

The browser sends the resolved character (``e.key``), e.g. ``"#"``. Mapping it
with ``XK.string_to_keysym`` is wrong: that is a keysym-NAME lookup, so every
shifted symbol resolves to 0 and is dropped (you cannot type a password with
symbols). The injector maps the character to its X keysym by codepoint instead.

Skipped where python-xlib is absent (the daemon runs under the system python,
not the mise test venv).
"""

from __future__ import annotations

import pytest

pytest.importorskip("Xlib")

from meeting_scribe.remote_desktop.input_inject import InputInjector


def test_shifted_symbols_resolve_to_keysyms() -> None:
    ks = InputInjector._keysym
    # These are exactly the keys that returned 0 (dropped) under the old
    # string_to_keysym path; their X keysym is the Latin-1 codepoint.
    assert ks("#") == 0x23
    assert ks("$") == 0x24
    assert ks("%") == 0x25
    assert ks("@") == 0x40
    assert ks("!") == 0x21
    assert ks("&") == 0x26
    assert ks("*") == 0x2A


def test_letters_and_digits_still_resolve() -> None:
    ks = InputInjector._keysym
    assert ks("a") == 0x61
    assert ks("A") == 0x41
    assert ks("3") == 0x33


def test_named_keys_resolve() -> None:
    from Xlib import XK

    assert InputInjector._keysym("Enter") == XK.string_to_keysym("Return")
    assert InputInjector._keysym(" ") == XK.string_to_keysym("space")
    assert InputInjector._keysym("Tab") == XK.string_to_keysym("Tab")


def test_unknown_key_returns_zero() -> None:
    assert InputInjector._keysym("") == 0
    assert InputInjector._keysym("SomeMultiCharName") == 0
