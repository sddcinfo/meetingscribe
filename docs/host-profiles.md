# Host profiles: portability across three targets

meeting-scribe runs on more than the Dell GB10 appliance. The host-profile
framework decides, at process start, which target this machine is and what it is
allowed to do. Three modules carry the whole story:

- `src/meeting_scribe/host_profile.py`: detection, reconciliation, the
  `HostProfile` dataclass, and the `Cap` capability constants.
- `src/meeting_scribe/server_support/capability_gate.py`: per-route capability
  gating (permitted vs ready, and the response-code contract).
- `src/meeting_scribe/server_support/admin_guard.py`: tiered auth (which routes
  need an admin cookie on which hosts), backed by
  `device_identity.auth_required`.

## The three targets

Each profile pins three independent axes (OS, CPU arch, accelerator) plus the
service manager, audio backend, and backend launcher that follow from them.

| Profile          | OS     | Arch    | Accelerator      | Service mgr | Audio     | Launcher | Auth default |
| ---------------- | ------ | ------- | ---------------- | ----------- | --------- | -------- | ------------ |
| `gb10`           | linux  | aarch64 | sm_121           | systemd     | pipewire  | k3s      | on           |
| `linux-server`   | linux  | x86_64  | sm_86 or none    | systemd     | none      | k3s      | off          |
| `macos` (future) | darwin | arm64   | metal            | launchd     | coreaudio | mlx      | off          |

- **`gb10`** is the appliance: the full device set (WiFi AP, PipeWire, BlueZ,
  NetworkManager, Dell DMI identity, mDNS, k3s backends). Every capability is
  asserted, so a missing binary is a preflight failure, not a silent downgrade.
- **`linux-server`** is a headless box (for example amd-gaming, a 12 GB RTX
  3080 Ti). Browser mic only, without an AP radio, a Dell tag, or
  PipeWire-owned devices. Serving is k3s only. Its accelerator resolves to
  `sm_86` when
  `nvidia-smi` is present, else `none`.
- **`macos`** is a future MLX target (launchd, CoreAudio, native MLX because
  podman on Mac has no Metal access). Stubbed today; nothing launches yet.

## Detection and reconciliation

Detection is fail-closed and identity-authoritative. It runs in `_resolve_name`
and reconciles three inputs:

1. **Immutable hardware identity** (`_identity_profile`): `platform.system()`
   plus `platform.machine()` and the Dell DMI strings
   (`/sys/class/dmi/id/product_name`, `board_name`). GB10 is claimed only when a
   `gb10` DMI string is present AND the arch is `aarch64`/`arm64` (the arch guard
   stops a stray "GB10" string from elevating a non-aarch64 box). Darwin is
   `macos`; anything else is `linux-server`. This is the seam tests fake by
   monkeypatch; a deployed service cannot influence it through an env var.
2. **The machine file** `/etc/sddc/host-profile` (`_read_machine_profile`):
   either a `profile=<name>` line or a bare profile name.
3. **The env override** `SCRIBE_PROFILE`.

The reconciliation rules, all raising `HostProfileError` (which aborts startup)
on violation:

- An unknown name from the file or the env is rejected.
- If both the file and the env are set and disagree, the process refuses to
  start. Reconcile them first.
- With no file and no env, the immutable identity wins.
- **Configuration can preserve or reduce, never elevate.** A request for `gb10`
  is refused unless the immutable identity is already `gb10`, because the gb10
  profile grants appliance side effects (device touch, AP bring-up, k3s
  mutations). The one sanctioned lateral move is reducing real GB10 hardware to
  `linux-server`. Any other cross-profile request is refused.

Because a misconfigured host refuses to start rather than run with the wrong
(possibly appliance-elevated) posture, a broken DMI read or a typo in the
machine file surfaces as a hard failure at boot, not as a silently permissive
gate later.

## The capability model

`HostProfile.capabilities` is a `frozenset` of `Cap.*` names. `gb10` holds every
capability; `linux-server` always holds `K3S` and adds each of
`NETWORKMANAGER`, `PIPEWIRE`, `BLUEZ`, `SDDC_CLI`, `NVIDIA_SMI`,
`CONTAINER_STATS` only when its binary is on `PATH` (and never `WIFI_AP`,
`DELL_IDENTITY`, or `MDNS`); `macos` holds none yet. `Cap` is a class of string
constants rather than an Enum so a typo at a gate call site (`Cap.PIPEWIER`) is
an `AttributeError` at import, never a silently-open gate.

Gating is two-stage (`capability_gate.py`):

- **Permitted** (`permitted_by_profile`): static policy, does the selected
  profile allow this capability at all.
- **Ready** (`ready`): permitted AND live. `_live` does a cheap,
  subprocess-free liveness check (BlueZ adapter present, the PipeWire socket
  exists, `/run/NetworkManager` exists); presence-only capabilities pass once
  permitted.

The response-code contract, checked AFTER the admin deny-check so host posture
never leaks to an unauthenticated client:

- **Read / status routes** call `capability_degraded(...)`: HTTP **200** with
  `{available: false, degraded: true, ...}` when a capability is not ready. GET
  discovery keeps working (the frontend cards already branch on
  `available:false`), and the route inventory stays stable.
- **Mutating routes** call `capability_unavailable(...)`: HTTP **503** when a
  capability is not ready, so a rejected state change never reads as success. A
  call site uses **501** explicitly when the capability can never exist on this
  profile.

## Tiered auth

The admin auth model (a Service-Tag-derived password and a sign-in gate) exists
for the appliance, where strangers join the box's own AP. A non-appliance host
has neither a Dell identity nor untrusted AP clients, so `auth_required` defaults
OFF there: the LAN is the trust boundary, matching the single-operator posture.
`device_identity.auth_required` returns the profile default (gb10 on,
linux-server and macos off); `SCRIBE_AUTH_REQUIRED` overrides in either
direction, and unknown hardware fails CLOSED (auth on).

That default is only the baseline. The real per-route decision is the tiered
classification in `admin_guard.py`, which splits routes into an OPEN tier and a
PRIVILEGED tier and is **fail-closed**: a route is OPEN only when it matches an
explicit rule, otherwise it is PRIVILEGED.

- **OPEN** (auth-off hosts serve these without a cookie): GET/HEAD reads (pages,
  `/api/status`, diag reads, meetings, static, the audio/view WebSockets) plus a
  small allowlist of POST mutations that are core meeting operation
  (`/api/meeting/start|stop|cancel`, guest sign-in, the diag beacons).
- **PRIVILEGED** (a valid admin cookie required on EVERY host, even a
  passwordless LAN box): anything that grants a shell, screen share, or
  host/system control. That is the terminal / admin / screen WebSockets, the
  `/present` and `/desktop` pages, and the entire `/api/admin/*` and
  `/api/terminal*` surface.

So `has_admin_session` gates the whole app behind a cookie when
`auth_required()` is true, and on an auth-off host it lets the OPEN tier through
without a cookie while STILL demanding a valid cookie for the PRIVILEGED tier. A
passwordless LAN box is walk-up usable for meetings and never exposes its shell
or host control to an unauthenticated client.

That guarantee only holds because the cookie itself is hard to get:
`POST /api/admin/authorize` verifies the candidate against
`admin-password-hmac` on EVERY profile, auth-off ones included. "Auth off"
means the OPEN tier needs no sign-in, not that sign-in accepts anything -
`setup_state.ensure_claimed()` writes the HMAC at startup on every host, and
minting a cookie for an unverified password would hand the privileged tier to
any unauthenticated caller.

## Pinning a profile on a new host

`/etc/sddc/host-profile` is the single machine-level source of truth, and
`sddc-cli` reads the SAME file, so the app and the CLI agree by construction.
To pin a host, write one of these forms:

    # /etc/sddc/host-profile
    profile=linux-server

or the bare-name form:

    linux-server

Notes:

- You cannot pin `gb10` onto non-gb10 hardware; the immutable identity gate
  refuses it. Pinning is for the sanctioned reduce (`gb10` hardware down to
  `linux-server`) or for making the detected identity explicit.
- `SCRIBE_PROFILE` is honored only when it agrees with the machine file;
  a disagreement aborts startup. Use it for a single-process experiment, not as
  a durable machine setting.
- `ServerConfig.from_profile` then loads that profile's backend defaults
  (ASR/translate URLs, concurrency), which individual `SCRIBE_*` env vars still
  override. A `linux-server` never silently inherits the gb10 ClusterIP
  defaults.

To confirm the effective profile, `get_host_profile()` is the resolved answer;
it is cached per process and re-read on the SIGHUP reload seam
(`reset_host_profile_cache`).
