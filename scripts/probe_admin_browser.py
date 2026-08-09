"""Drive a real Chromium against the live server and capture every
console error / pageerror / failed request.

Mirrors what the user's browser does on the live admin host:
  1. Authorize as admin (POST /api/admin/authorize).
  2. Navigate /.
  3. Wait for either a status-line transition OR a hard error.
  4. Print everything observable from the browser side.
"""

from __future__ import annotations

import argparse
import json
import sys

from playwright.sync_api import sync_playwright

from meeting_scribe.setup_state import _mint_admin_password


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="localhost")
    args = ap.parse_args()

    base = f"https://{args.host}"
    pw = _mint_admin_password()

    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--ignore-certificate-errors"])
        ctx = browser.new_context(ignore_https_errors=True)
        page = ctx.new_page()

        console_msgs: list[str] = []
        pageerrors: list[str] = []
        failed: list[str] = []
        net: list[str] = []

        page.on("console", lambda m: console_msgs.append(f"[{m.type}] {m.text}"))
        page.on("pageerror", lambda exc: pageerrors.append(str(exc)))
        page.on(
            "requestfailed",
            lambda r: failed.append(f"{r.method} {r.url} :: {r.failure}"),
        )
        page.on(
            "response",
            lambda r: (
                net.append(f"{r.status} {r.request.method} {r.url}")
                if (r.url.startswith(base) and (r.status >= 400 or "/api/" in r.url))
                else None
            ),
        )

        # Sign in via API first so the page gets the cookie immediately.
        page.request.post(
            f"{base}/api/admin/authorize",
            data=json.dumps({"password": pw}),
            headers={"Content-Type": "application/json"},
        )

        page.goto(f"{base}/#setup", wait_until="domcontentloaded")
        # Give the bootstrap chain time to throw or to update status-line.
        page.wait_for_timeout(3500)

        status_line = page.locator("#status-line").text_content() or ""
        rec_disabled = page.locator("#btn-record").is_disabled()
        body_classes = page.evaluate("() => document.body.className")
        room_setup_visible = page.evaluate(
            "() => { const el=document.getElementById('room-setup'); return el && getComputedStyle(el).display !== 'none'; }"
        )
        landing_visible = page.evaluate(
            "() => { const el=document.getElementById('landing-screen'); return el && getComputedStyle(el).display !== 'none'; }"
        )
        globals_present = page.evaluate(
            """() => ({
                refreshWifiQR: typeof window.refreshWifiQR,
                audioPlayer: typeof window.audioPlayer,
                checkStatus: typeof window.checkStatus,
                reconciler: typeof window._reconciler,
                reportClientError: typeof window.reportClientError,
            })"""
        )

        print("\n=== STATE @ t+3.5s ===")
        print(f"#status-line text: {status_line!r}")
        print(f"#btn-record disabled: {rec_disabled}")
        print(f"body.class: {body_classes!r}")
        print(f"#room-setup visible: {room_setup_visible}")
        print(f"#landing-screen visible: {landing_visible}")
        print(f"globals: {globals_present}")

        print(f"\n=== PAGE ERRORS ({len(pageerrors)}) ===")
        for e in pageerrors[:20]:
            print(f"  {e}")

        print(f"\n=== CONSOLE ({len(console_msgs)}) ===")
        for m in console_msgs[:40]:
            print(f"  {m}")

        print(f"\n=== FAILED REQUESTS ({len(failed)}) ===")
        for f in failed[:20]:
            print(f"  {f}")

        print("\n=== HTTP 4xx/5xx + API RESPONSES (last 30) ===")
        for r in net[-30:]:
            print(f"  {r}")

        ctx.close()
        browser.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
