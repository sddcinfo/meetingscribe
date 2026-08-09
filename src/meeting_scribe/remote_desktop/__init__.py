"""Direction B: the GB10's own headless X11 desktop, streamed to a
browser over WebRTC and driven by remote input.

Runs entirely as the dedicated unprivileged ``ms-remote`` user:

* :mod:`meeting_scribe.remote_desktop.xsession` - supervises Xvfb + a
  lightweight window manager on a virtual display (no DRM/KMS, so it
  never contends with the cage HDMI kiosk).
* :mod:`meeting_scribe.remote_desktop.stream` - a GStreamer ``webrtcbin``
  daemon that captures that display (``ximagesrc`` -> NVENC ``nvh264enc``),
  registers as the loopback-only ``desktop`` source via the shared
  systemd secret, and relays SDP/ICE through the meeting-scribe hub.
* :mod:`meeting_scribe.remote_desktop.input_inject` - turns the browser's
  pointer/keyboard DataChannel messages into XTEST events on that display.

These modules run under the SYSTEM ``/usr/bin/python3`` (apt
``python3-gi`` / ``python3-xlib`` / ``python3-websockets``), NOT the repo
mise venv, so they must stay import-light (no FastAPI / server imports).
"""
