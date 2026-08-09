"""Shared helpers + constants for the meeting-scribe CLI.

Every topic module under ``meeting_scribe.cli`` imports from here for
PID handling, systemd state, TLS-cert self-heal, management-IP
detection, and admin-API requests. Keeping these in one module avoids
duplicating the 200+ lines of bookkeeping across every command file.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import tempfile
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar
from pathlib import Path

import click

PROJECT_ROOT = Path(__file__).parent.parent.parent.parent
_TMPDIR = Path(tempfile.gettempdir())
LOG_FILE = _TMPDIR / "meeting-scribe.log"
PID_FILE = _TMPDIR / "meeting-scribe.pid"
DEFAULT_PORT = int(os.environ.get("SCRIBE_PORT") or "443")
GUEST_PORT = 80
# Hotspot AP IP - mirrors server.AP_IP, duplicated here so the CLI can
# print the guest URL without importing the heavy server module.
AP_IP = "10.42.0.1"
# Local host the GB10-targeted CLI verbs default to when the operator
# doesn't pass --host. Centralised so a future rename (e.g. swapping
# in an mDNS short name) is a one-line change instead of 8 click
# option-default updates across cli/gb10.py + cli/setup.py.
DEFAULT_LOCAL_HOST = "localhost"

_SYSTEMD_UNIT = "meeting-scribe.service"
# The dev sidecar unit (A1): a second front-end on :8080 sharing the k3s
# backends, with isolated config/state/data/auth/temp. Installed + controlled by
# the ``meeting-scribe dev`` command group, never the prod lifecycle wrappers.
_DEV_SYSTEMD_UNIT = "meeting-scribe-dev.service"

# sysexits - EX_CONFIG. Used by the required-imports self-check below.
_EX_CONFIG = 78


def _assert_required_imports() -> None:
    """Pre-bind dependency probe (plan §1.6b).

    Reads `tool.meeting-scribe.required-imports` from `pyproject.toml`
    and `importlib.import_module()`s each one. Exits 78 (EX_CONFIG)
    on the first ImportError. Called by `cli/lifecycle.py:start()`
    BEFORE any subprocess spawn or `os.execvpe`, so the failure
    happens before any socket is created - never reaches the
    uvicorn-binds-then-lifespan-runs window.

    Tolerates a missing pyproject.toml or a missing list (returns
    silently): a stripped runtime layout shouldn't crash the server,
    only a missing actual import should. The lockfile is the
    authoritative install gate; this is a startup tripwire that
    catches the case where the lockfile was wired up but
    `pip install -e .` skipped a dep.
    """
    import importlib
    import sys
    import tomllib

    pyproject = PROJECT_ROOT / "pyproject.toml"
    if not pyproject.is_file():
        return
    try:
        cfg = tomllib.loads(pyproject.read_text())
    except OSError, tomllib.TOMLDecodeError:
        return
    required = cfg.get("tool", {}).get("meeting-scribe", {}).get("required-imports", [])
    if not isinstance(required, list):
        return
    missing: list[str] = []
    for name in required:
        if not isinstance(name, str):
            continue
        try:
            importlib.import_module(name)
        except ImportError as e:
            missing.append(f"{name} ({e})")
    if missing:
        click.secho(
            "MissingDependencyError: pyproject.toml lists imports that are "
            "not installed in the active venv:\n  - "
            + "\n  - ".join(missing)
            + "\n\nThis usually means `pip install -e .` skipped a dependency "
            "(e.g. an `editable + lockfile` race during bootstrap). Re-run:\n"
            "    pip install -r requirements.lock && pip install --no-deps -e .\n"
            "or re-run `bootstrap.sh` if the venv was hand-edited.",
            fg="red",
            err=True,
        )
        sys.exit(_EX_CONFIG)


def _read_pid(pid_file: Path) -> int | None:
    """Return the PID from `pid_file` if the process is alive, else None."""
    if not pid_file.exists():
        return None
    try:
        pid = int(pid_file.read_text().strip())
        os.kill(pid, 0)
        return pid
    except ValueError, ProcessLookupError, PermissionError:
        pid_file.unlink(missing_ok=True)
        return None


def _get_pid() -> int | None:
    """Read the server PID from the PID file (legacy path, foreground/dev)."""
    return _read_pid(PID_FILE)


def _server_state() -> tuple[str, int | None, str | None]:
    """Return ``(mode, pid, active_state)`` for the meeting-scribe server.

    Systemd is authoritative when present: the mode is ``"systemd"`` and
    ``pid`` / ``active_state`` come straight from ``systemctl --user show``.
    If the user manager does not know the unit - e.g. someone is running
    ``meeting-scribe start`` by hand in dev - we fall back to the legacy
    ``/tmp/meeting-scribe.pid`` file and report mode ``"foreground"``.

    Returning a tuple instead of just a pid lets ``stop`` / ``restart``
    dispatch through ``systemctl --user stop|restart`` (so ``ExecStopPost``
    fires and ``Restart=on-failure`` does not treat a clean stop as a
    crash) when the systemd path is live, while keeping the old signal-
    based path for foreground runs.
    """
    try:
        r = subprocess.run(  # noqa: S603
            [  # noqa: S607
                "systemctl",
                "--user",
                "show",
                _SYSTEMD_UNIT,
                "-p",
                "MainPID",
                "-p",
                "ActiveState",
                "-p",
                "LoadState",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=2,
        )
    except FileNotFoundError, subprocess.SubprocessError:
        return ("foreground", _get_pid(), None)

    if r.returncode != 0 or not r.stdout.strip():
        return ("foreground", _get_pid(), None)

    # `systemctl show` emits `Key=value` pairs. Without `--value` the order
    # is stable (alphabetical), but we parse by key to be robust either way.
    kv: dict[str, str] = {}
    for line in r.stdout.splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            kv[k.strip()] = v.strip()

    # LoadState=not-found means the unit isn't installed - treat like foreground.
    if kv.get("LoadState") != "loaded":
        return ("foreground", _get_pid(), None)

    try:
        pid = int(kv.get("MainPID", "0")) or None
    except ValueError:
        pid = None
    if pid is not None:
        try:
            os.kill(pid, 0)
        except ProcessLookupError, PermissionError:
            pid = None
    return ("systemd", pid, kv.get("ActiveState") or None)


def _is_server_responding(port: int = DEFAULT_PORT) -> bool:
    """Probe whether the server is actually serving, regardless of who owns it.

    ``_server_state`` can only see the unit via THIS user's ``systemctl
    --user`` or the legacy ``/tmp/meeting-scribe.pid``. On the appliance the
    server runs under the service user's systemd, so a CLI invoked by another
    user finds neither and would falsely report "not running" while the HTTPS
    listener is up. This is the honest fallback: any response, including an
    auth redirect, proves the daemon is listening. Returns ``False`` only on a
    real connection failure / timeout.
    """
    try:
        _api_request("/api/status", port=port)
        return True
    except UnauthenticatedRedirect:
        # Server is up, it just gated /api/status behind auth.
        return True
    except Exception:
        return False


def _venv_python() -> Path:
    return PROJECT_ROOT / ".venv" / "bin" / "python3"


def _ensure_port80_bind() -> tuple[bool, str]:
    """Ensure the venv python has CAP_NET_BIND_SERVICE (port < 1024).

    The in-process guest listener binds port 80 directly from the server
    process, so the venv python needs the capability before ``meeting-scribe
    start`` runs. Idempotent: fast path if the cap is already set;
    otherwise attempts ``sudo -n setcap`` so fresh deploys succeed without
    interactive prompts.

    Returns (granted, detail).
    """
    venv_py = _venv_python()
    if not venv_py.exists():
        return False, f"venv python not found at {venv_py}"

    real_py = str(venv_py.resolve())

    if not shutil.which("getcap"):
        return False, "getcap not installed (install libcap2-bin)"

    existing = subprocess.run(["getcap", real_py], capture_output=True, text=True, check=False)  # noqa: S603, S607
    if "cap_net_bind_service" in existing.stdout:
        return True, real_py

    if not shutil.which("setcap"):
        return False, "setcap not installed (install libcap2-bin)"

    # Non-interactive sudo: works on deploy boxes with passwordless sudo;
    # fails quickly elsewhere so we can print a clear hint.
    grant = subprocess.run(  # noqa: S603
        ["sudo", "-n", "setcap", "cap_net_bind_service=+ep", real_py],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    if grant.returncode == 0:
        return True, real_py

    hint = f"run one-time:\n    sudo setcap 'cap_net_bind_service=+ep' {real_py}"
    return False, hint


# Subject Alternative Names enforced on every meeting-scribe leaf cert. This is
# the CANONICAL SHARED cert: the :4443 admin console loads it too, so the SAN set
# must cover every surface BOTH planes are reached on. The set is deliberately
# STABLE so the fingerprint never churns (which would re-prompt trust on both
# planes): AP IP (10.42.0.1) + loopback (127.0.0.1, for the console's own
# loopback healthz/watchdog probe) + the per-device mDNS names
# (``meeting-scribe-<pin>.local`` / ``meeting-<pin>.local``) + ``localhost``. We
# deliberately do NOT add the ephemeral wired-LAN DHCP IP; wired-LAN access uses
# the stable ``meeting-scribe-<pin>.local`` name (raw wired-IP access accepts a
# one-time warning, AP-only trusted access being the product decision).
# ``runtime/cert_check.py`` enforces the same set on every server start.
_REQUIRED_LEAF_IP_SANS: frozenset[str] = frozenset({AP_IP, "127.0.0.1"})


# SMBIOS/Dell placeholder serials that mean "no real service tag" - reject
# these so a generic VM/board doesn't derive a bogus-but-stable identity.
# Stored whitespace-free + lowercase because _clean_service_tag() strips all
# whitespace before comparing (the shell side does the same in set-identity.sh).
_SERVICE_TAG_PLACEHOLDERS = frozenset(
    {
        "",
        "notspecified",
        "systemserialnumber",
        "tobefilledbyo.e.m.",
        "defaultstring",
        "0123456789",
        "none",
        "0",
    }
)

# In-process memo so appliance_pin() (called for SSID, mDNS, etc.) doesn't
# shell out on every invocation.
_SERVICE_TAG_MEMO: str | None = None
_SERVICE_TAG_MEMO_SET = False


def _service_tag_path() -> Path:
    """Cache path for the resolved Dell service tag (mirrors _appliance_id_path)."""
    prod = Path("/etc/meeting-scribe/service-tag")
    if prod.exists():
        return prod
    return PROJECT_ROOT / "certs" / "service-tag"


def _clean_service_tag(raw: str) -> str:
    tag = "".join(raw.split())  # drop all whitespace; tags are short alnum
    return "" if tag.lower() in _SERVICE_TAG_PLACEHOLDERS else tag


def _tag_from_board_serial(raw: str) -> str:
    """Recover the Service Tag from the baseboard serial.

    Some GB10 units (field-seen 2026-06-17) ship with the SYSTEM serial blank
    while the real tag lives in the BASEBOARD serial, Dell-encoded as
    ``/<servicetag>/<mfg-data>/`` (e.g. ``/2WJVCD4/TWCMT005AF0038/``). Pull the
    first slash-delimited field. Without this the appliance falls back to the
    random appliance-id, so the SSID suffix, guest PIN, admin password, and OS
    password all diverge from the chassis sticker.
    """
    s = raw.strip()
    if "/" not in s:
        return ""
    fields = [f for f in s.split("/") if f.strip()]
    return _clean_service_tag(fields[0]) if fields else ""


def read_dell_service_tag(*, use_cache: bool = True) -> str | None:
    """Return the Dell Service Tag (DMI product_serial), or None if unavailable.

    Resolution order: on-disk cache → direct sysfs read → ``sudo -n`` sysfs
    read → ``sudo -n dmidecode``. The first successful real value is cached to
    ``_service_tag_path()`` so later non-root reads are free. Placeholder
    serials (VM defaults) are rejected. The DMI node is root-only on a stock
    GB10, so the non-root service relies on the cache that cloud-init /
    bootstrap (both root) populate.
    """
    global _SERVICE_TAG_MEMO, _SERVICE_TAG_MEMO_SET
    if use_cache and _SERVICE_TAG_MEMO_SET:
        return _SERVICE_TAG_MEMO

    import subprocess

    cache = _service_tag_path()
    tag = ""
    if use_cache and cache.exists():
        tag = _clean_service_tag(cache.read_text(encoding="utf-8"))

    if not tag:
        sysfs = Path("/sys/class/dmi/id/product_serial")
        try:
            tag = _clean_service_tag(sysfs.read_text(encoding="utf-8"))
        except OSError:
            tag = ""

    for argv in (
        ["sudo", "-n", "cat", "/sys/class/dmi/id/product_serial"],
        ["sudo", "-n", "dmidecode", "-s", "system-serial-number"],
    ):
        if tag:
            break
        try:
            out = subprocess.run(argv, capture_output=True, text=True, timeout=10, check=False)  # noqa: S603
            if out.returncode == 0:
                tag = _clean_service_tag(out.stdout)
        except OSError, subprocess.SubprocessError:
            tag = ""

    if not tag:
        # System serial blank on some units; the tag is in the baseboard serial.
        try:
            tag = _tag_from_board_serial(
                Path("/sys/class/dmi/id/board_serial").read_text(encoding="utf-8")
            )
        except OSError:
            tag = ""
        for argv in (
            ["sudo", "-n", "cat", "/sys/class/dmi/id/board_serial"],
            ["sudo", "-n", "dmidecode", "-s", "baseboard-serial-number"],
        ):
            if tag:
                break
            try:
                out = subprocess.run(argv, capture_output=True, text=True, timeout=10, check=False)  # noqa: S603
                if out.returncode == 0:
                    tag = _tag_from_board_serial(out.stdout)
            except OSError, subprocess.SubprocessError:
                tag = ""

    if tag and (not cache.exists() or _clean_service_tag(cache.read_text(encoding="utf-8")) != tag):
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(tag + "\n", encoding="utf-8")
        except OSError:
            pass  # non-writable cache dir - memoize only

    _SERVICE_TAG_MEMO = tag or None
    _SERVICE_TAG_MEMO_SET = True
    return _SERVICE_TAG_MEMO


def appliance_seed() -> str:
    """The seed every per-device identifier derives from.

    The Dell Service Tag when resolvable (deterministic, printed on the
    chassis, computable at cloud-init time); otherwise the random
    appliance-id (dev boxes / non-Dell hardware). This is the single point
    that unifies SSID suffix, guest PIN, admin password, and the OS
    ``delladmin`` password set during provisioning.
    """
    return read_dell_service_tag() or _read_or_mint_appliance_id()


def express_service_code(service_tag: str) -> int:
    """Dell Express Service Code = the Service Tag read as a base-36 integer.

    This is the long number printed as ``EX:`` on the Dell sticker next to the
    ``ST:`` service tag (e.g. ST ``33CXM94`` → EX ``6733469416``).
    """
    return int(service_tag, 36)


def appliance_pin() -> str:
    """Return the 4-digit PIN - the last 4 digits of the Express Service Code.

    The PIN is a HARD function of the Dell Service Tag: the last 4 digits of
    its Express Service Code (``int(tag, 36) % 10000``). Those 4 digits are
    literally printed on the chassis sticker (the tail of the ``EX:`` number),
    so an operator can read the SSID number / admin-password suffix straight
    off the box - no hashing in their head. The cloud-init provisioning flow
    computes the identical value in shell (``set-identity.sh``) and sets the
    matching ``delladmin`` OS password.

    Non-Dell / dev hosts (no readable Service Tag) fall back to a stable hash
    of the random appliance-id so the SSID/PIN still works off a sticker-less
    box. The PIN is NOT a security boundary - it's visible on the device.
    """
    tag = read_dell_service_tag()
    if tag:
        try:
            return f"{express_service_code(tag) % 10000:04d}"
        except ValueError:
            pass  # tag not base-36 (shouldn't happen for a real Dell tag)
    import hashlib

    digest = hashlib.sha256(_read_or_mint_appliance_id().encode("utf-8")).digest()
    return f"{int.from_bytes(digest[:4], 'big') % 10000:04d}"


def _required_leaf_dns_sans() -> frozenset[str]:
    """Per-device DNS SANs - re-evaluated each call because the identity
    seed (Dell Service Tag / appliance-id) is resolved lazily and may not
    exist when the module is imported (fresh checkout, before
    ``meeting-scribe setup``).

    Both names derive from the single device-identity foundation,
    ``appliance_pin()`` - the last 4 digits of the Dell Express Service
    Code, printed on the chassis sticker (e.g. ``9416``):
      * ``meeting-scribe-<pin>.local`` - canonical per-device name
      * ``meeting-<pin>.local`` - operator-friendly short alias
    Both match the 4-digit pin shown in the SSID and admin UI, and are
    published over mDNS by the lifespan task (see ``server_support.mdns``).
    """
    pin = appliance_pin()
    return frozenset(
        {
            f"meeting-scribe-{pin}.local",
            f"meeting-{pin}.local",
            "localhost",
        }
    )


def _appliance_id_path() -> Path:
    """Path that holds the per-device appliance ID.

    Production deployments persist this at ``/etc/meeting-scribe/appliance-id``
    (root-writable, service-readable). Dev / single-tree workflows use
    ``certs/appliance-id`` next to the cert pair so a fresh checkout self-heals
    without root. The prod path wins when present so a single test box can
    transition from dev-checkout-style to prod-installed-style without losing
    its ID.
    """
    prod = Path("/etc/meeting-scribe/appliance-id")
    if prod.exists():
        return prod
    return PROJECT_ROOT / "certs" / "appliance-id"


def _read_or_mint_appliance_id() -> str:
    """Return the appliance ID, generating one on first call.

    The ID is a 16-char hex token (``secrets.token_hex(8)``) - hostname-safe,
    long enough that two random GB10s cannot collide in a fleet of millions.
    Generated once, then frozen on disk; subsequent setup runs reuse it so
    rotated leaf certs preserve the same Subject CN suffix.
    """
    import secrets

    path = _appliance_id_path()
    if path.exists():
        existing = path.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    new_id = secrets.token_hex(8)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(new_id + "\n", encoding="utf-8")
    return new_id


def _current_host_ipv4s() -> frozenset[str]:
    """IPv4 addresses of STABLE host interfaces, folded into the TLS leaf SANs.

    The leaf must be trusted at every address a browser actually reaches the box
    on: the AP IP (``10.42.0.1``) and the WIRED LAN IP (e.g. a DHCP-assigned
    ``192.168.x.y``) - without the wired LAN IP the page renders blank from a LAN
    browser even though the service is up.

    TRANSIENT interfaces are excluded so their IP churn does not rotate the cert.
    Regeneration mints a fresh random key (a new fingerprint), so every device
    that trusted the box gets re-prompted; folding an ephemeral IP into the SANs
    made that happen on every network change. Excluded (mirrors the admin
    console's ``tls._TRANSIENT_IFACE``):
      * ``wlan_sta`` - the WiFi UPLINK (hotel / captive networks). Its DHCP IP
        changes on every network / reconnect and nobody browses to the box at
        its uplink-side address. (Matches ``wifi_sta.STA_IFACE``.)
      * ``wgcf`` - the WARP tunnel; appears/disappears whenever WARP is toggled.
      * container / bridge ifaces (k3s flannel/cni, docker, veth, ...): nobody
        browses to those and they only bloat the SAN.

    Best-effort: returns an empty set if ``ip`` is unavailable, so generation
    still produces the static SANs.
    """
    skip = (
        "lo",
        "wlan_sta",  # WiFi uplink (hotel/captive): ephemeral DHCP IP churns the cert
        "wgcf",  # WARP tunnel: appears/disappears on toggle
        "flannel",
        "cni",
        "docker",
        "veth",
        "br-",
        "kube",
        "cali",
        "cilium",
    )
    try:
        out = subprocess.run(
            ["ip", "-4", "-o", "addr", "show"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout
    except OSError, subprocess.SubprocessError:
        return frozenset()
    ips: set[str] = set()
    for line in out.splitlines():
        parts = line.split()
        # each line reads: <idx>: <iface> inet <ip>/<prefix> ...
        if len(parts) < 4 or parts[2] != "inet" or parts[1].startswith(skip):
            continue
        ip = parts[3].split("/")[0]
        if not ip.startswith(("127.", "169.254.")):
            ips.add(ip)
    return frozenset(ips)


def _ensure_admin_tls_certs() -> tuple[bool, str]:
    """Generate a per-device self-signed leaf under ``certs/`` if missing.

    Idempotent: returns immediately if both files already exist AND already
    carry the required SANs (the static AP/loopback IPs, the per-device DNS
    names, AND every current host IPv4). When the host-IP set drifts (e.g. a
    DHCP reassignment of the LAN IP) the on-disk leaf no longer covers the
    current address, so ``assert_cert_sans`` fails and we regenerate in place.
    That is the startup-side regeneration trigger; the admin-console watchdog
    re-checks on its cycle for the running-box DHCP-change case.

    The generated leaf carries:
      * Subject ``CN=meeting-scribe/<appliance_id>`` - stable per device,
        looked up via :func:`_read_or_mint_appliance_id`.
      * Subject Alternative Names: ``IP:10.42.0.1`` (AP) + ``IP:127.0.0.1`` +
        every current host IPv4 (LAN/STA), plus the per-device ``*.local`` DNS
        names - so the leaf is trusted at every address a browser may use.
      * RSA-2048, 365-day validity, no encryption on the key.

    Used by both ``meeting-scribe setup`` and the ``start`` path so a wiped
    ``certs/`` directory (e.g. a release workflow that ran ``git clean -fdx``)
    self-heals rather than crashing the service.

    Returns (ok, detail):
        ok=True  - certs present (either pre-existing AND valid, or just
                   generated); detail names the appliance ID.
        ok=False - generation failed (openssl missing or error); caller
                   surfaces the detail message to the user.
    """
    from meeting_scribe.runtime.cert_check import (
        CertConfigError,
        assert_cert_sans,
    )

    certs_dir = PROJECT_ROOT / "certs"
    cert_pem = certs_dir / "cert.pem"
    key_pem = certs_dir / "key.pem"

    # Static SANs (AP IP + loopback) plus every current host IPv4, so the leaf is
    # trusted at the LAN/STA address too. Drift in this set forces a regenerate.
    required_ips = set(_REQUIRED_LEAF_IP_SANS) | set(_current_host_ipv4s())

    if cert_pem.exists() and key_pem.exists():
        try:
            assert_cert_sans(
                cert_pem,
                required_ips=required_ips,
                required_dns=set(_required_leaf_dns_sans()),
            )
            return True, f"TLS certs exist in {certs_dir} (SANs validated)"
        except CertConfigError:
            # Stale cert with old SANs (pre-cutover or pre-DNS-SAN
            # rev) - regenerate. The new run produces the v1.0 leaf
            # with both IP:10.42.0.1 AND DNS:meeting-scribe-<pin>.local.
            pass

    if not shutil.which("openssl"):
        return (
            False,
            "openssl not on PATH - install via `apt install openssl` and re-run.",
        )

    certs_dir.mkdir(exist_ok=True)
    appliance_id = _read_or_mint_appliance_id()
    san_pieces = [f"IP:{ip}" for ip in sorted(required_ips)]
    san_pieces += [f"DNS:{name}" for name in sorted(_required_leaf_dns_sans())]
    san_arg = ",".join(san_pieces)

    # Atomic install via temp paths + rename - avoids a half-written cert
    # surviving an interrupted setup run.
    tmp_cert = cert_pem.with_suffix(".pem.tmp")
    tmp_key = key_pem.with_suffix(".pem.tmp")
    result = subprocess.run(  # noqa: S603
        [  # noqa: S607
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-keyout",
            str(tmp_key),
            "-out",
            str(tmp_cert),
            "-days",
            "365",
            "-nodes",
            "-subj",
            # OpenSSL's -subj parser splits RDN on `/`, so the literal slash
            # in the appliance-id-bearing CN must be backslash-escaped.
            rf"/CN=meeting-scribe\/{appliance_id}",
            "-addext",
            f"subjectAltName = {san_arg}",
            "-addext",
            "keyUsage = digitalSignature, keyEncipherment",
            "-addext",
            "extendedKeyUsage = serverAuth",
            "-addext",
            "basicConstraints = critical, CA:FALSE",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        for stale in (tmp_cert, tmp_key):
            stale.unlink(missing_ok=True)
        return (
            False,
            f"openssl cert generation failed (rc={result.returncode}): "
            f"{result.stderr.strip()[:200]}",
        )

    # Move both files into place; if either rename fails we leave the prior
    # cert untouched so the service keeps serving.
    os.replace(tmp_cert, cert_pem)
    os.replace(tmp_key, key_pem)
    try:
        # Group-readable, not 0600: this leaf is SHARED with the :4443 admin
        # console (and the aidp console pod), which may run as a different user
        # in the same group. A 0600 re-mint on 2026-07-08 left the admin
        # console unable to load the key and :4443 died at startup.
        os.chmod(key_pem, 0o640)
    except OSError:
        pass
    return True, (
        f"self-signed leaf generated at {certs_dir} (appliance_id={appliance_id}, SAN={san_arg})"
    )


def _server_url(port: int = DEFAULT_PORT) -> str:
    return f"https://{AP_IP}:{port}"


# Auth-redirect suffixes the admin middleware uses when an
# unauthenticated request hits an admin-gated route. ``/auth`` is the
# legacy entrypoint; ``/signin`` and ``/setup`` were added with the
# multi-step setup wizard. ``meeting-scribe status`` used to interpret
# every benign 302 as "server not responding" because only ``/auth``
# was matched - the 2026-05-14 demo debug session burned an hour on this.
_BENIGN_AUTH_REDIRECT_SUFFIXES: tuple[str, ...] = ("/auth", "/signin", "/setup")


class UnauthenticatedRedirect(Exception):
    """Raised by :func:`_api_request` when the server is healthy but the
    request landed on a sign-in page after the auto-authorize retry.

    Callers that should treat this as "running, awaiting auth" (e.g.
    ``meeting-scribe status``) catch it explicitly. Callers that don't
    catch it get a non-zero CLI exit via Click's default handler with
    a clear message - preferable to the previous silent ``None``
    behavior which made the CLI report empty success for an
    unauthenticated request.

    The ``suffix`` attribute carries the redirect target (``/setup``,
    ``/signin``, ``/auth``) so callers can render useful diagnostics.
    """

    def __init__(self, suffix: str) -> None:
        super().__init__(f"server redirected to {suffix} (not authenticated)")
        self.suffix = suffix


def _api_request(path: str, method: str = "GET", port: int = DEFAULT_PORT) -> dict | None:
    """Make an API request to the canonical AP-IP listener.

    The HTTPS listener binds to ``10.42.0.1`` only (not 0.0.0.0), so
    we hit that address directly. ``127.0.0.1`` no longer routes to
    it. If the admin middleware redirects to a benign auth/signin/setup
    page, authenticate with the deterministic local admin password and
    retry once so CLI diagnostics stay useful on hardened deployments.

    Return values:
      * ``dict`` - successful JSON response.
      * ``None`` - true "no response" (timeout, refused, non-JSON,
        unexpected redirect target).
      * raises :class:`UnauthenticatedRedirect` - the server responded
        but the authorize retry could not pass the auth gate
        (deterministic password mismatch, hardened deployment, etc.).
    """
    import ssl

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    url = f"https://{AP_IP}:{port}{path}"

    jar = CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ctx),
        urllib.request.HTTPCookieProcessor(jar),
    )

    # Sentinel returned by ``_read_json`` to distinguish "benign auth
    # redirect" (try authorize then re-read) from "no response at all"
    # (None - return as-is). We can't raise the typed exception from
    # the inner reader directly because the outer dispatcher needs a
    # chance to authorize first.
    _AUTH_REDIRECT = object()

    def _read_json() -> dict | object | None:
        try:
            req = urllib.request.Request(url, method=method)  # noqa: S310
            with opener.open(req, timeout=5) as resp:
                final_url = resp.geturl()
                if any(final_url.endswith(s) for s in _BENIGN_AUTH_REDIRECT_SUFFIXES):
                    return _AUTH_REDIRECT
                content_type = resp.headers.get("content-type", "")
                if "json" not in content_type:
                    return None
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            # 401/403 - probably hotspot_guard rejecting a POST that
            # arrived without an admin cookie. Returning the redirect
            # sentinel signals the outer dispatcher to authorize +
            # retry; without this branch the HTTPError was caught
            # silently by the outer ``except Exception`` and the
            # authorize-retry path never ran. The same fix applies to
            # every POST/PUT admin endpoint, surfaced most visibly on
            # ``/api/admin/kiosk/mint-nonce`` (2026-05-14).
            if exc.code in {401, 403}:
                return _AUTH_REDIRECT
            raise

    def _authorize() -> bool:
        try:
            from meeting_scribe.setup_state import _effective_admin_password

            password = os.environ.get("SCRIBE_ADMIN_PASSWORD") or _effective_admin_password()
            body = urllib.parse.urlencode({"password": password}).encode()
            req = urllib.request.Request(
                f"https://{AP_IP}:{port}/api/admin/authorize",
                data=body,
                method="POST",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            with opener.open(req, timeout=5) as resp:
                final_url = resp.geturl()
                return resp.status in {200, 303} or not any(
                    final_url.endswith(s) for s in _BENIGN_AUTH_REDIRECT_SUFFIXES
                )
        except Exception:
            return False

    def _redirect_suffix_from(url_str: str) -> str:
        for suffix in _BENIGN_AUTH_REDIRECT_SUFFIXES:
            if url_str.endswith(suffix):
                return suffix
        return "/auth"  # fall-through default; shouldn't be reachable

    try:
        data = _read_json()
    except Exception:
        return None
    if isinstance(data, dict):
        return data
    if data is None:
        return None
    # data is the auth-redirect sentinel - try to authorize and re-read.
    if _authorize():
        try:
            second = _read_json()
        except Exception:
            return None
        if isinstance(second, dict):
            return second
        if second is None:
            return None
        # Still hitting the auth page after a successful-looking authorize -
        # raise so the caller knows the server is up but unauthenticated.
        raise UnauthenticatedRedirect(_redirect_suffix_from(url))
    # Authorize itself failed; surface the underlying redirect.
    raise UnauthenticatedRedirect(_redirect_suffix_from(url))


def _sighup_running_server() -> None:
    """Best-effort SIGHUP to the running meeting-scribe server."""
    _state, pid, origin = _server_state()
    if pid is None:
        click.echo(
            click.style("(no server running; changes will apply on next start)", fg="yellow")
        )
        return
    try:
        os.kill(pid, signal.SIGHUP)
        click.echo(click.style(f"SIGHUP sent to PID {pid} ({origin})", fg="green"))
    except ProcessLookupError:
        click.echo(click.style(f"(PID {pid} not found; stale state?)", fg="yellow"))
    except PermissionError as err:
        raise click.ClickException(
            f"Cannot signal PID {pid}; systemd-managed services may require "
            f"`sudo systemctl reload {_SYSTEMD_UNIT}` instead."
        ) from err


def _parse_duration_spec(spec: str | None) -> float | None:
    """Parse a duration like ``30m``, ``48h``, ``7d``, ``2w`` into hours.

    Returns None for empty/None input. Raises click.BadParameter on
    malformed input so the CLI layer surfaces a clean error instead of
    a stack trace. Kept here (rather than a util module) because
    everything that calls it is CLI-layer.
    """
    if not spec:
        return None
    import re

    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([mhdw])", spec.strip().lower())
    if not m:
        raise click.BadParameter(f"invalid duration {spec!r}; use e.g. '30m', '48h', '7d', '2w'")
    value = float(m.group(1))
    unit = m.group(2)
    per_hour = {"m": 1 / 60, "h": 1.0, "d": 24.0, "w": 24.0 * 7}[unit]
    return value * per_hour


def _post_admin(endpoint: str) -> dict:
    """POST /api/admin/<endpoint> on the running server; return JSON body.

    Shared by ``pause-translation`` and ``resume-translation`` so both
    commands handle a not-running server identically.
    """
    import json as _json
    import urllib.error

    _state, pid, _origin = _server_state()
    if pid is None:
        click.echo(click.style("No server running.", fg="yellow"))
        raise click.exceptions.Exit(0)

    host, admin_port = "127.0.0.1", DEFAULT_PORT
    url = f"http://{host}:{admin_port}/api/admin/{endpoint}"
    req = urllib.request.Request(url, method="POST")  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
            return _json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise click.ClickException(f"{endpoint} endpoint error {e.code}: {e.reason}") from e
    except urllib.error.URLError as e:
        raise click.ClickException(f"{endpoint} endpoint unreachable: {e}") from e
