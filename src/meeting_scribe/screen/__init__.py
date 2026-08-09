"""Browser-native screen streaming (WebRTC) over the AP.

Two directions, one FastAPI signaling hub:

* **present** (Direction A) - an admin's laptop browser mirrors its
  desktop *onto the GB10 HDMI output*. The laptop (``/present``) is the
  WebRTC *source*; the cage+chromium kiosk (``/screen-receiver``, on the
  loopback listener) is the *sink*. The server only relays SDP/ICE; the
  media flows peer-to-peer over the AP.
* **desktop** (Direction B) - an admin views and controls the GB10's own
  headless X11 desktop in their browser. The admin browser (``/desktop``)
  is the *viewer/sink*; an unprivileged ``ms-remote`` daemon is the
  *source*. Input travels over a WebRTC DataChannel, never the hub.

Auth model (see :mod:`meeting_scribe.routes.screen`):

* admin browser peers (``present`` source, ``desktop`` viewer) - valid
  ``scribe_admin`` cookie **plus** a single-use attach ticket
  (:mod:`meeting_scribe.screen.tickets`);
* kiosk sink (``present`` sink) - loopback listener + ``scribe_kiosk``
  cookie;
* ``ms-remote`` source (``desktop`` source) - loopback listener + a
  systemd-delivered shared secret, accepted on that one route only and
  never reusable as any cookie/admin session.
"""
