"""``meeting-scribe audio`` - authenticated audio routing controls.

The CLI talks to the same admin HTTP API as the UI. It does not edit the
settings file directly, so route validation, live server-mic reconciliation,
and local TTS listener retargeting stay identical across CLI and browser.
"""

from __future__ import annotations

import json
import os
from typing import Any

import click
import httpx

from meeting_scribe.cli import cli
from meeting_scribe.setup_state import _effective_admin_password

DEFAULT_BASE_URL = "https://127.0.0.1"


def _redact_selection(selection: dict[str, Any]) -> dict[str, Any]:
    return {
        "mic_node": selection.get("mic_node") or "",
        "admin_sink_node": selection.get("admin_sink_node") or "",
        "room_sink_node": selection.get("room_sink_node") or "",
        "mic_active": bool(selection.get("mic_active", False)),
        "server_mic_active_live": bool(selection.get("server_mic_active_live", False)),
    }


class AdminApi:
    def __init__(self, *, base_url: str, password: str | None) -> None:
        self.base_url = base_url.rstrip("/")
        self.password = password
        self.client = httpx.Client(verify=False, timeout=10.0, follow_redirects=False)  # noqa: S501

    def __enter__(self) -> AdminApi:
        password = self.password
        if password is None:
            password = os.environ.get("SCRIBE_ADMIN_PASSWORD")
        if password is None and self.base_url in {DEFAULT_BASE_URL, "https://localhost"}:
            password = _effective_admin_password()
        if password is None:
            password = click.prompt("Admin password", hide_input=True)
        resp = self.client.post(f"{self.base_url}/api/admin/authorize", data={"password": password})
        if resp.status_code not in {200, 303}:
            raise click.ClickException(f"admin authentication failed (HTTP {resp.status_code})")
        return self

    def __exit__(self, *_exc: object) -> None:
        self.client.close()

    def get(self, path: str) -> dict[str, Any]:
        resp = self.client.get(f"{self.base_url}{path}")
        if resp.status_code in {401, 403}:
            raise click.ClickException("admin authentication required")
        if not resp.is_success:
            raise click.ClickException(f"GET {path} failed (HTTP {resp.status_code}): {resp.text}")
        return resp.json()

    def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        resp = self.client.post(f"{self.base_url}{path}", json=body)
        if resp.status_code in {401, 403}:
            raise click.ClickException("admin authentication required")
        if not resp.is_success:
            detail = resp.text
            try:
                detail = resp.json().get("error", detail)
            except Exception:
                pass  # non-JSON error body - fall back to the raw response text
            raise click.ClickException(f"POST {path} failed (HTTP {resp.status_code}): {detail}")
        return resp.json()


def _api(base_url: str, password: str | None) -> AdminApi:
    return AdminApi(base_url=base_url, password=password)


@cli.group("audio")
def audio_group() -> None:
    """Authenticated audio routing and interpretation controls."""


def _common_options(fn):
    fn = click.option(
        "--password",
        envvar="SCRIBE_ADMIN_PASSWORD",
        help="Admin password. Defaults to SCRIBE_ADMIN_PASSWORD; local GB10 falls back to deterministic setup password.",
    )(fn)
    fn = click.option(
        "--base-url",
        default=DEFAULT_BASE_URL,
        show_default=True,
        envvar="SCRIBE_ADMIN_URL",
        help="Meeting Scribe admin API base URL.",
    )(fn)
    return fn


@audio_group.command("devices")
@_common_options
def audio_devices_cmd(base_url: str, password: str | None) -> None:
    """List audio devices and the persisted selection as JSON."""
    with _api(base_url, password) as api:
        click.echo(json.dumps(api.get("/api/admin/audio/devices"), indent=2))


@audio_group.command("status")
@_common_options
def audio_status_cmd(base_url: str, password: str | None) -> None:
    """Print current route + interpretation state."""
    with _api(base_url, password) as api:
        route = api.get("/api/admin/audio/route")
        interpretation = api.get("/api/admin/audio/interpretation")
    click.echo(
        json.dumps(
            {
                "route": _redact_selection(route),
                "interpretation": interpretation,
            },
            indent=2,
        )
    )


@audio_group.command("route")
@click.option("--mic-node", help="PipeWire source node for server-side ASR capture.")
@click.option("--admin-sink-node", help="PipeWire sink node for private/admin TTS.")
@click.option("--room-sink-node", help="PipeWire sink node for in-room TTS.")
@click.option(
    "--use-mic/--no-use-mic", default=None, help="Enable/disable server-side mic capture."
)
@_common_options
def audio_route_cmd(
    base_url: str,
    password: str | None,
    mic_node: str | None,
    admin_sink_node: str | None,
    room_sink_node: str | None,
    use_mic: bool | None,
) -> None:
    """Patch the audio route through the same validation as the UI."""
    body: dict[str, Any] = {}
    if mic_node is not None:
        body["mic_node"] = mic_node
    if admin_sink_node is not None:
        body["admin_sink_node"] = admin_sink_node
    if room_sink_node is not None:
        body["room_sink_node"] = room_sink_node
    if use_mic is not None:
        body["mic_active"] = use_mic
    if not body:
        raise click.UsageError("provide at least one route option")
    with _api(base_url, password) as api:
        click.echo(json.dumps(api.post("/api/admin/audio/route", body), indent=2))


@audio_group.group("route-snapshots")
def audio_route_snapshots_group() -> None:
    """List + restore previously-snapshotted audio route bundles (PR1.E/F).

    The snapshot store is updated on every operator-confirmed route
    change and on every background reconcile that would otherwise have
    silently mutated state. ``restore`` re-applies a snapshot atomically
    via the two-phase /restore endpoint - succeeds if the route can be
    applied verbatim, refuses (no mutation) if device state has drifted.
    """


@audio_route_snapshots_group.command("list")
@_common_options
def audio_route_snapshots_list_cmd(base_url: str, password: str | None) -> None:
    """List the persisted route-bundle snapshots, newest first."""
    with _api(base_url, password) as api:
        click.echo(json.dumps(api.get("/api/admin/audio/route/snapshots"), indent=2))


@audio_route_snapshots_group.command("restore")
@click.argument("snapshot_id", required=False)
@_common_options
def audio_route_snapshots_restore_cmd(
    base_url: str,
    password: str | None,
    snapshot_id: str | None,
) -> None:
    """Atomically restore a snapshot's full route tuple.

    With no SNAPSHOT_ID, restores the most recent snapshot.

    Strict exact-apply: if the candidate can't be applied byte-equal
    against the current device state (collision, device drift), exits
    with a non-zero status and prints the diff. No partial application;
    no auto-clear escape hatch - for that, use ``audio route resolve-collision``.
    """
    target_id = snapshot_id
    with _api(base_url, password) as api:
        if not target_id:
            snaps = api.get("/api/admin/audio/route/snapshots").get("snapshots", [])
            if not snaps:
                raise click.UsageError("no snapshots available; nothing to restore from")
            target_id = snaps[0]["id"]
        try:
            result = api.post(
                "/api/admin/audio/route/restore",
                {"snapshot_id": target_id},
            )
        except Exception as exc:
            click.echo(f"restore failed: {exc}", err=True)
            raise click.Abort() from exc
    click.echo(json.dumps(result, indent=2))
    if not result.get("applied"):
        # 422/500 paths still return JSON - print + non-zero exit.
        raise click.Abort()


@audio_group.command("override-status")
@_common_options
def audio_override_status_cmd(base_url: str, password: str | None) -> None:
    """Print the current runtime route override (PR1.B/C).

    A non-null override means a background reconcile detected a
    collision and is masking part of the route at runtime without
    touching settings.json. Resolve via PATCH /api/admin/audio/route
    or restore a known-good snapshot via ``audio route-snapshots restore``.
    """
    with _api(base_url, password) as api:
        click.echo(json.dumps(api.get("/api/admin/audio/route/runtime-override"), indent=2))


@audio_group.command("interpretation")
@click.option("--enabled/--disabled", default=None, help="Enable/disable interpretation TTS.")
@click.option("--admin-language", help="Single target language for admin/private TTS.")
@click.option(
    "--room-language", help="Target language for room TTS; use 'all' for bidirectional room output."
)
@click.option(
    "--pause-flush-ms", type=int, help="Silence before flushing an interpretation phrase."
)
@click.option("--idle-drain-ms", type=int, help="Idle drain timeout for interpretation buffer.")
@click.option(
    "--mute",
    type=click.Choice(
        [
            "mute_room_speaker",
            "unmute_room_speaker",
            "mute_web",
            "unmute_web",
            "mute_bt_headsets",
            "unmute_bt_headsets",
        ]
    ),
    help="Apply the same targeted mute/unmute action exposed in the live admin UI.",
)
@_common_options
def audio_interpretation_cmd(
    base_url: str,
    password: str | None,
    enabled: bool | None,
    admin_language: str | None,
    room_language: str | None,
    pause_flush_ms: int | None,
    idle_drain_ms: int | None,
    mute: str | None,
) -> None:
    """Patch interpretation settings through the admin API."""
    body: dict[str, Any] = {}
    if enabled is not None:
        body["enabled"] = enabled
    if admin_language is not None:
        body["admin_tts_language"] = admin_language
    if room_language is not None:
        body["room_tts_language"] = room_language
    if pause_flush_ms is not None:
        body["pause_flush_ms"] = pause_flush_ms
    if idle_drain_ms is not None:
        body["idle_drain_ms"] = idle_drain_ms
    if mute is not None:
        body["mute"] = mute
    if not body:
        raise click.UsageError("provide at least one interpretation option")
    with _api(base_url, password) as api:
        click.echo(json.dumps(api.post("/api/admin/audio/interpretation", body), indent=2))


@audio_group.group("tts")
def audio_tts_group() -> None:
    """Explicit TTS opt-in toggle (PR1.I).

    Pre-PR1.I, TTS auto-engaged whenever any sink was configured. The
    explicit toggle separates "I have a sink configured for capture"
    from "I want TTS playback."
    """


@audio_tts_group.command("enable")
@_common_options
def audio_tts_enable_cmd(base_url: str, password: str | None) -> None:
    """Turn TTS playback ON. Persists ``tts_enabled = true``."""
    with _api(base_url, password) as api:
        click.echo(
            json.dumps(api.post("/api/admin/audio/tts/enabled", {"enabled": True}), indent=2)
        )


@audio_tts_group.command("disable")
@_common_options
def audio_tts_disable_cmd(base_url: str, password: str | None) -> None:
    """Turn TTS playback OFF without clearing the saved sink."""
    with _api(base_url, password) as api:
        click.echo(
            json.dumps(api.post("/api/admin/audio/tts/enabled", {"enabled": False}), indent=2)
        )


@audio_tts_group.command("status")
@_common_options
def audio_tts_status_cmd(base_url: str, password: str | None) -> None:
    """Print the current ``tts_enabled`` flag."""
    with _api(base_url, password) as api:
        click.echo(json.dumps(api.get("/api/admin/audio/tts/enabled"), indent=2))


@audio_tts_group.command("output-status")
@_common_options
def audio_tts_output_status_cmd(base_url: str, password: str | None) -> None:
    """Print the master gate + per-track TTS-output status (Phase 4).

    Shows, for Room / Glasses / Admin: the track's own enable, the live
    playing indicator (from the sink layer's last delivery), the
    configured sink node, and that node's volume.
    """
    with _api(base_url, password) as api:
        click.echo(json.dumps(api.get("/api/admin/audio/tts/status"), indent=2))


@audio_tts_group.group("master")
def audio_tts_master_group() -> None:
    """Master TTS gate (Phase 4): a true kill switch above every track.

    When off, all TTS output is suppressed (room, admin, glasses, and
    browser-listener demand). Per-track enables live under ``audio tts
    track``.
    """


@audio_tts_master_group.command("enable")
@_common_options
def audio_tts_master_enable_cmd(base_url: str, password: str | None) -> None:
    """Turn the master TTS gate ON (allow tracks to play)."""
    with _api(base_url, password) as api:
        click.echo(json.dumps(api.post("/api/admin/audio/tts/master", {"enabled": True}), indent=2))


@audio_tts_master_group.command("disable")
@_common_options
def audio_tts_master_disable_cmd(base_url: str, password: str | None) -> None:
    """Turn the master TTS gate OFF (suppress ALL TTS output)."""
    with _api(base_url, password) as api:
        click.echo(
            json.dumps(api.post("/api/admin/audio/tts/master", {"enabled": False}), indent=2)
        )


@audio_tts_master_group.command("status")
@_common_options
def audio_tts_master_status_cmd(base_url: str, password: str | None) -> None:
    """Print the current master TTS gate state."""
    with _api(base_url, password) as api:
        click.echo(json.dumps(api.get("/api/admin/audio/tts/master"), indent=2))


@audio_tts_group.command("track")
@click.option(
    "--track",
    required=True,
    type=click.Choice(["room", "glasses", "admin"]),
    help="Which TTS output track to toggle.",
)
@click.option(
    "--enable/--disable",
    "enabled",
    default=None,
    required=True,
    help="Enable or disable this track independently of the master gate.",
)
@_common_options
def audio_tts_track_cmd(
    base_url: str, password: str | None, track: str, enabled: bool | None
) -> None:
    """Toggle one TTS track (room/glasses/admin) independently."""
    with _api(base_url, password) as api:
        click.echo(
            json.dumps(
                api.post("/api/admin/audio/tts/track", {"track": track, "enabled": bool(enabled)}),
                indent=2,
            )
        )


@audio_group.group("glasses")
def audio_glasses_group() -> None:
    """Glasses A2DP TTS output: enable/disable, target sink, target language.

    Gated independently of the ``tts`` group's toggle - the glasses are a
    separate physical A2DP output an operator may want on while the
    admin/room sinks are off, or vice versa.
    """


@audio_glasses_group.command("enable")
@click.option("--sink-node", help="PipeWire sink node for the glasses A2DP output.")
@click.option("--language", help="Target language for glasses TTS.")
@_common_options
def audio_glasses_enable_cmd(
    base_url: str,
    password: str | None,
    sink_node: str | None,
    language: str | None,
) -> None:
    """Turn glasses TTS playback ON, optionally setting sink/language in the same call."""
    body: dict[str, Any] = {"enabled": True}
    if sink_node is not None:
        body["sink_node"] = sink_node
    if language is not None:
        body["language"] = language
    with _api(base_url, password) as api:
        click.echo(json.dumps(api.post("/api/admin/audio/glasses", body), indent=2))


@audio_glasses_group.command("disable")
@_common_options
def audio_glasses_disable_cmd(base_url: str, password: str | None) -> None:
    """Turn glasses TTS playback OFF without clearing the saved sink."""
    with _api(base_url, password) as api:
        click.echo(json.dumps(api.post("/api/admin/audio/glasses", {"enabled": False}), indent=2))


@audio_glasses_group.command("set")
@click.option("--sink-node", help="PipeWire sink node for the glasses A2DP output.")
@click.option("--language", help="Target language for glasses TTS.")
@_common_options
def audio_glasses_set_cmd(
    base_url: str,
    password: str | None,
    sink_node: str | None,
    language: str | None,
) -> None:
    """Configure sink/language without changing the enabled flag."""
    body: dict[str, Any] = {}
    if sink_node is not None:
        body["sink_node"] = sink_node
    if language is not None:
        body["language"] = language
    if not body:
        raise click.UsageError("provide --sink-node and/or --language")
    with _api(base_url, password) as api:
        click.echo(json.dumps(api.post("/api/admin/audio/glasses", body), indent=2))


@audio_glasses_group.command("status")
@_common_options
def audio_glasses_status_cmd(base_url: str, password: str | None) -> None:
    """Print the current glasses TTS enabled/sink_node/language/listener_active state."""
    with _api(base_url, password) as api:
        click.echo(json.dumps(api.get("/api/admin/audio/glasses"), indent=2))


@audio_glasses_group.command("display-enable")
@_common_options
def audio_glasses_display_enable_cmd(base_url: str, password: str | None) -> None:
    """Turn the glasses lens display ON (starts with the next recording meeting)."""
    with _api(base_url, password) as api:
        click.echo(
            json.dumps(api.post("/api/admin/audio/glasses", {"display_enabled": True}), indent=2)
        )


@audio_glasses_group.command("display-disable")
@_common_options
def audio_glasses_display_disable_cmd(base_url: str, password: str | None) -> None:
    """Turn the glasses lens display OFF, stopping it immediately if running."""
    with _api(base_url, password) as api:
        click.echo(
            json.dumps(api.post("/api/admin/audio/glasses", {"display_enabled": False}), indent=2)
        )
