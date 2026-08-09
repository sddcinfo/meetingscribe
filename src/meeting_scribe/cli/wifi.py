"""wifi sub-group: up / down / status for the GB10 WiFi hotspot."""

from __future__ import annotations

import click

from meeting_scribe.cli import cli
from meeting_scribe.cli.operator_ctx import operator_command


@cli.group("wifi")
def wifi_group():
    """WiFi hotspot management (off / admin mode).

    \b
    The GB10 MT7925 radio supports one AP at a time. Runtime modes:
      admin    - fixed SSID (admin_ssid + per-device PIN), captive portal,
                 single SSID serves both admin + guest traffic
      off      - radio dark
    """


@wifi_group.command("up")
@click.option("--ssid", default=None, help="Override SSID")
@click.option("--password", default=None, help="Override password")
@click.option(
    "--band",
    default="a",
    show_default=True,
    type=click.Choice(["a", "bg"]),
    help="WiFi band (a=5GHz, bg=2.4GHz)",
)
@click.option("--channel", default=36, show_default=True, type=int, help="WiFi channel")
@operator_command
def wifi_up(ssid: str | None, password: str | None, band: str, channel: int) -> None:
    """Bring up the WiFi AP in admin mode (captive portal + fixed SSID)."""
    import asyncio as _asyncio

    from meeting_scribe.wifi import build_config
    from meeting_scribe.wifi import wifi_up as _wifi_up

    mode = "admin"
    cfg = build_config(mode, ssid, password, band, channel)
    click.echo(click.style("==> Bringing up WiFi AP (admin mode)...", fg="cyan"))
    _asyncio.run(_wifi_up(cfg))
    click.echo()
    click.echo(click.style("WiFi AP is live! (admin mode)", fg="green", bold=True))
    click.echo(f"  Mode:      {mode}")
    click.echo(f"  SSID:      {cfg.ssid}")
    if cfg.security == "open":
        # OWE (Opportunistic Wireless Encryption): looks like an open
        # network on the join screen but the radio link is DH-encrypted.
        # Captive-gateway gates upstream access via the /auth flow.
        click.echo("  Security:  OWE (open join, no password)")
    else:
        click.echo(f"  Password:  {cfg.password}")
        click.echo("  Security:  WPA3-SAE (PMF required)")
    click.echo(f"  Band:      {'5 GHz' if band == 'a' else '2.4 GHz'} (channel {channel})")
    click.echo(f"  Admin UI:  https://{cfg.ap_ip}/")
    click.echo("  Portal:    captive - sign in at /auth (Phase H)")


@wifi_group.command("down")
@operator_command
def wifi_down_cmd() -> None:
    """Tear down the WiFi AP. Persists wifi_mode=off."""
    import asyncio as _asyncio

    from meeting_scribe.wifi import wifi_down as _wifi_down

    click.echo(click.style("==> Tearing down WiFi AP...", fg="cyan"))
    _asyncio.run(_wifi_down())
    click.secho("WiFi AP stopped. wifi_mode=off persisted.", fg="green")


@wifi_group.command("status")
def wifi_status_cmd() -> None:
    """Show live WiFi status (reads from nmcli/wpa_cli, not just state file)."""
    from meeting_scribe.wifi import wifi_status_sync

    info = wifi_status_sync()
    desired = info.get("desired_mode", "off")
    live = info.get("live_mode", "off")

    click.echo(click.style("WiFi Status", fg="cyan", bold=True))
    click.echo()

    dm_color = "green" if desired != "off" else "yellow"
    click.echo(f"  Desired:     {click.style(desired.upper(), fg=dm_color)}")

    lm_color = "green" if live != "off" else ("yellow" if live == "unknown" else "red")
    click.echo(f"  Live:        {click.style(live.upper(), fg=lm_color)}")

    if info.get("ssid"):
        click.echo(f"  SSID:        {info['ssid']}")
    if info.get("security"):
        sec = info["security"]
        km = sec.get("key_mgmt", "?")
        label = click.style("WPA3-SAE", fg="green") if km == "SAE" else click.style(km, fg="yellow")
        click.echo(f"  Security:    {label} pairwise={sec.get('pairwise_cipher', '?')}")
    if info.get("client_count") is not None:
        click.echo(f"  Clients:     {info['client_count']}")

    rd_configured = info.get("regdomain")
    rd_live = info.get("regdomain_live")
    if rd_live and rd_configured:
        if rd_live == rd_configured:
            click.echo(f"  Regdomain:   {click.style(rd_live, fg='green')}")
        else:
            click.echo(
                f"  Regdomain:   {click.style('DRIFT', fg='red')} "
                f"(configured={rd_configured} live={rd_live})"
            )

    cap = info.get("captive_active")
    if cap is True:
        click.echo(f"  Captive:     {click.style('active', fg='green')}")
    elif cap is False:
        click.echo(f"  Captive:     {click.style('disabled', fg='yellow')}")


# ─── wifi wan - upstream WAN management ────────────────────────


@wifi_group.group("wan")
def wan_group() -> None:
    """Upstream WAN (wired + WiFi STA) management.

    Replaces the GL-MT3000 travel router for portable demos. Wired
    (``enP7s7``) is always preferred when up; WiFi STA (``wlan_sta``) is
    the fallback. Profiles are stored by stable uuid4 id; PSK refs
    point at keys in the age credential store.
    """


def _format_uuid_table(rows: list[dict]) -> str:
    if not rows:
        return "(no profiles)"
    # IDs are printed FULL, never truncated (per feedback_no_id_truncation).
    from meeting_scribe.server_support import settings_store as _store

    lines = [
        f"{'ID':<36}  {'SSID':<24}  {'Security':<9}  {'Band':<6}  {'BSSID':<17}  {'Ch':<4}  REF"
    ]
    for r in rows:
        band = (r.get("band") or "auto").lower()
        band_display = {"a": "5", "bg": "2.4"}.get(band, "auto")
        security = _store._resolve_wan_profile_security(r)
        ref_display = r.get("psk_ref") or "-"
        # ``channel`` is the last channel a successful ``wan up`` locked
        # to - the operator's answer to "which channel is that pinned
        # BSSID on?". ``-`` until the profile has connected once.
        channel_display = str(r.get("channel") or "-")
        lines.append(
            f"{r['id']:<36}  {r['ssid']:<24}  {security:<9}  {band_display:<6}  "
            f"{(r.get('bssid') or '-'):<17}  {channel_display:<4}  {ref_display}"
        )
    return "\n".join(lines)


def _resolve_profile_or_die(*, id_arg: str | None, ssid: str | None) -> dict:
    """Return the WanProfile dict for ``id_arg`` or unique ``ssid``.

    Errors with usage hints if both are missing or ``ssid`` is ambiguous.
    Always called from CLI commands that take ``--id`` and/or ``--ssid``.
    """
    from meeting_scribe.server_support import settings_store as store

    if id_arg:
        prof = store._find_wan_profile_by_id(id_arg)
        if prof is None:
            raise click.ClickException(f"no wan profile with id {id_arg!r}")
        return prof
    if ssid:
        matches = store._find_wan_profiles_by_ssid(ssid)
        if not matches:
            raise click.ClickException(f"no wan profile with ssid {ssid!r}")
        if len(matches) > 1:
            ids = "\n  ".join(p["id"] for p in matches)
            raise click.ClickException(
                f"ssid {ssid!r} is ambiguous - multiple profiles match:\n  {ids}\n"
                f"re-run with --id <full-uuid> to disambiguate."
            )
        return matches[0]
    raise click.ClickException("specify --id or --ssid")


@wan_group.command("up")
@click.option("--id", "id_arg", default=None, help="Stable uuid4 profile id (preferred)")
@click.option("--ssid", default=None, help="SSID (errors if multiple profiles match)")
@click.option(
    "--retune-ap/--no-retune-ap",
    "retune_ap",
    default=True,
    show_default=True,
    help="When the target SSID's strongest BSS is on a different channel from "
    "the AP, retune the AP to match (single-radio AP/STA coexistence). Off "
    "means the call refuses if the AP can't reach the target channel.",
)
@click.option(
    "--force/--no-force",
    "force",
    default=True,
    show_default=True,
    help="Bounce the AP even when guests are connected. Default is on: the "
    "single-radio AP/STA coexistence on the MT7925 means a channel mismatch "
    "makes the upstream unreachable, so a connected guest cannot be allowed "
    "to block the retune. Pass --no-force to refuse the bounce when guests "
    "are present (useful for protecting a recording meeting).",
)
@click.option(
    "--allow-weak-signal",
    "allow_weak_signal",
    is_flag=True,
    default=False,
    help="Connect even to a weak upstream (below the usable-signal floor). Off by "
    "default: a weak upstream is an unreliable WAN and, on the single radio, "
    "destabilizes the serving AP. Separate from --force (which is AP-retune).",
)
def wan_up_cmd(
    id_arg: str | None,
    ssid: str | None,
    retune_ap: bool,
    force: bool,
    allow_weak_signal: bool,
) -> None:
    """Bring up the WAN association for a saved profile.

    Scans for the target SSID, picks the strongest non-DFS BSS, retunes
    the AP to match if needed, then activates the STA - pinned to the
    chosen BSSID so the supplicant doesn't roam to a different BSS at a
    different channel after the retune. DFS radar channels are never used.
    """
    import asyncio as _asyncio

    from meeting_scribe import wifi_wan

    prof = _resolve_profile_or_die(id_arg=id_arg, ssid=ssid)
    click.echo(click.style(f"==> Bringing up WAN: {prof['ssid']} (id={prof['id']})", fg="cyan"))
    try:
        result = _asyncio.run(
            wifi_wan.wan_up(
                prof["id"],
                retune_ap=retune_ap,
                force_retune=force,
                allow_weak_signal=allow_weak_signal,
            )
        )
    except wifi_wan.WanUpError as e:
        if e.code == "uplink_not_co_channel":
            d = e.detail
            raise click.ClickException(
                f"Upstream {prof['ssid']!r} is on ch {d.get('target_channel')} but the "
                f"AP is pinned to ch {d.get('current_channel')}; auto-connect is "
                f"co-channel-only. Re-run with --retune-ap to move the AP to the "
                f"upstream's channel (bounces the AP)."
            ) from e
        if e.code == "uplink_too_weak":
            d = e.detail
            raise click.ClickException(
                f"Upstream {prof['ssid']!r} strongest signal {d.get('best_dbm')} dBm is "
                f"below the usable floor ({d.get('floor_dbm')} dBm). Move closer, or "
                f"re-run with --allow-weak-signal to force it."
            ) from e
        if e.code == "uplink_dfs_only":
            raise click.ClickException(
                f"Upstream {prof['ssid']!r} is reachable only on a DFS (radar) channel, "
                f"which the appliance can't use on its single radio. Pick a 2.4 GHz or "
                f"non-DFS 5 GHz network (ch 36/40/44/48/149...)."
            ) from e
        if e.code == "guests_connected":
            d = e.detail
            raise click.ClickException(
                f"AP has {d.get('clients')} connected guest(s); retune from "
                f"ch {d.get('current_channel')} to ch {d.get('target_channel')} "
                f"would drop them. Re-run with --force to bounce, or wait for "
                f"clients to leave."
            ) from e
        if e.code == "ssid_not_visible":
            raise click.ClickException(
                f"SSID {prof['ssid']!r} not visible in scan ({e.detail.get('scanned')} "
                f"networks seen). Move closer or re-run when in range."
            ) from e
        if e.code == "bss_drift":
            d = e.detail
            raise click.ClickException(
                f"STA associated to a different BSS than chosen "
                f"(expected {d.get('expected_bssid')} ch {d.get('expected_channel')}, "
                f"got {d.get('actual_bssid')} ch {d.get('actual_channel')}). "
                f"This usually means another BSS of the same SSID is much stronger; "
                f"pin the BSSID on the profile to override."
            ) from e
        raise click.ClickException(f"wan_up failed: {e.code} {e.detail}") from e

    retune = result.get("retune")
    if retune and retune.applied:
        click.secho(
            f"  AP retuned to ch {retune.target_channel} ({retune.target_band})",
            fg="cyan",
        )
    elif retune and retune.skipped:
        click.secho(
            f"  AP retune skipped ({retune.reason})",
            fg="yellow",
        )
    click.secho(f"WAN STA associated to {result.get('associated_bss')}", fg="green", bold=True)


@wan_group.command("portal-login")
@click.option("--id", "id_arg", default=None, help="Profile id whose SSID's portal creds to use")
@click.option("--ssid", default=None, help="SSID (defaults to the active profile's SSID)")
def wan_portal_login_cmd(id_arg: str | None, ssid: str | None) -> None:
    """Sign the STA in through an upstream captive portal.

    Uses the resolved profile's ``portal_type`` strategy (``cisco_ise`` /
    ``generic_form`` / ``manual``) and credentials stored as
    ``<SSID>_USERNAME`` / ``<SSID>_PASSWORD`` in the secret store (set via
    ``wifi wan portal-creds set`` or ``sddc gb10 portal-creds``). Run after
    ``wan up`` when the STA shows 'limited'/'portal' connectivity. Idempotent.
    """
    import asyncio as _asyncio

    from meeting_scribe import wifi_wan
    from meeting_scribe.server_support import settings_store as _store

    prof = None
    if id_arg or ssid:
        prof = _resolve_profile_or_die(id_arg=id_arg, ssid=ssid)
    else:
        active_id = _store._effective_wan_active_profile_id()
        prof = _store._find_wan_profile_by_id(active_id) if active_id else None
    if not prof:
        raise click.ClickException("no --id/--ssid given and no active WAN profile")

    portal_type = _store._resolve_wan_portal_type(prof)
    click.echo(
        click.style(f"==> Captive-portal sign-in: {prof['ssid']} ({portal_type})", fg="cyan")
    )
    ok, msg = _asyncio.run(
        wifi_wan.portal_login(
            prof["ssid"],
            portal_type=portal_type,
            portal_origin=prof.get("portal_origin"),
        )
    )
    if ok:
        click.secho(f"  {msg}", fg="green", bold=True)
    else:
        raise click.ClickException(msg)


@wan_group.command("portal-creds")
@click.option("--id", "id_arg", default=None, help="Profile id to attach the creds + strategy to")
@click.option("--ssid", default=None, help="SSID (errors if multiple profiles match)")
@click.option("--username", default=None, help="Portal username (prompted if omitted)")
@click.option(
    "--portal-type",
    type=click.Choice(["cisco_ise", "generic_form", "manual"]),
    default=None,
    help="Sign-in strategy to persist on the profile (default: keep existing).",
)
@click.option(
    "--portal-origin",
    default=None,
    help="generic_form: host the credentials may be POSTed to (operator-confirmed).",
)
@click.option("--show", is_flag=True, help="Show whether creds are stored (masked) and exit.")
def wan_portal_creds_cmd(
    id_arg: str | None,
    ssid: str | None,
    username: str | None,
    portal_type: str | None,
    portal_origin: str | None,
    show: bool,
) -> None:
    """Store (or check) captive-portal credentials for a profile. Write-only.

    Secrets go to the encrypted secret store and are NEVER printed back; only
    a 'set/NOT SET' status is shown. Secrets come from prompt, never argv.
    """
    from meeting_scribe import wifi_wan
    from meeting_scribe.server_support import secret_store
    from meeting_scribe.server_support import settings_store as _store

    prof = _resolve_profile_or_die(id_arg=id_arg, ssid=ssid)
    ukey, pkey = wifi_wan.portal_credential_keys(prof["ssid"])

    if show:
        u_set = secret_store.has_secret(ukey)
        p_set = secret_store.has_secret(pkey)
        click.echo(f"  SSID: {prof['ssid']}  (portal_type={_store._resolve_wan_portal_type(prof)})")
        click.echo(f"  {ukey}: {'set' if u_set else 'NOT SET'}")
        click.echo(f"  {pkey}: {'set' if p_set else 'NOT SET'}")
        return

    user = username or click.prompt("Portal username")
    pw = click.prompt("Portal password", hide_input=True, confirmation_prompt=True)
    try:
        secret_store.set_secrets({ukey: user, pkey: pw})
    except (secret_store.SecretWriteError, ValueError) as exc:
        raise click.ClickException(f"could not store credentials: {exc}") from exc

    updated = dict(prof)
    if portal_type:
        updated["portal_type"] = portal_type
    if portal_origin:
        updated["portal_origin"] = portal_origin
    if portal_type or portal_origin:
        _store._save_wan_profile(updated)

    click.secho(
        f"Stored {ukey} + {pkey} ({len(pw)}-char password) for {prof['ssid']!r} "
        f"(portal_type={_store._resolve_wan_portal_type(updated)}).",
        fg="green",
    )


@wan_group.command("prefer-sta")
@click.option(
    "--on/--off", "enable", default=True, help="Prefer WiFi STA uplink over wired LAN (default: on)"
)
def wan_prefer_sta_cmd(enable: bool) -> None:
    """Prefer the WiFi STA uplink over the wired LAN (or revert).

    Gives the STA default route a metric below wired so it wins when both are
    up - travel-router posture where the wired port is a defunct/secondary
    network. Re-applies to the active STA profile immediately.
    """
    import asyncio as _asyncio

    from meeting_scribe import wifi_wan

    click.echo(click.style(f"==> prefer-STA uplink: {'ON' if enable else 'OFF'}", fg="cyan"))
    # AP-safe: apply_prefer_sta re-stamps the STA route-metric + `device
    # reapply` in place. NOT wan_up - that rescans/retunes and can bounce
    # the AP (dropping connected guests) just to change a route metric.
    result = _asyncio.run(wifi_wan.apply_prefer_sta(enable))
    if result.get("applied"):
        click.secho(
            f"  applied to the active STA profile (metric {result['sta_metric']}, "
            f"default route now {result['default_route']}).",
            fg="green",
        )
    else:
        click.secho("  saved - takes effect on next `wan up`.", fg="green")


@wan_group.command("down")
def wan_down_cmd() -> None:
    """Tear down the active WAN STA association and delete the NM profile."""
    import asyncio as _asyncio

    from meeting_scribe import wifi_wan

    click.echo(click.style("==> Tearing down WAN STA...", fg="cyan"))
    _asyncio.run(wifi_wan.wan_down())
    click.secho("WAN STA torn down.", fg="green")


@wan_group.command("status")
def wan_status_cmd() -> None:
    """Show per-interface WAN status (wired + WiFi STA + active default)."""
    import asyncio as _asyncio

    from meeting_scribe import wifi_wan

    status = _asyncio.run(wifi_wan.wan_status())
    click.echo(click.style("WAN Status", fg="cyan", bold=True))
    click.echo()

    def _pill(label: str, value: bool, *, true: str = "green", false: str = "yellow") -> str:
        return click.style(label, fg=true if value else false)

    wired = status["wired"]
    click.echo(f"  Wired ({wired['iface']}):")
    click.echo(
        f"    Link:        {_pill('UP', wired['up']) if wired['up'] else _pill('DOWN', False, false='red')}"
    )
    if wired["lease"]:
        click.echo(f"    Lease:       {wired['lease']}")
    if wired["profile_name"]:
        click.echo(f"    NM profile:  {wired['profile_name']}")
    if wired["route_metric"] is not None:
        click.echo(f"    Route metric:{wired['route_metric']}")
    click.echo(f"    Default:     {_pill('YES', wired['default_route'])}")

    wifi = status["wifi"]
    click.echo()
    click.echo(f"  WiFi STA ({wifi['iface']}):")
    click.echo(
        f"    Link:        {_pill('UP', wifi['up']) if wifi['up'] else _pill('DOWN', False, false='red')}"
    )
    if wifi["ssid"]:
        click.echo(f"    SSID:        {wifi['ssid']}")
    if wifi["bssid"]:
        click.echo(f"    BSSID:       {wifi['bssid']}")
    if wifi["signal_dbm"] is not None:
        click.echo(f"    Signal:      {wifi['signal_dbm']} dBm")
    if wifi["lease"]:
        click.echo(f"    Lease:       {wifi['lease']}")
    if wifi["profile_name"]:
        click.echo(f"    NM profile:  {wifi['profile_name']}")
    if wifi["route_metric"] is not None:
        click.echo(f"    Route metric:{wifi['route_metric']}")

    conn = wifi.get("connectivity", "unknown")
    conn_color = {"full": "green", "portal": "yellow", "limited": "yellow", "none": "red"}.get(
        conn, "white"
    )
    click.echo(f"    Connectivity:{click.style(conn, fg=conn_color)}")
    if wifi.get("portal_url"):
        click.echo(f"    Portal URL:  {click.style(wifi['portal_url'], fg='blue', underline=True)}")

    click.echo()
    click.echo(f"  Active default route: {status['active_default'] or '(none)'}")


@wan_group.command("scan")
@click.option(
    "--raw",
    is_flag=True,
    help="Show each BSS as its own row instead of consolidating by SSID",
)
def wan_scan_cmd(raw: bool) -> None:
    """Scan for upstream WiFi networks (consolidated by SSID by default).

    DFS radar channels and 6 GHz are omitted - the appliance can't associate
    to them on its single radio, so they are never shown as options.
    """
    import asyncio as _asyncio

    from meeting_scribe import wifi_wan

    # Non-DFS only, at the presentation boundary (both raw and consolidated).
    entries = wifi_wan.drop_dfs(_asyncio.run(wifi_wan.scan_upstream()))
    if not entries:
        click.echo(
            "(no APs visible - radio may be busy with the AP or NM hasn't cached a scan yet)"
        )
        return
    if raw:
        entries = sorted(entries, key=lambda e: e.signal_dbm, reverse=True)
        click.echo(f"{'SSID':<32}  {'BSSID':<17}  {'Ch':<4} {'Signal':<10} Security")
        for e in entries:
            click.echo(
                f"{e.ssid:<32}  {e.bssid:<17}  {e.channel:<4} {e.signal_dbm:<10.1f} {e.security}"
            )
        return
    # Consolidated: one row per (SSID, security). Bands column shows
    # which of 2.4/5 GHz advertise this SSID - handy for picking a
    # band override in the Add form. Security column is the canonical
    # enum (open / owe / wpa2-psk / wpa3-sae / wpa-eap / unknown).
    groups = wifi_wan.consolidate_scan(entries)
    click.echo(f"{'SSID':<32}  {'Bands':<10}  {'APs':<5}  {'Signal':<10}  Security")
    for g in groups:
        bands_str = "+".join("5" if b == "a" else "2.4" for b in g.bands) + " GHz"
        click.echo(
            f"{g.ssid:<32}  {bands_str:<10}  {g.ap_count:<5}  "
            f"{g.best_signal_dbm:<10.1f}  {g.security}"
        )


# ─── wifi wan reconcile - re-apply the firewall posture ─────────


@wan_group.command("reconcile")
def wan_reconcile_cmd() -> None:
    """Re-apply the single captive firewall posture for the current
    interface state, without bouncing the AP.

    Use after an external actor (e.g. k3s/kube-proxy) rebuilds iptables,
    or to apply firewall changes on a running box. Ensures the captive
    ipsets exist, then re-installs the ms-fw rules idempotently.
    """
    import asyncio as _asyncio

    try:
        from meeting_scribe.wifi import reconcile_network_state

        _asyncio.run(reconcile_network_state())
        click.secho("firewall reconciled.", fg="green")
    except Exception as exc:
        click.secho(f"reconcile failed: {exc}", fg="red")
        raise SystemExit(1) from exc


# ─── wifi wan profiles - CRUD ─────────────────────────────────


@wan_group.group("profiles")
def wan_profiles_group() -> None:
    """Saved upstream-WiFi profile management (SSID + PSK ref)."""


@wan_profiles_group.command("ls")
def wan_profiles_ls_cmd() -> None:
    """List saved upstream profiles. IDs printed full."""
    from meeting_scribe.server_support import settings_store

    profiles = settings_store._load_wan_profiles()
    click.echo(_format_uuid_table(profiles))
    active = settings_store._effective_wan_active_profile_id()
    if active:
        click.echo()
        click.echo(f"Active: {active}")


@wan_profiles_group.command("add")
@click.option("--ssid", required=True, help="Upstream WiFi SSID")
@click.option(
    "--security",
    type=click.Choice(["open", "wpa2-psk"], case_sensitive=False),
    default=None,
    help="Security type. 'open' = no auth. 'wpa2-psk' = WPA2/WPA3-mixed "
    "personal (NM's wpa-psk handles both PMK paths). OWE and SAE "
    "are recognised in scans but cannot be saved as profiles until "
    "the next release (Phase 5 - schema-rollback window).",
)
@click.option(
    "--psk-ref",
    "psk_ref",
    default=None,
    help="Key in the age-encrypted credential store (SCREAMING_SNAKE_CASE, "
    "e.g. UPSTREAM_WIFI_PSK). "
    "Required when --security=wpa2-psk. Omit for --security=open.",
)
@click.option(
    "--open",
    "open_network",
    is_flag=True,
    help="DEPRECATED - use --security=open instead. Mutually exclusive with --psk-ref.",
)
@click.option(
    "--band",
    type=click.Choice(["auto", "2.4", "5"], case_sensitive=False),
    default="auto",
    show_default=True,
    help="Band preference: auto = NM picks, 2.4 = stay on 2.4 GHz, 5 = stay on 5 GHz",
)
@click.option(
    "--bssid",
    default=None,
    help="Advanced: pin a specific BSSID (disables roaming). Prefer --band for typical cases.",
)
@click.option(
    "--no-verify-psk-ref",
    is_flag=True,
    help="Skip dry-decrypt validation of psk-ref (useful for tests / first-touch setup)",
)
def wan_profiles_add_cmd(
    ssid: str,
    security: str | None,
    psk_ref: str | None,
    open_network: bool,
    band: str,
    bssid: str | None,
    no_verify_psk_ref: bool,
) -> None:
    """Add a new upstream-WiFi profile. PSK is referenced, never inlined."""
    import uuid as _uuid

    from meeting_scribe.server_support import secrets, settings_store

    # Resolve security from --security / --open / --psk-ref. Same shape
    # acceptance as the REST POST so the two surfaces stay aligned.
    if security and open_network:
        raise click.ClickException("--security and --open are mutually exclusive")
    if open_network and psk_ref:
        raise click.ClickException("--open and --psk-ref are mutually exclusive")
    if security:
        security_lower = security.lower()
    elif open_network:
        security_lower = "open"
    elif psk_ref:
        security_lower = "wpa2-psk"
    else:
        raise click.ClickException(
            "specify --security=open|wpa2-psk (or the legacy --open / --psk-ref aliases)"
        )

    # Cross-field PSK requirement.
    if security_lower == "wpa2-psk" and not psk_ref:
        raise click.ClickException("--security=wpa2-psk requires --psk-ref")
    if security_lower == "open" and psk_ref:
        raise click.ClickException("--security=open must not include --psk-ref")

    if psk_ref and not no_verify_psk_ref and not secrets.psk_ref_exists(psk_ref):
        raise click.ClickException(
            f"psk-ref {psk_ref!r} not found in the age store - add it to the "
            f"credential store first, or re-run with --no-verify-psk-ref"
        )
    # Same-network dedupe: refuse to add a second profile for an
    # (ssid, security) pair that is already saved. Duplicates make every
    # ``--ssid`` lookup ambiguous and litter the UI list; mutate the
    # existing profile instead.
    dup = next(
        (
            p
            for p in settings_store._find_wan_profiles_by_ssid(ssid)
            if settings_store._resolve_wan_profile_security(p) == security_lower
        ),
        None,
    )
    if dup is not None:
        raise click.ClickException(
            f"a {security_lower} profile for ssid {ssid!r} already exists "
            f"(id {dup['id']}). Use `wifi wan profiles edit --id {dup['id']}` "
            f"to change it, or `profiles rm` first."
        )
    # Normalize "2.4" / "5" / "auto" → NM band code.
    band_code = {"2.4": "bg", "5": "a", "auto": "auto"}[band.lower()]
    profile = {
        "id": str(_uuid.uuid4()),
        "ssid": ssid,
        "bssid": bssid,
        "band": band_code,
        "security": security_lower,
        "psk_ref": psk_ref,  # None for open networks
        "channel": None,
        "regdomain": None,
        "last_seen": None,
    }
    settings_store._save_wan_profile(profile)
    click.echo("Added profile (full id printed for copy/paste):")
    click.echo(f"  id       {profile['id']}")
    click.echo(f"  ssid     {profile['ssid']}")
    click.echo(f"  security {security_lower}")
    click.echo(f"  band     {band_code} ({band.lower() if band_code != 'auto' else 'auto'})")
    if bssid:
        click.echo(f"  bssid    {bssid} (pinned - roaming disabled)")
    if psk_ref:
        click.echo(f"  psk_ref  {psk_ref}")


@wan_profiles_group.command("rm")
@click.option("--id", "id_arg", required=True, help="Profile id (full uuid4)")
def wan_profiles_rm_cmd(id_arg: str) -> None:
    """Remove a saved profile by id."""
    from meeting_scribe.server_support import settings_store

    if settings_store._delete_wan_profile(id_arg):
        click.echo(f"Removed profile {id_arg}")
    else:
        raise click.ClickException(f"no profile with id {id_arg!r}")


@wan_profiles_group.command("edit")
@click.option("--id", "id_arg", required=True, help="Profile id (full uuid4)")
@click.option(
    "--bssid",
    default=None,
    help="Pin to a specific BSSID. Pass an empty string ('') to CLEAR the pin "
    "and let ``choose_target_bss`` pick the strongest non-DFS BSS each "
    "activation (recommended for hotel-class deployments with many APs).",
)
@click.option(
    "--band",
    type=click.Choice(["auto", "2.4", "5"], case_sensitive=False),
    default=None,
    help="Override the band preference. Use 'auto' to let NM pick across bands.",
)
@click.option(
    "--allow-weak-signal/--no-allow-weak-signal",
    "allow_weak",
    default=None,
    help="Persist (or clear) the weak-signal opt-in: with it set, wan up and "
    "the periodic reconciler associate even below the usable-signal floor.",
)
def wan_profiles_edit_cmd(
    id_arg: str, bssid: str | None, band: str | None, allow_weak: bool | None
) -> None:
    """Mutate one or more fields on an existing profile.

    Only the flags you pass take effect; omitted flags leave the field as-is.

    Common use: ``wifi wan profiles edit --id <ID> --bssid ''`` to remove a
    stale BSSID pin so ``wan up`` can roam to whichever BSS of the SSID is
    currently strongest (and prefer non-DFS channels - the AP can't beacon
    on a DFS channel without 60+ s of CAC clearance).
    """
    from meeting_scribe.server_support import settings_store

    profile = settings_store._find_wan_profile_by_id(id_arg)
    if profile is None:
        raise click.ClickException(f"no profile with id {id_arg!r}")
    if bssid is not None:
        if bssid == "":
            profile["bssid"] = None
            click.echo("  bssid: pinned → unpinned (will roam to strongest non-DFS BSS)")
        else:
            if not settings_store._is_valid_bssid(bssid):
                raise click.ClickException(f"invalid BSSID {bssid!r}")
            profile["bssid"] = bssid.upper()
            click.echo(f"  bssid: pinned to {bssid.upper()}")
    if band is not None:
        band_code = {"2.4": "bg", "5": "a", "auto": "auto"}[band.lower()]
        profile["band"] = band_code
        click.echo(f"  band: {band_code} ({band.lower()})")
    if allow_weak is not None:
        profile["allow_weak_signal"] = allow_weak
        click.echo(f"  allow_weak_signal: {'on' if allow_weak else 'off'}")
    settings_store._save_wan_profile(profile)
    click.echo(f"Saved profile {id_arg}")


@wan_profiles_group.command("set-active")
@click.option("--id", "id_arg", required=True, help="Profile id (full uuid4)")
def wan_profiles_set_active_cmd(id_arg: str) -> None:
    """Mark a saved profile as the active one (does NOT bring it up)."""
    from meeting_scribe.server_support import settings_store

    settings_store._set_wan_active_profile_id(id_arg)
    click.echo(f"Active profile set to {id_arg}")


# ─── wifi wan verify - REST endpoint smoke ──────────────────────


@wan_group.command("verify")
def wan_verify_cmd() -> None:
    """End-to-end smoke for the WAN/WARP admin REST surface.

    Probes every endpoint the admin-UI WAN card consumes
    (``/api/admin/wan/{status,scan,profiles,mode}`` +
    ``/api/admin/warp/status``) via the auth-handled CLI helper
    in :mod:`meeting_scribe.cli._common`. Useful after a
    ``meeting-scribe restart`` or to validate a deploy.

    Exit codes:
      0  every endpoint returned 2xx + parsable JSON.
      1  authorize failed (deterministic password mismatch - server
         configured for a different one, or the admin gate is
         hardened against this CLI).
      2  one or more endpoints returned an error / non-JSON.
    """
    from meeting_scribe.cli._common import (
        UnauthenticatedRedirect,
        _api_request,
    )

    checks = [
        ("status", "/api/admin/wan/status"),
        ("scan", "/api/admin/wan/scan"),
        ("profiles", "/api/admin/wan/profiles"),
        ("warp", "/api/admin/warp/status"),
    ]
    click.echo(click.style("WAN REST surface", fg="cyan", bold=True))
    failures = 0
    for label, path in checks:
        try:
            data = _api_request(path)
        except UnauthenticatedRedirect as exc:
            click.echo(
                click.style(f"  ✗ {label:<9} ", fg="red") + f"{path}  ·  auth redirect → {exc}"
            )
            raise click.ClickException(
                "authorize failed - the server's admin password store and the "
                "deterministic one this CLI mints don't match. Run "
                "`meeting-scribe doctor` to diagnose."
            ) from exc
        if data is None:
            click.echo(click.style(f"  ✗ {label:<9} ", fg="red") + f"{path}  ·  no JSON")
            failures += 1
            continue
        click.echo(
            click.style(f"  ✓ {label:<9} ", fg="green")
            + f"{path}  ·  {_verify_summary(label, data)}"
        )
    if failures:
        # Exit 2 per the documented contract (1 is reserved for the
        # authorize failure above); ClickException defaults to 1.
        exc = click.ClickException(f"{failures} endpoint(s) failed")
        exc.exit_code = 2
        raise exc


def _verify_summary(label: str, body: dict) -> str:
    """One-line summary per endpoint - same fields the UI consumes."""
    if label == "status":
        wifi = body.get("wifi", {}) or {}
        ap = body.get("ap", {}) or {}
        return (
            f"sta.up={wifi.get('up')}  ssid={wifi.get('ssid')!r:<18}  "
            f"conn={wifi.get('connectivity')}  ap.ch={ap.get('channel')}  "
            f"ap.clients={ap.get('station_count')}  "
            f"default={body.get('active_default')}"
        )
    if label == "scan":
        nets = body.get("networks") or []
        return f"{len(nets)} networks  ·  ap_channel={body.get('ap_channel')}"
    if label == "profiles":
        profs = body.get("profiles") or []
        return f"{len(profs)} profile(s)  ·  active_id={body.get('active_id')}"
    if label == "mode":
        return f"mode={body.get('mode')}  source={body.get('source')}"
    if label == "warp":
        nm = body.get("nm", {}) or {}
        trace = body.get("trace", {}) or {}
        return (
            f"nm.present={nm.get('present')}  nm.active={nm.get('active')}  "
            f"autoconnect={nm.get('autoconnect')}  warp={trace.get('warp')}  "
            f"colo={trace.get('colo')}"
        )
    return "ok"
