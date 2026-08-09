#!/usr/bin/env python3
"""Smoke the /desktop remote-desktop stream end to end in a real browser.

Authorizes as admin, loads /desktop in headless Chromium, and verifies the
WebRTC video actually decodes: framesDecoded must advance at a healthy rate
over the sample window. A stream can look connected while every frame is
undecodable (lost keyframe fragment, PLI storm), which no HTTP health check
catches; this drives the same path a human viewer uses.

Takes over the 1:1 desktop session while it runs; any human viewer is
superseded and must reload afterwards.

Exit 0 when decode is healthy, 1 otherwise. Prints a JSON report either way.
"""

from __future__ import annotations

import argparse
import json
import sys
import time

DEFAULT_BASE = "https://10.42.0.1"
SAMPLE_S = 8
# The source streams a constant 30fps (use-damage=0). Allow slack for a
# headless-decode warmup, but well under 30 so real stalls still fail.
MIN_FPS = 15

# Stash every RTCPeerConnection the page creates so getStats() and the
# negotiated SDP are reachable from evaluate(); the page keeps its pc in a
# closure.
_PC_HOOK = """
(() => {
  window.__pcs = [];
  const Orig = window.RTCPeerConnection;
  window.RTCPeerConnection = function (...args) {
    const pc = new Orig(...args);
    window.__pcs.push(pc);
    return pc;
  };
  window.RTCPeerConnection.prototype = Orig.prototype;
})()
"""

_STATS_JS = """
async () => {
  const pc = (window.__pcs || []).at(-1);
  if (!pc) return { error: "no RTCPeerConnection" };
  const out = {
    connectionState: pc.connectionState,
    remoteSdpHasNack: /a=rtcp-fb:\\d+ nack/.test(pc.remoteDescription?.sdp || ""),
  };
  const stats = await pc.getStats();
  stats.forEach((s) => {
    if (s.type === "inbound-rtp" && s.kind === "video") {
      out.framesDecoded = s.framesDecoded;
      out.packetsReceived = s.packetsReceived;
      out.packetsLost = s.packetsLost;
      out.pliCount = s.pliCount;
      out.nackCount = s.nackCount;
      out.frameWidth = s.frameWidth;
      out.frameHeight = s.frameHeight;
    }
  });
  return out;
}
"""


def _admin_password() -> str:
    from meeting_scribe.setup_state import _mint_admin_password

    return _mint_admin_password()


def smoke(base: str) -> int:
    from playwright.sync_api import sync_playwright

    report: dict = {"base": base}
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(ignore_https_errors=True)
        context.add_init_script(_PC_HOOK)
        page = context.new_page()
        resp = page.request.post(
            f"{base}/api/admin/authorize", form={"password": _admin_password()}
        )
        if not resp.ok:
            report["error"] = f"authorize failed: HTTP {resp.status}"
            print(json.dumps(report, indent=2))
            return 1
        page.goto(f"{base}/desktop", wait_until="domcontentloaded")

        deadline = time.monotonic() + 15
        first = None
        while time.monotonic() < deadline:
            first = page.evaluate(_STATS_JS)
            if first.get("framesDecoded"):
                break
            time.sleep(0.5)
        report["connect"] = first
        if not first or not first.get("framesDecoded"):
            report["error"] = "no frames decoded within 15s of page load"
            print(json.dumps(report, indent=2))
            browser.close()
            return 1

        time.sleep(SAMPLE_S)
        second = page.evaluate(_STATS_JS)
        report["after_sample"] = second
        fps = (second["framesDecoded"] - first["framesDecoded"]) / SAMPLE_S
        report["decoded_fps"] = round(fps, 1)
        report["healthy"] = fps >= MIN_FPS and second.get("connectionState") == "connected"
        browser.close()

    print(json.dumps(report, indent=2))
    return 0 if report["healthy"] else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base", default=DEFAULT_BASE, help="server origin to test against")
    args = ap.parse_args()
    return smoke(args.base)


if __name__ == "__main__":
    sys.exit(main())
