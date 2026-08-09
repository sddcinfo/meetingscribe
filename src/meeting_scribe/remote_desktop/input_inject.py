"""Inject browser pointer/keyboard events into the headless X display.

The viewer page (``static/js/desktop.js``) sends compact JSON over a
WebRTC DataChannel; the ``ms-remote`` stream daemon hands each message to
:meth:`InputInjector.apply`, which replays it via XTEST on the daemon's
*own* Xvfb display. Injector and X server are the same unprivileged user,
so no ``/dev/uinput`` / ``input``-group privilege is needed.

Wire protocol (see desktop.js):
    {t:"mm", x, y}            pointer move, x/y in 0..1 of the desktop
    {t:"md"|"mu", b}          button down/up (b: 0=left,1=middle,2=right)
    {t:"sc", dy}              wheel (dy<0 = scroll up)
    {t:"kd"|"ku", key, code}  key down/up (browser KeyboardEvent fields)
"""

from __future__ import annotations

import logging

from Xlib import XK, X, display
from Xlib.ext import xtest

logger = logging.getLogger(__name__)

# Browser pointer button (0/1/2) -> X button number (1/2/3).
_BUTTON_MAP = {0: 1, 1: 2, 2: 3}

# Non-printable browser KeyboardEvent.key -> X keysym name (resolved to a
# keysym via XK.string_to_keysym). Printable keys (e.g. "a", "A", "7",
# "?") are resolved directly from the key string.
_SPECIAL_KEYS = {
    "Enter": "Return",
    "Backspace": "BackSpace",
    "Tab": "Tab",
    "Escape": "Escape",
    " ": "space",
    "ArrowLeft": "Left",
    "ArrowRight": "Right",
    "ArrowUp": "Up",
    "ArrowDown": "Down",
    "Home": "Home",
    "End": "End",
    "PageUp": "Prior",
    "PageDown": "Next",
    "Insert": "Insert",
    "Delete": "Delete",
    "Shift": "Shift_L",
    "Control": "Control_L",
    "Alt": "Alt_L",
    "Meta": "Super_L",
    "CapsLock": "Caps_Lock",
    "ContextMenu": "Menu",
}
for _n in range(1, 13):
    _SPECIAL_KEYS[f"F{_n}"] = f"F{_n}"


class InputInjector:
    """Replays remote input on a single X display via XTEST."""

    def __init__(self, display_name: str) -> None:
        self._display = display.Display(display_name)
        root = self._display.screen().root
        geom = root.get_geometry()
        self._w = geom.width
        self._h = geom.height

    def close(self) -> None:
        try:
            self._display.close()
        except Exception:
            pass

    @staticmethod
    def _keysym(key: str) -> int:
        name = _SPECIAL_KEYS.get(key)
        if name is not None:
            return XK.string_to_keysym(name)
        if isinstance(key, str) and len(key) == 1:
            # Map the browser's character straight to an X keysym. XK.string_to_keysym
            # is a keysym-NAME lookup ("numbersign", not "#"), so it returns 0 for
            # every shifted symbol and the key is silently dropped. The X keysym for a
            # character is its Latin-1 codepoint (or 0x01000000 + codepoint for other
            # Unicode); the browser sends Shift as its own event, so holding it plus
            # this keycode yields "#", "$", etc.
            cp = ord(key)
            return cp if cp <= 0xFF else 0x01000000 + cp
        return 0

    def apply(self, msg: dict) -> None:
        """Replay one input message. Unknown/malformed messages are ignored."""
        t = msg.get("t")
        if t == "mm":
            x = int(float(msg.get("x", 0)) * self._w)
            y = int(float(msg.get("y", 0)) * self._h)
            xtest.fake_input(self._display, X.MotionNotify, x=x, y=y)
        elif t in ("md", "mu"):
            btn = _BUTTON_MAP.get(int(msg.get("b", 0)))
            if btn is None:
                return
            event = X.ButtonPress if t == "md" else X.ButtonRelease
            xtest.fake_input(self._display, event, btn)
        elif t == "sc":
            btn = 4 if float(msg.get("dy", 0)) < 0 else 5
            xtest.fake_input(self._display, X.ButtonPress, btn)
            xtest.fake_input(self._display, X.ButtonRelease, btn)
        elif t in ("kd", "ku"):
            keysym = self._keysym(msg.get("key", ""))
            if not keysym:
                return
            keycode = self._display.keysym_to_keycode(keysym)
            if not keycode:
                return
            event = X.KeyPress if t == "kd" else X.KeyRelease
            xtest.fake_input(self._display, event, keycode)
        else:
            return
        self._display.sync()
