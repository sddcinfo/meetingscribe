"""GStreamer ``webrtcbin`` desktop-source daemon (Direction B).

Captures the headless Xvfb display (``ximagesrc`` -> NVENC ``nvh264enc``),
connects to the meeting-scribe signaling hub as the loopback-only
``desktop`` *source* (authorized by the systemd-delivered shared secret -
never a cookie), and on the viewer's arrival builds the offer. An "input"
DataChannel carries pointer/keyboard events back, replayed via XTEST.

Runs as unprivileged ``ms-remote`` under the system python (apt
``python3-gi`` / ``python3-websockets`` / ``python3-xlib``). GLib drives
the GStreamer pipeline on a background thread; asyncio owns the signaling
WebSocket. webrtcbin signals (fired on the GLib thread) marshal their
sends back onto the asyncio loop.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import threading

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstSdp", "1.0")
gi.require_version("GstWebRTC", "1.0")
from gi.repository import GLib, Gst, GstSdp, GstWebRTC

# Relative import so this package works both in-repo (as
# meeting_scribe.remote_desktop) and vendored standalone (as remote_desktop)
# under the system python the daemon actually runs on.
from . import discovery
from .input_inject import InputInjector

logger = logging.getLogger(__name__)

# Physical mode captures the real seat0 console instead of the sandbox Xvfb; the
# display + cookie are published by the root auth helper (see discovery.py).
_PHYSICAL = os.environ.get("SCRIBE_REMOTE_PHYSICAL") == "1"
_DISPLAY = os.environ.get("DISPLAY", ":99")
_KIOSK_PORT = int(os.environ.get("SCRIBE_KIOSK_LISTENER_PORT", "8444"))
_SIGNALING_URL = f"ws://127.0.0.1:{_KIOSK_PORT}/api/ws/screen/source"
_FPS = int(os.environ.get("SCRIBE_REMOTE_FPS", "30"))
_BITRATE_KBPS = int(os.environ.get("SCRIBE_REMOTE_BITRATE_KBPS", "8000"))
_RECONNECT_S = 3.0
_FOLLOW_INTERVAL_S = 1.5

# ximagesrc(Xvfb) -> H.264 -> RTP -> webrtcbin. The encoder fragment is
# chosen per-session by start(): hardware NVENC when the GPU can still
# create a CUDA context, else a CPU encoder. H.264 (the only NVENC codec on
# the GB10 - no AV1) is universally browser-decodable either way.
#
# Why the fallback exists: the GB10 has UNIFIED memory (GPU memory == system
# RAM, ~121 GB). When other GPU workloads (the k3s vLLM/TTS pods) consume
# most of it, NVENC cannot create even a minimal CUDA context and fails with
# CUDA_ERROR_OUT_OF_MEMORY (surfaced opaquely by GStreamer as "Could not
# initialize supporting library"). Software encode needs no CUDA context, so
# desktop streaming keeps working - degraded, not dead - until memory frees.
# Low-delay CBR with a one-frame VBV cap. Without the cap NVENC emits
# keyframes 20-50x the average frame size, and webrtcbin (which has no
# pacer) blasts each one into the AP's WiFi queue as a line-rate burst of
# 150+ packets. The queue trims the tail, the browser loses a fragment,
# and until a keyframe survives intact the picture stays frozen: the
# browser then PLI-requests more keyframes, whose bursts clip the same
# way (a self-sustaining freeze). Capping every frame to one frame's
# bitrate budget keeps keyframes a few packets long; detail on a static
# scene refines over the following frames.
_ENC_HW = (
    "nvh264enc bitrate={bitrate} gop-size={gop} preset=low-latency-hq "
    "rc-mode=cbr-ld-hq vbv-buffer-size={vbv} zerolatency=true"
)
_ENC_SW = "openh264enc rate-control=bitrate bitrate={bitrate_bps} gop-size={gop} complexity=0"

_PIPELINE = (
    "webrtcbin name=sendrecv bundle-policy=max-bundle "
    "ximagesrc display-name={display} use-damage=0 show-pointer=true ! "
    "video/x-raw,framerate={fps}/1 ! videoconvert ! queue max-size-buffers=2 ! "
    "{enc} ! h264parse ! "
    "rtph264pay config-interval=-1 pt=96 ! "
    "application/x-rtp,media=video,encoding-name=H264,payload=96 ! sendrecv."
)

# Cheap throwaway pipeline: bring NVENC to PAUSED on a single tiny frame. If
# that fails (CUDA OOM), the real session uses the CPU encoder instead.
_HW_PROBE = "videotestsrc num-buffers=1 ! video/x-raw,width=320,height=240 ! videoconvert ! {enc} ! fakesink"


def _hw_encoder_available() -> bool:
    """Probe whether NVENC can open a CUDA context right now.

    Returns False when the GB10's unified memory is exhausted
    (CUDA_ERROR_OUT_OF_MEMORY) so the caller falls back to CPU encoding.
    """
    enc = _ENC_HW.format(bitrate=_BITRATE_KBPS, gop=_FPS * 2, vbv=_BITRATE_KBPS // _FPS)
    try:
        pipe = Gst.parse_launch(_HW_PROBE.format(enc=enc))
    except Exception:
        logger.exception("NVENC probe failed to parse; assuming unavailable")
        return False
    pipe.set_state(Gst.State.PAUSED)
    ret = pipe.get_state(3 * Gst.SECOND)[0]
    pipe.set_state(Gst.State.NULL)
    return ret != Gst.StateChangeReturn.FAILURE


def _read_secret() -> str:
    """Read the shared source secret from the systemd credential dir, or
    the well-known path as a fallback (e.g. when run outside systemd)."""
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    candidates = []
    if cred_dir:
        candidates.append(os.path.join(cred_dir, "screen-source"))
    candidates.append(
        os.environ.get("SCRIBE_SCREEN_SOURCE_SECRET_PATH", "/etc/meeting-scribe/screen-source.key")
    )
    for path in candidates:
        try:
            with open(path, encoding="utf-8") as fh:
                value = fh.read().strip()
            if value:
                return value
        except OSError:
            continue
    raise RuntimeError("screen-source secret not found")


def _resolve_display() -> str:
    """Return the display to capture, wiring XAUTHORITY for physical mode.

    Sandbox mode uses the fixed Xvfb ``:99``. Physical mode reads the display +
    copied cookie the root auth helper published and points DISPLAY/XAUTHORITY at
    them BEFORE the ximagesrc pipeline and the XTEST injector open the display.
    Raises when the seat0 display is not published yet so ``start()`` fails the
    signaling session and the reconnect loop retries.
    """
    if not _PHYSICAL:
        return _DISPLAY
    display, xauth = discovery.read_published()
    if not display or not xauth:
        raise RuntimeError("physical seat0 display not published yet")
    os.environ["DISPLAY"] = display
    os.environ["XAUTHORITY"] = xauth
    return display


def _published_token() -> tuple[str | None, int]:
    """Identity of the currently published seat0 display (value + cookie mtime).

    The follow watcher compares this to what ``start()`` captured; a change means
    a greeter -> session handoff (or cookie refresh), so the session reconnects.
    """
    try:
        mtime = os.stat(discovery.XAUTH_FILE).st_mtime_ns
    except OSError:
        mtime = 0
    display, _ = discovery.read_published()
    return display, mtime


class WebRTCSource:
    """Owns the GStreamer pipeline for one signaling connection."""

    def __init__(self, loop: asyncio.AbstractEventLoop, ws) -> None:
        self._loop = loop
        self._ws = ws
        self._pipe: Gst.Element | None = None
        self._webrtc: Gst.Element | None = None
        self._input_channel = None
        self._injector: InputInjector | None = None
        self._sink_id: str | None = None
        self._encoder_kind: str | None = None
        # In physical mode, the (display, cookie-mtime) a live pipeline captured;
        # set only after PLAYING, cleared on stop. The follow watcher reads it.
        self.current_pair: tuple[str | None, int] | None = None

    # -- send marshaling (GLib thread -> asyncio loop) --
    def _send(self, obj: dict) -> None:
        # Tag every source->sink message with the sink id the hub routes on.
        if self._sink_id is not None:
            obj = {**obj, "to": self._sink_id}
        asyncio.run_coroutine_threadsafe(self._ws.send(json.dumps(obj)), self._loop)

    # -- lifecycle --
    def start(self, sink_id: str) -> None:
        self._sink_id = sink_id
        if self._pipe is not None:
            return
        display = _resolve_display()
        if _hw_encoder_available():
            enc = _ENC_HW.format(bitrate=_BITRATE_KBPS, gop=_FPS * 2, vbv=_BITRATE_KBPS // _FPS)
            self._encoder_kind = "nvenc (hardware)"
        else:
            enc = _ENC_SW.format(bitrate_bps=_BITRATE_KBPS * 1000, gop=_FPS * 2)
            self._encoder_kind = "openh264 (software fallback)"
            logger.warning(
                "NVENC unavailable (CUDA context out of memory - the GB10's "
                "unified memory is exhausted by other GPU workloads); using "
                "the CPU encoder. Desktop video quality/latency is reduced "
                "until GPU memory frees."
            )
        logger.info("desktop encoder: %s", self._encoder_kind)
        desc = _PIPELINE.format(display=display, fps=_FPS, enc=enc)
        self._pipe = Gst.parse_launch(desc)
        bus = self._pipe.get_bus()
        bus.add_signal_watch()
        bus.connect("message::error", self._on_bus_error)
        bus.connect("message::warning", self._on_bus_warning)
        self._webrtc = self._pipe.get_by_name("sendrecv")
        self._webrtc.connect("on-negotiation-needed", self._on_negotiation_needed)
        self._webrtc.connect("on-ice-candidate", self._on_ice_candidate)
        # NACK/RTX stays OFF. do-nack=True on this pad-requested transceiver
        # makes webrtcbin 1.24.2 SIGABRT when the browser's answer enables RTX
        # (_connect_rtpfunnel: assertion failed: (stream); a pinned payloader
        # ssrc does not help). Loss resilience comes from the one-frame VBV cap
        # instead: keyframes are a few packets, so a WiFi drop costs one PLI
        # round trip, not a burst-clipped keyframe spiral. Re-test do-nack on a
        # GStreamer upgrade; scripts/desktop_stream_smoke.py catches the crash.
        # webrtcbin must be at least READY before it can create a data
        # channel (in NULL state create-data-channel returns None). Bring the
        # pipeline to READY first, create the input channel, THEN go PLAYING
        # so the single negotiation carries both the video and data m-lines.
        self._pipe.set_state(Gst.State.READY)
        # The daemon (offerer) creates the input channel; the browser
        # receives it (ondatachannel) and sends events over it.
        self._input_channel = self._webrtc.emit("create-data-channel", "input", None)
        if self._input_channel is not None:
            self._input_channel.connect("on-message-string", self._on_input)
        else:
            logger.error("create-data-channel returned None; input disabled")
        try:
            self._injector = InputInjector(display)
        except Exception:
            logger.exception("input injector unavailable; viewing only")
        self._pipe.set_state(Gst.State.PLAYING)
        # Record the captured display only after PLAYING so a failed start never
        # leaves a stale pair that would suppress the follow-watcher reconnect.
        self.current_pair = _published_token() if _PHYSICAL else None
        logger.info("pipeline PLAYING on %s; offering to viewer", display)

    def stop(self) -> None:
        self._sink_id = None
        self.current_pair = None
        if self._pipe is not None:
            # Drop the bus signal watch armed in start(). set_state(NULL) does
            # NOT remove it, so the GstBus + its GSource (and the self-bound
            # message::error/warning handlers holding this object alive) would
            # leak one per teardown, and physical mode tears down + reconnects
            # on every greeter->session handoff and cookie refresh.
            bus = self._pipe.get_bus()
            if bus is not None:
                bus.remove_signal_watch()
            self._pipe.set_state(Gst.State.NULL)
            self._pipe = None
            self._webrtc = None
            self._input_channel = None
        if self._injector is not None:
            self._injector.close()
            self._injector = None

    # -- webrtc negotiation (GLib thread) --
    def _on_bus_error(self, _bus, message) -> None:
        err, dbg = message.parse_error()
        logger.error("pipeline error: %s | %s", err.message, dbg)

    def _on_bus_warning(self, _bus, message) -> None:
        warn, dbg = message.parse_warning()
        logger.warning("pipeline warning: %s | %s", warn.message, dbg)

    def _on_negotiation_needed(self, element: Gst.Element) -> None:
        logger.info("on-negotiation-needed; creating offer")
        promise = Gst.Promise.new_with_change_func(self._on_offer_created, element, None)
        element.emit("create-offer", None, promise)

    def _on_offer_created(self, promise: Gst.Promise, element: Gst.Element, _data) -> None:
        try:
            promise.wait()
            reply = promise.get_reply()
            offer = reply.get_value("offer") if reply is not None else None
            if offer is None or offer.sdp is None:
                logger.error("create-offer produced no SDP")
                return
            element.emit("set-local-description", offer, Gst.Promise.new())
            sdp = offer.sdp.as_text()
            logger.info(
                "offer created (%d bytes; video=%s data=%s); sending to viewer",
                len(sdp),
                "m=video" in sdp,
                "m=application" in sdp,
            )
            self._send({"type": "offer", "sdp": sdp})
        except Exception:
            logger.exception("offer creation/send failed")

    def _on_ice_candidate(self, _element: Gst.Element, mline: int, candidate: str) -> None:
        self._send({"type": "ice", "candidate": {"candidate": candidate, "sdpMLineIndex": mline}})

    def _on_input(self, _channel, message: str) -> None:
        if self._injector is None:
            return
        # This module runs under the SYSTEM python 3.12 (see module
        # docstring), which predates PEP 758: a multi-type ``except (A, B)``
        # would be rewritten paren-free by ruff (target 3.14) and then fail
        # to parse at runtime here. So catch broadly with a single type.
        try:
            self._injector.apply(json.loads(message))
        except Exception:
            logger.debug("ignored malformed input message", exc_info=True)

    # -- signaling from the peer (asyncio thread) --
    def on_answer(self, sdp_text: str) -> None:
        if self._webrtc is None:
            return
        _ret, sdpmsg = GstSdp.SDPMessage.new_from_text(sdp_text)
        answer = GstWebRTC.WebRTCSessionDescription.new(GstWebRTC.WebRTCSDPType.ANSWER, sdpmsg)
        self._webrtc.emit("set-remote-description", answer, Gst.Promise.new())

    def on_remote_ice(self, mline: int, candidate: str) -> None:
        if self._webrtc is not None:
            self._webrtc.emit("add-ice-candidate", mline, candidate)


async def _follow(ws, source: WebRTCSource) -> None:
    """Physical mode: end the session when the seat0 display changes.

    Runs as an asyncio task on the same loop as the message handler, so it only
    ever touches ``ws``/``source`` cooperatively (no cross-thread races). A
    changed (display, cookie-mtime) means the greeter handed off to a user
    session (or the cookie refreshed); closing the socket makes ``_session``
    return so the reconnect loop re-resolves and follows the new display.
    """
    while True:
        await asyncio.sleep(_FOLLOW_INTERVAL_S)
        pair = source.current_pair
        if pair is None:
            continue
        now = _published_token()
        if now != pair:
            logger.info("seat0 display changed (%s -> %s); reconnecting", pair, now)
            await ws.close()
            return


async def _session(secret: str) -> None:
    import websockets

    loop = asyncio.get_running_loop()
    async with websockets.connect(_SIGNALING_URL, ping_interval=20) as ws:
        await ws.send(json.dumps({"type": "hello", "secret": secret}))
        source = WebRTCSource(loop, ws)
        watcher = asyncio.create_task(_follow(ws, source)) if _PHYSICAL else None
        try:
            async for raw in ws:
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                kind = msg.get("type")
                if kind == "sink-joined":
                    # desktop is 1:1; a fresh sink replaces any prior one.
                    source.stop()
                    source.start(str(msg.get("sink")))
                elif kind == "answer":
                    source.on_answer(msg.get("sdp", ""))
                elif kind == "ice" and msg.get("candidate"):
                    cand = msg["candidate"]
                    source.on_remote_ice(cand.get("sdpMLineIndex", 0), cand.get("candidate", ""))
                elif kind in ("sink-left", "superseded"):
                    source.stop()
        finally:
            if watcher is not None:
                watcher.cancel()
            source.stop()


async def _main_async() -> None:
    secret = _read_secret()
    while True:
        try:
            await _session(secret)
        except Exception as exc:
            logger.warning("signaling session ended (%s); reconnecting", exc)
        await asyncio.sleep(_RECONNECT_S)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s remote-stream: %(message)s"
    )
    # ExecStartPre readiness gate for physical mode: block until the root helper
    # has published a seat0 display that answers, then exit so the daemon starts.
    if "--wait-display" in sys.argv[1:]:
        sys.exit(0 if discovery.wait_display() else 1)
    Gst.init(None)
    glib_loop = GLib.MainLoop()
    threading.Thread(target=glib_loop.run, daemon=True).start()
    asyncio.run(_main_async())


if __name__ == "__main__":
    main()
