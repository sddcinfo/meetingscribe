"""Per-iface STA connectivity probing + captive-portal login flows,
extracted from wifi_wan.py.

The ``_run`` seam and the patched ``probe_wlan_sta_connectivity`` /
``_default_route_iface`` / ``portal_login`` are reached through ``_wan``
so test patches on ``meeting_scribe.wifi_wan.<name>`` still intercept;
portal constants are imported by value. wifi_wan.py re-exports these at
its bottom.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import tempfile
import urllib.parse
from pathlib import Path

import meeting_scribe.wifi_wan as _wan
from meeting_scribe.server_support import secrets
from meeting_scribe.wifi_sta import STA_IFACE
from meeting_scribe.wifi_wan import (
    _CAPTIVE_PROBE_EXPECTED,
    _CAPTIVE_PROBE_URL,
    _CURL_PROBE_TIMEOUT,
    _PORTAL_AUTH_POLL_INTERVAL,
    _PORTAL_AUTH_POLL_TRIES,
    _PORTAL_CURL_TIMEOUT,
    _PORTAL_UA,
)

logger = logging.getLogger("meeting_scribe.wifi_wan")


async def _iface_link_up(iface: str) -> bool:
    proc = await _wan._run(["ip", "-br", "link", "show", iface])
    if proc.returncode != 0:
        return False
    state = _wan._parse_iface_state(proc.stdout)
    # ``ip -br link`` operstate is UP / DOWN / UNKNOWN / NO-CARRIER /
    # LOWERLAYERDOWN. Only UP and UNKNOWN (used for tunnels / wlan_sta
    # in some kernels) count as carrier-up here.
    return state in ("UP", "UNKNOWN")


async def _iface_v4_lease(iface: str) -> str | None:
    proc = await _wan._run(["ip", "-4", "-br", "addr", "show", iface])
    if proc.returncode != 0:
        return None
    # ``ip -4 -br addr`` prints e.g.: ``eth0 UP 192.0.2.50/24``
    parts = proc.stdout.strip().split()
    for part in parts[2:]:
        if "/" in part:
            return part.split("/", 1)[0]
    return None


async def _active_connection_name(iface: str) -> str | None:
    proc = await _wan._run(["nmcli", "-t", "-f", "NAME,DEVICE", "con", "show", "--active"])
    if proc.returncode != 0:
        return None
    for line in proc.stdout.splitlines():
        if ":" not in line:
            continue
        cand_name, _, cand_dev = line.rpartition(":")
        if cand_dev == iface and cand_name:
            return cand_name.replace("\\:", ":")
    return None


async def _default_route_iface() -> str | None:
    """Return the interface carrying the lowest-metric IPv4 default route."""
    proc = await _wan._run(["ip", "-4", "route", "show", "default"])
    if proc.returncode != 0:
        return None
    # Lines look like: ``default via 192.0.2.1 dev eth0 proto dhcp metric 100``
    best_iface: str | None = None
    best_metric: int | None = None
    for line in proc.stdout.splitlines():
        parts = line.split()
        if "dev" not in parts:
            continue
        iface = parts[parts.index("dev") + 1]
        metric = None
        if "metric" in parts:
            try:
                metric = int(parts[parts.index("metric") + 1])
            except ValueError, IndexError:
                pass  # malformed/truncated route line - fall back to default metric below
        if metric is None:
            metric = 0  # NM emits no metric for the default
        if best_metric is None or metric < best_metric:
            best_metric = metric
            best_iface = iface
    return best_iface


async def _sta_ssid_and_signal() -> tuple[str | None, str | None, int | None]:
    """Return ``(ssid, bssid, signal_dbm)`` for the current STA association."""
    proc = await _wan._run(
        ["nmcli", "-t", "-f", "GENERAL.CONNECTION,GENERAL.STATE", "dev", "show", STA_IFACE]
    )
    if proc.returncode != 0:
        return None, None, None
    # Find associated SSID/BSSID via the IW link command - more reliable
    # for our purposes than ``nmcli dev wifi list`` which doesn't filter
    # to the STA iface only.
    link = await _wan._run(["iw", "dev", STA_IFACE, "link"])
    if link.returncode != 0 or "Not connected" in link.stdout:
        return None, None, None
    ssid_m = re.search(r"SSID:\s+(.+)$", link.stdout, re.MULTILINE)
    bssid_m = re.search(r"Connected to\s+([0-9a-f:]{17})", link.stdout, re.IGNORECASE)
    signal_m = re.search(r"signal:\s+(-?\d+)\s+dBm", link.stdout)
    ssid = ssid_m.group(1).strip() if ssid_m else None
    bssid = bssid_m.group(1).lower() if bssid_m else None
    signal = int(signal_m.group(1)) if signal_m else None
    return ssid, bssid, signal


async def probe_wlan_sta_connectivity() -> tuple[str, str | None]:
    """Return ``(connectivity, portal_url)`` for the ``wlan_sta`` interface.

    Connectivity values:
      ``"none"``    - link down
      ``"limited"`` - link up, no Internet (DNS/HTTP fail)
      ``"portal"``  - HTTP probe sees a captive portal redirect
      ``"full"``    - HTTP probe matches expected body
      ``"unknown"`` - probe could not run (e.g. curl missing)

    The probe is bound to the STA interface via ``curl --interface``
    so a healthy wired link does not mask STA-side portal redirects.
    NM's per-iface ``IP4.CAPTIVE-PORTAL`` field is consulted first as
    the RFC 8910 CAPPORT URL; the active HTTP probe is the fallback /
    cross-check.
    """
    link = await _wan._run(["ip", "-br", "link", "show", STA_IFACE])
    if link.returncode != 0:
        return "none", None
    state = _wan._parse_iface_state(link.stdout)
    if state not in ("UP", "UNKNOWN"):
        return "none", None

    # CAPPORT (RFC 8910) - NM stores the upstream-advertised portal URL
    # under this per-device field.
    portal_url: str | None = None
    cap = await _wan._run(["nmcli", "-t", "-f", "IP4.CAPTIVE-PORTAL", "dev", "show", STA_IFACE])
    if cap.returncode == 0:
        for line in cap.stdout.splitlines():
            if line.startswith("IP4.CAPTIVE-PORTAL:"):
                value = line.split(":", 1)[1].strip()
                if value and value != "--":
                    portal_url = value
                break

    # Interface-bound active HTTP probe. We deliberately do NOT follow
    # redirects (no ``-L``) so a captive-portal 30x is observable via
    # ``%{http_code}`` and ``%{redirect_url}``. The body is appended
    # before two trailer lines holding http_code and redirect_url.
    probe = await _wan._run(
        [
            "curl",
            "--interface",
            STA_IFACE,
            "-m",
            str(int(_CURL_PROBE_TIMEOUT)),
            "-s",
            "-o",
            "-",
            "-w",
            "\\n%{http_code}\\n%{redirect_url}\\n",
            _CAPTIVE_PROBE_URL,
        ],
        timeout=_CURL_PROBE_TIMEOUT + 2,
    )
    if probe.returncode != 0:
        # curl rc 6 = couldn't resolve; rc 7 = couldn't connect; either
        # way the link is up but the Internet isn't reachable.
        return "limited", portal_url

    lines = probe.stdout.splitlines()
    if len(lines) < 2:
        return "unknown", portal_url
    http_code = lines[-2].strip()
    redirect_url = lines[-1].strip()
    body = "\n".join(lines[:-2])

    if http_code == "200" and _CAPTIVE_PROBE_EXPECTED in body:
        return "full", None  # Internet reachable, no portal.
    # 30x with a non-empty redirect target ⇒ captive portal.
    if http_code and http_code[:1] == "3" and redirect_url:
        return "portal", portal_url or redirect_url
    # 200 to an unexpected body - most portals do a transparent proxy
    # rather than a redirect. Treat as portal if we have a CAPPORT
    # URL to point the admin at, else mark limited.
    if portal_url:
        return "portal", portal_url
    return "limited", None


def portal_credential_keys(ssid: str) -> tuple[str, str]:
    """Map an SSID to its age-store credential keys.

    Mirrors ``sddc gb10 portal-creds`` exactly: SCREAMING_SNAKE_CASE with
    runs of non-alphanumerics collapsed to ``_``. ``DellEfficiency_Guest`` ->
    (``DELLEFFICIENCY_GUEST_USERNAME``, ``DELLEFFICIENCY_GUEST_PASSWORD``).
    """
    base = re.sub(r"[^A-Z0-9]+", "_", ssid.upper()).strip("_")
    return f"{base}_USERNAME", f"{base}_PASSWORD"


async def _curl_sta(
    url: str, *, extra: list[str] | None = None, timeout: float = _PORTAL_CURL_TIMEOUT
) -> tuple[int, str, str]:
    """GET ``url`` bound to the STA interface. Returns (rc, body, effective_url).

    The effective URL is appended via a ``\\n__EFFURL__`` trailer (same trick
    the probe uses) so we can resolve the login form's relative action.
    """
    argv = [
        "curl",
        "--interface",
        STA_IFACE,
        "-sS",
        "-k",
        "-A",
        _PORTAL_UA,
        "-m",
        str(int(timeout)),
        "-w",
        "\\n__EFFURL__%{url_effective}",
        *(extra or []),
        url,
    ]
    proc = await _wan._run(argv, timeout=timeout + 4)
    out = proc.stdout or ""
    eff = ""
    marker = "\n__EFFURL__"
    if marker in out:
        out, _, eff = out.rpartition(marker)
    return proc.returncode, out, eff.strip()


async def portal_login(
    ssid: str,
    *,
    portal_type: str = "cisco_ise",
    portal_origin: str | None = None,
) -> tuple[bool, str]:
    """Authenticate the STA through an upstream captive portal.

    Dispatches on ``portal_type``:

      * ``cisco_ise`` - the proven ISE Central-Web-Auth flow (default;
        DellEfficiency_Guest). Detects the portal, follows the ISE gateway to
        the server-rendered guest login page, and POSTs the stored credentials
        + AUP acceptance so ISE authorizes our MAC for NAT.
      * ``generic_form`` - best-effort, **same-origin-locked**: only POSTs to a
        form whose action host matches the probed portal host (and the
        operator-confirmed ``portal_origin`` when set). Cross-origin → refuse.
      * ``manual`` - never auto-submits; the operator signs in via the
        portal page. Credentials are stored but not used here.

    Credentials come from the secret store under ``<SSID>_USERNAME`` /
    ``<SSID>_PASSWORD`` (see ``portal_credential_keys``). Idempotent: returns
    early when the STA is already online. Returns ``(ok, message)``.
    """
    connectivity, portal_url = await _wan.probe_wlan_sta_connectivity()
    if connectivity == "full":
        return True, "already online"
    if connectivity == "none":
        return False, "STA link is down - bring the WAN up first"

    if portal_type == "manual":
        return (
            False,
            "manual portal: open the portal page and sign in (credentials are not auto-submitted)",
        )

    ukey, pkey = portal_credential_keys(ssid)
    try:
        creds = secrets.resolve_secrets([ukey, pkey])
    except (secrets.SecretNotFoundError, secrets.SecretDecryptError) as exc:
        return (
            False,
            f"portal credentials unavailable ({exc}); run `sddc gb10 portal-creds` "
            "or save them in the admin UI",
        )
    username, password = creds[ukey], creds[pkey]

    if portal_type == "generic_form":
        return await _portal_login_generic_form(ssid, username, password, portal_url, portal_origin)
    if portal_type not in ("cisco_ise", "generic_form"):
        return False, f"unknown portal type: {portal_type!r}"
    return await _portal_login_cisco_ise(ssid, username, password, portal_url)


async def _portal_login_cisco_ise(
    ssid: str, username: str, password: str, portal_url: str | None
) -> tuple[bool, str]:
    """The reverse-engineered Cisco ISE Central-Web-Auth sign-in (steps 1-4)."""
    cookies_fd, cookies_path = tempfile.mkstemp(prefix="ms-portal-", suffix=".cj")
    os.close(cookies_fd)
    bodyfile_fd, bodyfile_path = tempfile.mkstemp(prefix="ms-portal-", suffix=".body")
    os.close(bodyfile_fd)
    try:
        # 1. find the ISE gateway URL via the intercept page's <meta refresh>.
        rc, body, _ = await _curl_sta(_CAPTIVE_PROBE_URL)
        if rc != 0:
            return False, "captive probe failed (STA cannot reach the portal)"
        if _CAPTIVE_PROBE_EXPECTED in body:
            return True, "already online"
        m = re.search(r'URL=([^"\'>\s]+)', body, re.I)
        gateway = m.group(1) if m else portal_url
        if not gateway:
            return False, "no captive-portal gateway URL found in intercept page"

        # 2. gateway -> PortalSetup -> server-rendered login page (needs UA + cookies).
        rc, page, eff_url = await _curl_sta(
            gateway, extra=["-L", "-c", cookies_path, "-b", cookies_path]
        )
        if rc != 0:
            return False, "failed to load portal login page"
        # ISE renders several CSRFGuard <input name="token"> across multiple
        # forms (portalloginForm, selfRegForm, tokenForm); only the one INSIDE
        # portalloginForm is valid for LoginSubmit - a page-global token yields
        # HTTP 400. Scope token/portal extraction to that form's block.
        form_m = re.search(r'<form[^>]*id="portalloginForm"[^>]*>.*?</form>', page, re.S | re.I)
        if not form_m:
            return False, "could not find the ISE login form (portal layout changed?)"
        form_html = form_m.group(0)
        token = re.search(r'name="token"[^>]*value="([^"]*)"', form_html)
        portal = re.search(r'name="portal"[^>]*value="([^"]*)"', form_html)
        if not token or not portal:
            return False, "could not parse token/portal from the ISE login form"
        action_m = re.search(r'<form[^>]*id="portalloginForm"[^>]*action="([^"]+)"', page)
        action = action_m.group(1) if action_m else "LoginSubmit.action?from=LOGIN"
        submit_url = urllib.parse.urljoin(eff_url or gateway, action)

        # 3. POST credentials + AUP. Body via a 0600 temp file so the secrets
        # never appear in argv / the process table. ISE requires the Referer.
        form = urllib.parse.urlencode(
            {
                "user.username": username,
                "user.password": password,
                "aupAccepted": "true",
                "portal": portal.group(1),
                "token": token.group(1),
            }
        )
        Path(bodyfile_path).write_text(form, encoding="utf-8")
        rc, resp, _ = await _curl_sta(
            submit_url,
            extra=[
                "-e",
                eff_url or gateway,
                "-c",
                cookies_path,
                "-b",
                cookies_path,
                "-H",
                "Content-Type: application/x-www-form-urlencoded",
                "--data",
                f"@{bodyfile_path}",
            ],
        )
        if rc != 0:
            return False, "portal LoginSubmit request failed"
        low = resp.lower()
        if any(s in low for s in ("invalid", "incorrect", "authentication failed")):
            return False, "portal rejected the credentials"

        # 4. ISE pushes a CoA; the MAC is authorized a few seconds later.
        for _ in range(_PORTAL_AUTH_POLL_TRIES):
            await asyncio.sleep(_PORTAL_AUTH_POLL_INTERVAL)
            again, _ = await _wan.probe_wlan_sta_connectivity()
            if again == "full":
                return True, f"authenticated {ssid} via captive portal"
        return False, "login submitted but STA still not online (CoA pending?)"
    finally:
        for path in (cookies_path, bodyfile_path):
            try:
                Path(path).unlink()
            except OSError:
                pass


def _attr(tag: str, name: str) -> str | None:
    """Extract an HTML attribute value (double- or single-quoted)."""
    m = re.search(rf'{name}\s*=\s*"([^"]*)"', tag, re.I) or re.search(
        rf"{name}\s*=\s*'([^']*)'", tag, re.I
    )
    return m.group(1) if m else None


def _parse_login_form(
    html: str,
) -> tuple[str, dict[str, str], str, str] | None:
    """Find the first ``<form>`` carrying a password field.

    Returns ``(action, fields, username_field, password_field)`` or ``None``
    when no usable login form is present. ``fields`` maps every named, non-
    button input to its value (hidden/CSRF tokens preserved verbatim); the
    caller overrides the username/password entries. The username field is the
    nearest named text/email input *before* the password input, falling back
    to a name-hint match, then the first named non-password input.
    """
    for form_html in re.findall(r"<form\b[^>]*>.*?</form>", html, re.S | re.I):
        parsed: list[tuple[str | None, str, str]] = []
        for tag in re.findall(r"<input\b[^>]*>", form_html, re.I):
            name = _attr(tag, "name")
            itype = (_attr(tag, "type") or "text").lower()
            value = _attr(tag, "value") or ""
            parsed.append((name, itype, value))
        pass_idx = next((i for i, (n, t, _v) in enumerate(parsed) if t == "password" and n), None)
        if pass_idx is None:
            continue
        pass_field = parsed[pass_idx][0]
        assert pass_field is not None

        user_field: str | None = None
        for i in range(pass_idx - 1, -1, -1):
            n, t, _v = parsed[i]
            if n and t in ("text", "email", "tel", ""):
                user_field = n
                break
        if user_field is None:
            for n, t, _v in parsed:
                if (
                    n
                    and t != "password"
                    and re.search(r"user|email|login|identity|account", n, re.I)
                ):
                    user_field = n
                    break
        if user_field is None:
            for n, t, _v in parsed:
                if n and t != "password":
                    user_field = n
                    break
        if user_field is None:
            continue

        fields = {
            n: v for n, t, v in parsed if n and t not in ("submit", "button", "reset", "image")
        }
        fields.setdefault(pass_field, "")
        fields.setdefault(user_field, "")
        action = _attr(re.search(r"<form\b[^>]*>", form_html, re.I).group(0), "action") or ""  # type: ignore[union-attr]
        return action, fields, user_field, pass_field
    return None


async def _portal_login_generic_form(
    ssid: str,
    username: str,
    password: str,
    portal_url: str | None,
    portal_origin: str | None,
) -> tuple[bool, str]:
    """Same-origin-locked best-effort form sign-in for non-ISE portals.

    Loads the portal page, finds the first password form, and POSTs the stored
    credentials **only** when the form's action host matches the probed portal
    host (and the operator-confirmed ``portal_origin`` when present). Any cross-
    origin action is refused so stored credentials are never disclosed to an
    untrusted host (a changed portal flow or a hostile open network).
    """
    cookies_fd, cookies_path = tempfile.mkstemp(prefix="ms-portal-", suffix=".cj")
    os.close(cookies_fd)
    bodyfile_fd, bodyfile_path = tempfile.mkstemp(prefix="ms-portal-", suffix=".body")
    os.close(bodyfile_fd)
    try:
        start = portal_url or _CAPTIVE_PROBE_URL
        rc, page, eff_url = await _curl_sta(
            start, extra=["-L", "-c", cookies_path, "-b", cookies_path]
        )
        if rc != 0:
            return False, "failed to load the portal login page"
        if _CAPTIVE_PROBE_EXPECTED in page:
            return True, "already online"
        parsed = _parse_login_form(page)
        if parsed is None:
            return False, "no login form with a password field found (try manual sign-in)"
        action, fields, user_field, pass_field = parsed
        base = eff_url or start
        submit_url = urllib.parse.urljoin(base, action) if action else base

        # SAME-ORIGIN ENFORCEMENT - never POST credentials cross-host.
        probe_host = (urllib.parse.urlsplit(base).hostname or "").lower()
        submit_host = (urllib.parse.urlsplit(submit_url).hostname or "").lower()
        if not submit_host or submit_host != probe_host:
            return (
                False,
                f"refusing cross-origin portal submit "
                f"({submit_host or '?'} != {probe_host or '?'})",
            )
        if portal_origin and submit_host != portal_origin.lower():
            return (
                False,
                f"refusing portal submit to unconfirmed origin {submit_host!r} "
                f"(expected {portal_origin!r})",
            )

        fields[user_field] = username
        fields[pass_field] = password
        Path(bodyfile_path).write_text(urllib.parse.urlencode(fields), encoding="utf-8")
        rc, resp, _ = await _curl_sta(
            submit_url,
            extra=[
                "-e",
                base,
                "-c",
                cookies_path,
                "-b",
                cookies_path,
                "-H",
                "Content-Type: application/x-www-form-urlencoded",
                "--data",
                f"@{bodyfile_path}",
            ],
        )
        if rc != 0:
            return False, "portal login POST failed"
        low = resp.lower()
        if any(s in low for s in ("invalid", "incorrect", "authentication failed", "login failed")):
            return False, "portal rejected the credentials"

        for _ in range(_PORTAL_AUTH_POLL_TRIES):
            await asyncio.sleep(_PORTAL_AUTH_POLL_INTERVAL)
            again, _ = await _wan.probe_wlan_sta_connectivity()
            if again == "full":
                return True, f"authenticated {ssid} via captive portal (generic form)"
        return False, "login submitted but STA still not online"
    finally:
        for path in (cookies_path, bodyfile_path):
            try:
                Path(path).unlink()
            except OSError:
                pass
