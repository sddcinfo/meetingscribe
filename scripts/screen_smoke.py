#!/usr/bin/env python3
"""Live end-to-end smoke test for screen streaming (Directions A + B).

Validates everything that does NOT need a real browser, against a running
meeting-scribe + remote-desktop stack on this box:

  Direction B (GB10 desktop -> viewer):
    authenticate, mint a ``/desktop`` ticket, complete a full WebRTC
    handshake with the unprivileged ms-remote daemon (ICE + DTLS), count
    decoded H.264 frames, confirm NVENC encoder utilisation, then drive
    the input DataChannel (mouse move) and verify the X pointer moved.

  Direction A (laptop -> HDMI), server relay only:
    simulate both peers - a "laptop" source with a synthetic video track
    (public listener, admin cookie + ticket) and a "kiosk" sink (loopback
    listener, real scribe_kiosk cookie) - and confirm the server relays
    media source -> sink.

  Auth gates: ``/desktop`` without a cookie is refused; the loopback
    source secret is rejected on a bad value; the kiosk bootstrap
    redirects by ``kiosk_mode``.

Runs under the SYSTEM python (apt ``python3-aiortc`` / ``python3-websockets``
/ ``python3-xlib``), NOT the mise venv. Provide the admin password and run
as root so the pointer check can read the ms-remote Xauthority:

    SCRIBE_ADMIN_PASSWORD=<pw> sudo -E /usr/bin/python3 scripts/screen_smoke.py

Exit code is non-zero if any non-skipped check fails.
"""

from __future__ import annotations

import asyncio
import json
import os
import ssl
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar

import numpy as np
from aiortc import RTCPeerConnection, RTCSessionDescription, VideoStreamTrack
from aiortc.sdp import candidate_from_sdp
from av import VideoFrame

AP = os.environ.get("SCRIBE_AP_IP", "10.42.0.1")
KIOSK_PORT = int(os.environ.get("SCRIBE_KIOSK_LISTENER_PORT", "8444"))
PW = os.environ.get("SCRIBE_ADMIN_PASSWORD", "")
XAUTH = "/run/meeting-scribe-remote/Xauthority"
RESULTS: list[tuple[str, str, str]] = []  # (name, status PASS/FAIL/SKIP, detail)


def _ssl():
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _https_opener() -> tuple[urllib.request.OpenerDirector, CookieJar]:
    jar = CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=_ssl()),
        urllib.request.HTTPCookieProcessor(jar),
    )
    return opener, jar


def _post(opener, url, data, ctype):
    body = data.encode() if isinstance(data, str) else data
    req = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": ctype})
    return opener.open(req, timeout=6)


def admin_opener() -> tuple[urllib.request.OpenerDirector, str]:
    """Authenticate as admin; return (opener, scribe_admin cookie value)."""
    opener, jar = _https_opener()
    _post(
        opener,
        f"https://{AP}/api/admin/authorize",
        urllib.parse.urlencode({"password": PW}),
        "application/x-www-form-urlencoded",
    ).read()
    cookie = next((c.value for c in jar if c.name == "scribe_admin"), None)
    if not cookie:
        raise RuntimeError("admin authorize failed (bad SCRIBE_ADMIN_PASSWORD?)")
    return opener, cookie


def mint_ticket(opener, direction: str) -> str:
    resp = _post(
        opener,
        f"https://{AP}/api/admin/screen/mint-ticket",
        json.dumps({"direction": direction}),
        "application/json",
    )
    return json.loads(resp.read())["ticket"]


def mint_kiosk_cookie(opener) -> str:
    """Mint a scribe_kiosk cookie via the nonce -> bootstrap flow."""
    nonce = json.loads(
        _post(opener, f"https://{AP}/api/admin/kiosk/mint-nonce", b"", "application/json").read()
    )["nonce"]

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *_a, **_k):
            return None

    op = urllib.request.build_opener(_NoRedirect())
    try:
        resp = op.open(f"http://127.0.0.1:{KIOSK_PORT}/kiosk-bootstrap?nonce={nonce}", timeout=6)
        setc = resp.headers.get("Set-Cookie", "")
    except urllib.error.HTTPError as e:
        setc = e.headers.get("Set-Cookie", "")
    for piece in setc.split(";"):
        if piece.strip().startswith("scribe_kiosk="):
            return piece.strip().split("=", 1)[1]
    raise RuntimeError("kiosk bootstrap did not return a cookie")


def encoder_util() -> str:
    return subprocess.run(
        ["nvidia-smi", "--query-gpu=utilization.encoder", "--format=csv,noheader"],
        capture_output=True,
        text=True,
    ).stdout.strip()


def query_pointer() -> tuple[int, int] | None:
    """Return the X pointer (root_x, root_y) on the headless display, or
    None if we cannot attach (not root / no Xauthority access)."""
    try:
        import Xlib.display

        os.environ["DISPLAY"] = ":99"
        os.environ["XAUTHORITY"] = XAUTH
        d = Xlib.display.Display(":99")
        p = d.screen().root.query_pointer()
        d.close()
        return p.root_x, p.root_y
    except Exception:
        return None


async def _ws_connect(path: str, scheme: str, host: str, headers: list[tuple[str, str]]):
    import websockets

    url = f"{scheme}://{host}{path}"
    kw = {"extra_headers": headers}
    if scheme == "wss":
        kw["ssl"] = _ssl()
    return await websockets.connect(url, **kw)


async def _pump(pc: RTCPeerConnection, ws, offerer: bool) -> None:
    """Drive signaling per the one-source-N-sinks protocol (screen-rtc.js).

    offerer (source): on ``sink-joined`` build an offer tagged ``to:<id>``;
    handle the sink's ``answer``/``ice`` (stamped ``from:<id>``).
    answerer (sink): on ``offer`` answer; handle the source's ``ice``.
    """
    async for raw in ws:
        msg = json.loads(raw)
        t = msg.get("type")
        if offerer and t == "sink-joined":
            sid = str(msg.get("sink"))
            offer = await pc.createOffer()
            await pc.setLocalDescription(offer)
            await ws.send(json.dumps({"type": "offer", "sdp": pc.localDescription.sdp, "to": sid}))
        elif (not offerer) and t == "offer":
            await pc.setRemoteDescription(RTCSessionDescription(sdp=msg["sdp"], type="offer"))
            answer = await pc.createAnswer()
            await pc.setLocalDescription(answer)
            await ws.send(json.dumps({"type": "answer", "sdp": pc.localDescription.sdp}))
        elif t == "answer":
            await pc.setRemoteDescription(RTCSessionDescription(sdp=msg["sdp"], type="answer"))
        elif t == "ice" and msg.get("candidate"):
            c = msg["candidate"]
            s = c["candidate"]
            s = s[10:] if s.startswith("candidate:") else s
            try:
                cand = candidate_from_sdp(s)
                cand.sdpMid = c.get("sdpMid")
                cand.sdpMLineIndex = c.get("sdpMLineIndex")
                await pc.addIceCandidate(cand)
            except Exception:
                pass
        elif t in ("peer-left", "superseded", "sink-left"):
            return


class _ColorTrack(VideoStreamTrack):
    """A tiny synthetic video source for the Direction-A relay test."""

    async def recv(self):
        pts, time_base = await self.next_timestamp()
        arr = np.zeros((240, 320, 3), dtype=np.uint8)
        arr[:, :, 1] = 160
        frame = VideoFrame.from_ndarray(arr, format="rgb24")
        frame.pts = pts
        frame.time_base = time_base
        return frame


async def test_direction_b() -> None:
    opener, admin = admin_opener()
    ticket = mint_ticket(opener, "desktop")
    pc = RTCPeerConnection()
    frames = {"n": 0}
    chan = {"c": None}

    @pc.on("track")
    def _t(track):
        async def rd():
            while True:
                try:
                    await track.recv()
                    frames["n"] += 1
                except Exception:
                    break

        asyncio.ensure_future(rd())

    @pc.on("datachannel")
    def _dc(channel):
        if channel.label == "input":
            chan["c"] = channel

    ws = await _ws_connect(
        "/api/ws/screen/desktop", "wss", AP, [("Cookie", f"scribe_admin={admin}")]
    )
    await ws.send(json.dumps({"type": "hello", "ticket": ticket}))
    pump = asyncio.ensure_future(_pump(pc, ws, offerer=False))
    await asyncio.sleep(5)

    ok_video = frames["n"] > 30 and pc.iceConnectionState in ("completed", "connected")
    util = encoder_util()
    RESULTS.append(
        (
            "Dir B: WebRTC video (capture->NVENC->decode)",
            "PASS" if ok_video else "FAIL",
            f"ice={pc.iceConnectionState} frames={frames['n']} encoder_util={util}",
        )
    )

    # Input path: move the pointer to two distinct points and confirm it tracks.
    before = query_pointer()
    if before is None:
        RESULTS.append(
            ("Dir B: input (DataChannel->XTEST)", "SKIP", "run as root to verify pointer")
        )
    elif chan["c"] is None:
        RESULTS.append(("Dir B: input (DataChannel->XTEST)", "FAIL", "no input datachannel opened"))
    else:
        moved = []
        for nx, ny in ((0.8, 0.8), (0.2, 0.2)):
            chan["c"].send(json.dumps({"t": "mm", "x": nx, "y": ny}))
            await asyncio.sleep(1.0)
            pos = query_pointer()
            want = (int(nx * 1920), int(ny * 1080))
            moved.append(
                pos is not None and abs(pos[0] - want[0]) < 40 and abs(pos[1] - want[1]) < 40
            )
        RESULTS.append(
            (
                "Dir B: input (DataChannel->XTEST)",
                "PASS" if all(moved) else "FAIL",
                f"pointer tracked both targets: {moved}",
            )
        )
    pump.cancel()
    await pc.close()
    await ws.close()


async def test_direction_a() -> None:
    opener, admin = admin_opener()
    ticket = mint_ticket(opener, "present")
    kiosk_cookie = mint_kiosk_cookie(opener)

    sink = RTCPeerConnection()
    src = RTCPeerConnection()
    frames = {"n": 0}

    @sink.on("track")
    def _t(track):
        async def rd():
            while True:
                try:
                    await track.recv()
                    frames["n"] += 1
                except Exception:
                    break

        asyncio.ensure_future(rd())

    src.addTrack(_ColorTrack())

    sink_ws = await _ws_connect(
        "/api/ws/screen/present",
        "ws",
        f"127.0.0.1:{KIOSK_PORT}",
        [("Cookie", f"scribe_kiosk={kiosk_cookie}")],
    )
    src_ws = await _ws_connect(
        "/api/ws/screen/present", "wss", AP, [("Cookie", f"scribe_admin={admin}")]
    )
    await src_ws.send(json.dumps({"type": "hello", "role": "source", "ticket": ticket}))
    p1 = asyncio.ensure_future(_pump(sink, sink_ws, offerer=False))
    p2 = asyncio.ensure_future(_pump(src, src_ws, offerer=True))
    await asyncio.sleep(5)

    ok = frames["n"] > 10 and sink.iceConnectionState in ("completed", "connected")
    RESULTS.append(
        (
            "Dir A: server relay (laptop->kiosk)",
            "PASS" if ok else "FAIL",
            f"sink ice={sink.iceConnectionState} frames={frames['n']}",
        )
    )
    for p in (p1, p2):
        p.cancel()
    await sink.close()
    await src.close()
    await sink_ws.close()
    await src_ws.close()


async def test_direction_a_multisink() -> None:
    """1 source -> 2 admin pop-out sinks: the hub must fan out to both.

    Mirrors present.js: the source keeps one RTCPeerConnection PER sink
    (a single PC cannot carry two independent offers).
    """
    opener, admin = admin_opener()
    sinks = []
    for _ in range(2):
        pc = RTCPeerConnection()
        box = {"n": 0}

        @pc.on("track")
        def _t(track, box=box):
            async def rd():
                while True:
                    try:
                        await track.recv()
                        box["n"] += 1
                    except Exception:
                        break

            asyncio.ensure_future(rd())

        tkt = mint_ticket(opener, "present-sink")
        ws = await _ws_connect(
            "/api/ws/screen/present", "wss", AP, [("Cookie", f"scribe_admin={admin}")]
        )
        await ws.send(json.dumps({"type": "hello", "role": "sink", "ticket": tkt}))
        sinks.append((pc, ws, box))

    src_ws = await _ws_connect(
        "/api/ws/screen/present", "wss", AP, [("Cookie", f"scribe_admin={admin}")]
    )
    await src_ws.send(
        json.dumps({"type": "hello", "role": "source", "ticket": mint_ticket(opener, "present")})
    )
    src_pcs: dict[str, RTCPeerConnection] = {}

    async def source_loop() -> None:
        async for raw in src_ws:
            msg = json.loads(raw)
            t = msg.get("type")
            if t == "sink-joined":
                sid = str(msg.get("sink"))
                pc = RTCPeerConnection()
                pc.addTrack(_ColorTrack())
                src_pcs[sid] = pc
                offer = await pc.createOffer()
                await pc.setLocalDescription(offer)
                await src_ws.send(
                    json.dumps({"type": "offer", "sdp": pc.localDescription.sdp, "to": sid})
                )
            elif t == "answer":
                pc = src_pcs.get(str(msg.get("from")))
                if pc:
                    await pc.setRemoteDescription(
                        RTCSessionDescription(sdp=msg["sdp"], type="answer")
                    )

    pumps = [asyncio.ensure_future(_pump(pc, ws, offerer=False)) for pc, ws, _ in sinks]
    pumps.append(asyncio.ensure_future(source_loop()))
    await asyncio.sleep(6)

    counts = [box["n"] for _, _, box in sinks]
    ok = all(c > 5 for c in counts)
    RESULTS.append(
        ("Dir A: 1->N fan-out (2 sinks)", "PASS" if ok else "FAIL", f"frames/sink={counts}")
    )
    for p in pumps:
        p.cancel()
    for pc in src_pcs.values():
        await pc.close()
    for pc, ws, _ in sinks:
        await pc.close()
        await ws.close()
    await src_ws.close()


def test_desktop_anon() -> None:
    """/desktop with no admin cookie must NOT serve the page (redirects to auth)."""
    try:
        resp = _https_opener()[0].open(f"https://{AP}/desktop", timeout=6)
        final = resp.geturl()
        refused = "/auth" in final or not final.rstrip("/").endswith("/desktop")
        detail = f"final_url={final}"
    except urllib.error.HTTPError as e:
        refused = e.code in (401, 403)
        detail = f"code={e.code}"
    RESULTS.append(("Auth: /desktop anon refused", "PASS" if refused else "FAIL", detail))


async def test_source_bad_secret() -> None:
    """Loopback source route must reject a wrong secret (close 4401)."""
    ws = await _ws_connect("/api/ws/screen/source", "ws", f"127.0.0.1:{KIOSK_PORT}", [])
    await ws.send(json.dumps({"type": "hello", "secret": "wrong-secret"}))
    try:
        await asyncio.wait_for(ws.recv(), timeout=4)
        res = "stayed-open"
    except Exception as e:
        res = f"closed:{getattr(e, 'code', '?')}"
    RESULTS.append(
        ("Auth: source bad-secret rejected", "PASS" if res.startswith("closed") else "FAIL", res)
    )


def test_bootstrap_redirect() -> None:
    """The kiosk bootstrap must redirect by kiosk_mode."""
    opener, _ = admin_opener()
    nonce = json.loads(
        _post(opener, f"https://{AP}/api/admin/kiosk/mint-nonce", b"", "application/json").read()
    )["nonce"]

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *_a, **_k):
            return None

    op = urllib.request.build_opener(_NoRedirect())
    try:
        resp = op.open(f"http://127.0.0.1:{KIOSK_PORT}/kiosk-bootstrap?nonce={nonce}", timeout=6)
        loc = resp.headers.get("Location", "")
    except urllib.error.HTTPError as e:
        loc = e.headers.get("Location", "")
    ok = loc in ("/kiosk?popout=view", "/screen-receiver")
    RESULTS.append(
        ("Kiosk bootstrap redirect-by-mode", "PASS" if ok else "FAIL", f"Location={loc!r}")
    )


def main() -> int:
    if not PW:
        print("ERROR: set SCRIBE_ADMIN_PASSWORD", file=sys.stderr)
        return 2
    test_bootstrap_redirect()
    test_desktop_anon()
    asyncio.run(test_source_bad_secret())
    asyncio.run(test_direction_b())
    asyncio.run(test_direction_a())
    asyncio.run(test_direction_a_multisink())

    print("\n=== screen streaming smoke ===")
    failed = 0
    for name, status, detail in RESULTS:
        mark = {"PASS": "ok ", "FAIL": "XX ", "SKIP": "-- "}[status]
        print(f"  {mark}{name:48s} {status:4s} {detail}")
        if status == "FAIL":
            failed += 1
    print(f"=== {len(RESULTS) - failed}/{len(RESULTS)} checks passed ===")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
