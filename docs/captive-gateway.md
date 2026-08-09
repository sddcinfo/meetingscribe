# Captive gateway

Per-client authorization at the firewall layer. There is exactly **one**
egress posture: when the AP is in `admin` mode, the FORWARD chain only
lets AP→WAN traffic through for clients whose IP is in the
`ms-allowed-admins` ipset. Everything else gets either DROP'd (non-HTTP)
or REDIRECT'd to the local captive sub-app (tcp/80).

Three trust tiers, gated at the kernel firewall:

| Tier | Auth path | Reach 10.42.0.1 | Reach upstream WAN |
|-------------|--------------------------------------|------------------|---------------------|
| Untrusted | none (cookie + ipset both empty) | Yes - /auth | **No** |
| Guest | guest PIN → `ms-allowed-guests` | Yes - guest UI | **No** |
| Admin | admin password → `ms-allowed-admins` | Yes - admin UI | **Yes** |

## SSID + WiFi security

The admin SSID is **fixed by convention**: `Dell Meeting <pin>` where
`<pin>` is the 4-digit appliance PIN (the same number attendees type as
the guest PIN). It is not operator-editable. The WiFi runs **OWE**
(open, no passphrase) - the captive portal + admin sign-in are the
access gate, not an AP-layer PSK.

## Sign-in flow

1. Client joins `Dell Meeting <pin>` (open / OWE).
2. OS captive-portal probe hits `http://10.42.0.1/<probe-path>` - all
   unauthorized tcp/80 is REDIRECT'd to the local sub-app even when the
   OS dials a different hostname.
3. Probe returns a 302 to the `/auth` sign-in page; the OS captive sheet
   pops it.
4. Admin enters password → `POST /api/admin/authorize` validates + sets
   the `scribe_admin` cookie **and** adds the caller's source IP to
   `ms-allowed-admins`.
5. Next probe: `_is_captive_acked` sees the IP in the ipset, returns the
   platform "Success" body - the CNA closes.
6. Admin now browses externally through the AP; the FORWARD rule matches
   their src IP against the admins ipset and ACCEPTs.

Guests are identical except they hit the guest-PIN flow and land in
`ms-allowed-guests`. They get the CNA to close but never get FORWARD
AP→WAN - only admins do.

## Firewall posture (single)

For each WAN interface:

- AP→WAN ACCEPT **iff** src in `ms-allowed-admins` (new/established/related).
- Non-admin tcp/443 to WAN → `REJECT --reject-with tcp-reset` (fail fast
  so the browser shows "connection refused" instead of a 30 s timeout).
- All other AP→WAN → DROP.
- WAN→AP → established/related only.
- MASQUERADE the AP subnet on egress.
- nat PREROUTING: non-admin AP tcp/80 → REDIRECT to the local :80 sub-app.

Plus the AP-iface INPUT allowlist: 443, 4443 (net-daemon admin page), 80,
53, DHCP, ICMP, and admin-gated SSH-22; a trailing AP catch-all DROP. All
rules are tagged `--comment ms-fw` for exact removal.

`ip_forward` is always 1 (the per-IP gating is at the FORWARD/PREROUTING
layer, not the kernel sysctl). v6 forwarding stays off.

## Operator surfaces

- **CLI**: `meeting-scribe wifi wan reconcile` re-applies the firewall
  posture for the current interface state (ensures the ipsets first;
  does **not** bounce the AP). Use it after an external actor rebuilds
  iptables.
- There is no egress-mode selector - the posture is fixed.

## Self-heal

The network daemon's periodic `reconcile_once()` (every 30 s) checks for
the admin-set-referencing `ms-fw` rule via `wifi._ms_fw_present()`. If an
external actor (notably k3s / kube-proxy rebuilding iptables, or a table
flush) has wiped the rules while the AP is up, it re-applies them
automatically. `reconcile_network_state()` ensures the
`ms-allowed-admins` / `ms-allowed-guests` ipsets exist *before* applying
and aborts loudly if they can't be created, so set-referencing rules are
never installed in a state where they'd silently fail (which would deny
admins WAN/SSH).

## What if `ipset` is missing?

The userspace `ipset` package isn't bundled in every Linux base image.
If it's missing:

- `firewall_allowlist.ensure_sets()` returns False
- `reconcile_network_state()` logs an error and **skips** the firewall
  apply rather than installing set-referencing rules that can't match
- **Remediation**: `sudo apt install ipset && meeting-scribe restart`.
  `bootstrap.sh` includes `ipset` so fresh customer images self-heal.

## DHCP / IP identity + idle GC

The captive gate is **IP-based**, not MAC-based.

- NM's shared-mode dnsmasq is sticky-by-MAC, so reconnects usually reuse
  the same IP; the ipset entry stays valid.
- DHCP lease length is 60 minutes; mid-session renewal keeps the IP.
- `firewall_allowlist.gc_loop()` runs every 5 min: it reads
  `/var/lib/NetworkManager/dnsmasq-wlP9s9.leases` and `ipset del`s any
  entry whose IP is no longer leased (handles disconnect-without-logout).
  A stale entry has no security impact - the IP is no longer assigned.

## Edge cases

- **OS captive sheet vs full browser**: the sheet often doesn't share
  cookies with the browser. After admin signs in via the sheet, the
  caller IP is in the admins ipset - that's what gates WAN. The browser
  inherits WAN access without re-authenticating because the gate is
  per-IP, not per-cookie.
- **Multi-device admin**: phone + laptop each authenticate separately
  (per-IP gating).
- **Guest who later signs in as admin**: same IP in both ipsets; the WAN
  gate consults only the admins set.
- **Cookie expires but device stays connected**: GC removes IPs whose
  *lease* is gone, not whose cookie expired. Drain manually with
  `sudo ipset flush ms-allowed-admins` if needed.

## Hard-stop invariants

Tests guard each one (`tests/test_firewall_gateway_mode.py`,
`tests/test_captive_authorize_hooks.py`,
`tests/test_captive_ack_tier_aware.py`,
`tests/test_net_daemon_reconciler.py`):

- The single posture is ipset-gated: AP→WAN ACCEPT carries
  `--match-set ms-allowed-admins src`.
- An unauthorized AP client's tcp/443-to-WAN gets `tcp-reset`; other
  AP→WAN is DROP'd.
- An unauthorized AP HTTP request REDIRECTs to the local port 80.
- The captive sub-app returns Success for an IP in either ipset.
- `_ms_fw_present()` reports unhealthy when the admin-set rule is absent
  (so a partial/wiped apply self-heals).
- `reconcile_network_state()` aborts the apply when the ipsets can't be
  ensured.
