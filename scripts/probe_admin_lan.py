#!/usr/bin/env python3
"""Probe the LAN-side admin SPA flow end-to-end.

Authenticates against /api/admin/authorize with the deterministic
admin password, then hits /, /api/status, and POST /api/meeting/start
to confirm a real LAN client can drive the appliance. Prints HTTP
codes + relevant fields so we can see exactly where the user's flow
breaks.
"""

from __future__ import annotations

import argparse
import json
import ssl
import sys
import time
import urllib.request

from meeting_scribe.setup_state import _mint_admin_password


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="localhost")
    args = ap.parse_args()

    base = f"https://{args.host}"
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    jar = urllib.request.HTTPCookieProcessor()
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx), jar)

    pw = _mint_admin_password()
    body = json.dumps({"password": pw}).encode()
    req = urllib.request.Request(
        f"{base}/api/admin/authorize",
        data=body,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    t0 = time.monotonic()
    try:
        resp = opener.open(req, timeout=10)
        auth_code = resp.status
        auth_body = resp.read(200).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        auth_code = e.code
        auth_body = e.read(200).decode("utf-8", "replace")
    print(f"auth: code={auth_code} time={(time.monotonic() - t0) * 1000:.0f}ms body={auth_body!r}")
    for c in jar.cookiejar:
        print(f"  cookie: {c.name}={c.value[:20]}...")

    for path in ("/", "/api/status", "/api/languages", "/api/diag/client-errors"):
        t0 = time.monotonic()
        try:
            resp = opener.open(f"{base}{path}", timeout=10)
            code = resp.status
            txt = resp.read(400).decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            code = e.code
            txt = e.read(200).decode("utf-8", "replace")
        if path == "/api/diag/client-errors":
            try:
                data = json.loads(txt) if txt else {}
                errs = data.get("errors") or []
                print(f"GET {path}: code={code} count={len(errs)}")
                for e in errs[-10:]:
                    print(
                        f"  [{e.get('ts', '?')}] {e.get('kind', '?')}: {e.get('message', '?')} ({e.get('filename', '?')}:{e.get('lineno', '?')})"
                    )
            except Exception:
                print(f"GET {path}: code={code} snippet={txt[:200]!r}")
        else:
            print(
                f"GET {path}: code={code} time={(time.monotonic() - t0) * 1000:.0f}ms snippet={txt[:200]!r}"
            )

    body = json.dumps({}).encode()
    req = urllib.request.Request(
        f"{base}/api/meeting/start",
        data=body,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    t0 = time.monotonic()
    try:
        resp = opener.open(req, timeout=30)
        code = resp.status
        txt = resp.read(400).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        code = e.code
        txt = e.read(300).decode("utf-8", "replace")
    print(
        f"POST /api/meeting/start: code={code} time={(time.monotonic() - t0) * 1000:.0f}ms body={txt[:400]!r}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
