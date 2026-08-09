"""``sovereignsight`` CLI: mic-bridge, display-sidecar, and an offline decoder.

Every command runs offline with ``--dry-run`` (fake transports, no Bluetooth, no
libopus). The live paths require a bonded GO3 and are only run in the coordinated
hardware-validation step described in the README.
"""

from __future__ import annotations

import asyncio
import logging
import os
import struct
import wave
from collections.abc import AsyncIterator

import click

from .config import (
    DEFAULT_MIC_SINK_NODE,
    DEFAULT_MIC_SOURCE_NODE,
    DEFAULT_SCREENSHOT_DIR,
    DEFAULT_VIEW_WS_URL,
    GB10_VL_MODEL,
    GB10_VL_URL,
    K3S_TTS_URL,
    DisplaySidecarConfig,
    MicBridgeConfig,
    ScreenshotConfig,
    SpeakerBridgeConfig,
)
from .display_sidecar import DisplaySidecar, SidecarWorkerDied
from .mic_bridge import build_mic_bridge
from .opus_decode import OpusMicDecoder
from .speaker_bridge import build_speaker_bridge
from .translate_writer import FakeTranslateWriter, InmoTranslateWriter


def _resolve_mac(explicit: str | None) -> str:
    """Command flag, then $INMO_MAC, then the inmo driver default (lazy import)."""
    if explicit:
        return explicit.upper()
    env = os.environ.get("INMO_MAC")
    if env:
        return env.upper()
    from inmo_go3 import DEFAULT_MAC

    return DEFAULT_MAC


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


@click.group()
@click.option("-v", "--verbose", is_flag=True, help="Debug logging.")
@click.pass_context
def cli(ctx: click.Context, verbose: bool) -> None:
    """Bridge the INMO GO3 glasses to meeting-scribe local ASR/translation."""
    ctx.ensure_object(dict)
    ctx.obj["verbose"] = verbose
    _setup_logging(verbose)


@cli.command("mic-bridge")
@click.option(
    "--mac", default=None, help="Target glasses MAC (default: $INMO_MAC / driver default)."
)
@click.option("--dry-run", is_flag=True, help="Fake source + no Bluetooth + no PipeWire spawn.")
@click.option(
    "--pickup", type=click.Choice(["omni", "directional"]), default="omni", show_default=True
)
@click.option("--source-lang", default="en", show_default=True)
@click.option("--target-lang", default="ja", show_default=True)
@click.option(
    "--mode",
    type=click.Choice(["simultaneous", "dialogue"]),
    default="simultaneous",
    show_default=True,
)
@click.option(
    "--node-name",
    default=DEFAULT_MIC_SOURCE_NODE,
    show_default=True,
    help="PipeWire source node MS captures.",
)
@click.option(
    "--sink-name",
    default=DEFAULT_MIC_SINK_NODE,
    show_default=True,
    help="PipeWire sink node we feed PCM into.",
)
@click.option("--no-route", is_flag=True, help="Do not run `meeting-scribe audio route`.")
@click.option(
    "--capture",
    "capture_path",
    default=None,
    help="Tee raw AudioData records for offline `decode`.",
)
@click.option(
    "--max-messages", type=int, default=None, help="Stop after N messages (dry-run demo)."
)
@click.pass_context
def mic_bridge_cmd(
    ctx: click.Context,
    mac: str | None,
    dry_run: bool,
    pickup: str,
    source_lang: str,
    target_lang: str,
    mode: str,
    node_name: str,
    sink_name: str,
    no_route: bool,
    capture_path: str | None,
    max_messages: int | None,
) -> None:
    """Capture the GO3 mic, decode Opus to PCM, feed meeting-scribe ASR."""
    cfg = MicBridgeConfig(
        mac=mac,
        pickup=pickup,
        source_language=source_lang,
        target_language=target_lang,
        mode=mode,
        mic_source_node=node_name,
        mic_sink_node=sink_name,
        route_meeting_scribe=not no_route,
        capture_path=capture_path,
        dry_run=dry_run,
    )
    resolved = None if dry_run else _resolve_mac(mac)
    bridge = build_mic_bridge(cfg, mac=resolved)
    try:
        bridge.run(max_messages=max_messages)
    except KeyboardInterrupt:
        click.echo("interrupted; stopping mic bridge")


async def _demo_view_source() -> AsyncIterator[str]:
    """A tiny offline transcript stream for `display-sidecar --dry-run`.

    Sends one non-final event (filtered out), then two completed bilingual
    segments, so the DONE-filter + push path is visible without meeting-scribe.
    """
    import json

    yield json.dumps(
        {
            "segment_id": "s1",
            "revision": 0,
            "is_final": False,
            "text": "hello",
            "translation": {"status": "in_progress", "text": None, "target_language": "ja"},
        }
    )
    await asyncio.sleep(0.5)  # idle gap -> leave catch-up, go live
    yield json.dumps(
        {
            "segment_id": "s1",
            "revision": 1,
            "is_final": True,
            "text": "hello there",
            "translation": {"status": "done", "text": "こんにちは", "target_language": "ja"},
        }
    )
    await asyncio.sleep(0.2)
    yield json.dumps(
        {
            "segment_id": "s2",
            "revision": 0,
            "is_final": True,
            "text": "good morning",
            "translation": {"status": "done", "text": "おはよう", "target_language": "ja"},
        }
    )


@cli.command("display-sidecar")
@click.option(
    "--mac", default=None, help="Target glasses MAC (default: $INMO_MAC / driver default)."
)
@click.option("--dry-run", is_flag=True, help="Fake writer + demo transcript stream, no Bluetooth.")
@click.option("--ws-url", default=DEFAULT_VIEW_WS_URL, show_default=True)
@click.option("--role", type=click.Choice(["phone", "glasses"]), default="phone", show_default=True)
@click.option("--source-lang", default="en", show_default=True)
@click.option("--target-lang", default="ja", show_default=True)
@click.option("--queue-maxsize", type=int, default=64, show_default=True)
@click.option("--write-timeout", type=float, default=3.0, show_default=True)
@click.option(
    "--capture/--no-capture",
    default=False,
    show_default=True,
    help="Periodically screenshot the lens for the live preview + OCR check.",
)
@click.option(
    "--keepalive/--no-keepalive",
    default=True,
    show_default=True,
    help="Hold the glasses A2DP transport open with a silent stream so the "
    "sink-suspend re-acquire banner never covers the lens mid-caption.",
)
@click.option(
    "--buttons/--no-buttons",
    default=True,
    show_default=True,
    help="Act on GO3 physical button + temple-touchpad gestures (prod-only, meeting-scoped).",
)
@click.pass_context
def display_sidecar_cmd(
    ctx: click.Context,
    mac: str | None,
    dry_run: bool,
    ws_url: str,
    role: str,
    source_lang: str,
    target_lang: str,
    queue_maxsize: int,
    write_timeout: float,
    capture: bool,
    keepalive: bool,
    buttons: bool,
) -> None:
    """Stream completed translations from meeting-scribe to the lens."""
    cfg = DisplaySidecarConfig(
        mac=mac,
        view_ws_url=ws_url,
        role=role,
        source_language=source_lang,
        target_language=target_lang,
        queue_maxsize=queue_maxsize,
        write_timeout_s=write_timeout,
        capture_enabled=capture,
        keepalive_enabled=keepalive,
        buttons_enabled=buttons,
        dry_run=dry_run,
    )
    if dry_run:
        writer = FakeTranslateWriter()
        sidecar = DisplaySidecar(cfg, writer, source_factory=_demo_view_source)

        async def _demo() -> None:
            await writer.open()
            vc = await sidecar.run_once(_demo_view_source(), drain=True)
            for line in writer.sent:
                click.echo(f"-> lens: {line.original!r} / {line.translation!r}")
            click.echo(
                f"emitted={vc.emitted} filtered={vc.filtered_out} deduped={vc.deduped} dropped={sidecar.dropped}"
            )

        asyncio.run(_demo())
        return

    writer = InmoTranslateWriter(
        mac=_resolve_mac(mac),
        role=role,
        source_language=source_lang,
        target_language=target_lang,
        write_timeout_s=write_timeout,
    )
    sidecar = DisplaySidecar(cfg, writer)
    try:
        asyncio.run(sidecar.run())
    except KeyboardInterrupt:
        click.echo("interrupted; stopping display sidecar")
    except SidecarWorkerDied as exc:
        # A supervised worker died mid-meeting: exit nonzero so the unit's
        # Restart=on-failure restarts a clean sidecar (the health record already
        # carries the worker error).
        raise SystemExit(1) from exc


@cli.command("tts-say")
@click.argument("text")
@click.option(
    "--mac", default=None, help="Target glasses MAC (default: $INMO_MAC / driver default)."
)
@click.option(
    "--dry-run", is_flag=True, help="Fake TTS + null encoder + no Bluetooth, no meeting-scribe."
)
@click.option(
    "--route",
    type=click.Choice(["internal", "external"]),
    default="internal",
    show_default=True,
    help="internal = glasses speaker; external = INMO Speaker (broadcast-other).",
)
@click.option(
    "--direction",
    type=click.Choice(["self", "other"]),
    default=None,
    help="self -> external, other -> internal (overrides --route).",
)
@click.option(
    "--voice", default="studio", show_default=True, help="meeting-scribe studio voice name."
)
@click.option(
    "--language",
    "--lang",
    "language",
    default="ja",
    show_default=True,
    help="Language of the text (TTS-native).",
)
@click.option(
    "--tts-url", default=K3S_TTS_URL, show_default=True, help="meeting-scribe TTS service base URL."
)
@click.option(
    "--packets-per-message",
    type=int,
    default=3,
    show_default=True,
    help="Opus packets packed per AudioData (frameLength split).",
)
@click.pass_context
def tts_say_cmd(
    ctx: click.Context,
    text: str,
    mac: str | None,
    dry_run: bool,
    route: str,
    direction: str | None,
    voice: str,
    language: str,
    tts_url: str,
    packets_per_message: int,
) -> None:
    """Synthesize TEXT via meeting-scribe TTS and play it out the glasses speaker.

    DECOMPILE-ONLY audio-out path: offline runs (``--dry-run``) exercise the full
    TTS -> Opus encode -> AudioData -> AUDIO-envelope wiring with fakes; the live
    path needs meeting-scribe TTS up and a bonded GO3, and NEEDS HARDWARE
    VALIDATION (see the README audio-out checklist).
    """
    cfg = SpeakerBridgeConfig(
        mac=mac,
        route=route,
        direction=direction,
        tts_url=tts_url,
        voice=voice,
        language=language,
        packets_per_message=packets_per_message,
        dry_run=dry_run,
    )
    resolved = None if dry_run else _resolve_mac(mac)
    bridge = build_speaker_bridge(cfg, mac=resolved)
    try:
        stats = bridge.say(text)
    except KeyboardInterrupt:
        click.echo("interrupted; stopping tts-say")
        return
    click.echo(
        f"tts-say: route={bridge.route.value} messages={stats.messages_sent} "
        f"packets={stats.packets_encoded} pcm_bytes={stats.pcm_bytes} cancelled={stats.cancelled}"
    )


@cli.command("decode")
@click.argument("capture_file", type=click.Path(exists=True))
@click.argument("wav_out", type=click.Path())
@click.option("--sample-rate", type=int, default=16000, show_default=True)
@click.option("--channels", type=int, default=1, show_default=True)
def decode_cmd(capture_file: str, wav_out: str, sample_rate: int, channels: int) -> None:
    """Decode a captured AudioData record stream (from `mic-bridge --capture`) to WAV.

    Offline Opus decode validator: feed it a `--capture` file and listen to the
    WAV to confirm the AudioData/Opus/frameLength assumptions hold on real audio.
    Needs opuslib + a system libopus.
    """
    decoder = OpusMicDecoder(sample_rate=sample_rate, channels=channels)
    pcm = bytearray()
    with open(capture_file, "rb") as fh:
        while True:
            header = fh.read(4)
            if len(header) < 4:
                break
            (length,) = struct.unpack("<I", header)
            record = fh.read(length)
            if len(record) < length:
                break
            pcm += decoder.feed(record)
    with wave.open(wav_out, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(bytes(pcm))
    click.echo(
        f"decoded {decoder.packets_decoded} packets ({decoder.decode_errors} errors) "
        f"-> {wav_out} ({len(pcm)} PCM bytes)"
    )


@cli.command("screenshot")
@click.option(
    "--mac", default=None, help="Target glasses MAC (default: $INMO_MAC / driver default)."
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Fake media session + synthetic screenshot + fake VL, no Bluetooth.",
)
@click.option(
    "--out-dir",
    default=DEFAULT_SCREENSHOT_DIR,
    show_default=True,
    help="Where to write the screenshot.",
)
@click.option(
    "--describe/--no-describe",
    default=False,
    show_default=True,
    help="Describe the screenshot via GB10 VL.",
)
@click.option(
    "--vl-url",
    default=GB10_VL_URL,
    show_default=True,
    help="GB10 VL /v1/chat/completions base URL.",
)
@click.option("--vl-model", default=GB10_VL_MODEL, show_default=True)
@click.option(
    "--deadline",
    "receive_deadline",
    type=float,
    default=15.0,
    show_default=True,
    help="Seconds to await the image.",
)
@click.pass_context
def screenshot_cmd(
    ctx: click.Context,
    mac: str | None,
    dry_run: bool,
    out_dir: str,
    describe: bool,
    vl_url: str,
    vl_model: str,
    receive_deadline: float,
) -> None:
    """Request a screenshot from the glasses, reassemble it, save it, ack it.

    The autonomous display-verification loop: send the ControlCommand SCREENSHOT
    trigger, wait for the returned framebuffer, reassemble the transport frames
    into an image file, send the screenshot ack, and optionally describe it with
    the GB10 VL model. DECOMPILE-ONLY, NEEDS HARDWARE VALIDATION (README H).
    """
    from .screenshot import build_screenshot_session, build_vision_client, take_screenshot

    cfg = ScreenshotConfig(
        mac=mac,
        out_dir=out_dir,
        receive_deadline_s=receive_deadline,
        describe=describe,
        vl_url=vl_url,
        vl_model=vl_model,
        dry_run=dry_run,
    )
    session = build_screenshot_session(cfg, mac=None if dry_run else _resolve_mac(mac))
    vision = (
        build_vision_client(dry_run=dry_run, vl_url=vl_url, vl_model=vl_model) if describe else None
    )
    result = take_screenshot(
        session, out_dir=out_dir, receive_deadline_s=receive_deadline, vision=vision
    )
    if not result.ok:
        click.echo("screenshot: no image received (deadline reached)")
        return
    click.echo(
        f"screenshot: saved {result.saved_path} ({len(result.image)} bytes, "
        f"type={result.image.image_type}, acked={result.acked})"
    )
    if result.description is not None:
        click.echo(f"describe [{result.description.model}]: {result.description.text}")


@cli.command("lens-test")
@click.option(
    "--mac", default=None, help="Target glasses MAC (default: $INMO_MAC / driver default)."
)
@click.option("--source-lang", default="en", show_default=True)
@click.option("--target-lang", default="ja", show_default=True)
@click.option(
    "--original",
    default="Hello, this is a lens render test.",
    show_default=True,
    help="Text for the original slot (source language).",
)
@click.option(
    "--translation",
    default="これはレンズ表示のテストです。",
    show_default=True,
    help="Text for the translation slot (target language).",
)
@click.option(
    "--online/--no-online",
    default=True,
    show_default=True,
    help="IS_ONLINE_TRANSLATE flag sent in translation_setting (A/B the render mode).",
)
@click.option(
    "--settle",
    type=float,
    default=1.5,
    show_default=True,
    help="Seconds to wait after the push before the screenshot.",
)
@click.option("--out-dir", default=DEFAULT_SCREENSHOT_DIR, show_default=True)
@click.option(
    "--no-screenshot",
    is_flag=True,
    help="Push the line and hold the session open briefly so a human can eyeball the lens, no capture.",
)
def lens_test_cmd(
    mac: str | None,
    source_lang: str,
    target_lang: str,
    original: str,
    translation: str,
    online: bool,
    settle: float,
    out_dir: str,
    no_screenshot: bool,
) -> None:
    """Controlled lens-render test: open ch5, push ONE known bilingual line, screenshot it.

    Isolates the display-sidecar -> lens E2E (README section E, still unchecked)
    from the whole meeting pipeline. One ch5 session does the exact writer
    handshake (switch_translation_open + translation_setting + translation_text),
    waits, then takes one inline screenshot, so a saved frame proves whether a
    PUSHED line actually renders and which IS_ONLINE_TRANSLATE / language config
    makes it render. Reuses the sidecar's own InmoTranslateWriter so a passing
    test validates the real path, not a parallel one.
    """
    import time
    from pathlib import Path

    from .models import DisplayLine

    writer = InmoTranslateWriter(
        mac=_resolve_mac(mac),
        role="phone",
        source_language=source_lang,
        target_language=target_lang,
        online=online,
        configure_display=True,
    )
    line = DisplayLine(
        segment_id="lens-test",
        revision=0,
        original=original,
        translation=translation,
        target_language=target_lang,
        source_language=source_lang,
        seq=1,
    )

    async def _run() -> None:
        await writer.open()
        click.echo(f"ch5 open: online={online} {source_lang}->{target_lang}")
        outcome = await writer.send(line)
        click.echo(
            f"pushed translation_text: delivered={outcome.delivered} "
            f"(sends_ok={writer.sends_ok} timed_out={writer.sends_timed_out} "
            f"dropped={writer.sends_dropped} reconnects={writer.reconnects})"
        )
        if no_screenshot:
            click.echo(f"holding session {settle:.1f}s for a human to look at the lens...")
            await asyncio.sleep(settle)
            await writer.close()
            return
        await asyncio.sleep(settle)
        img = await writer.capture_screenshot(deadline_s=4.0)
        await writer.close()
        if img is None:
            click.echo("screenshot: no image (deadline/timeout)")
            return
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        suffix = "png" if img[:8] == b"\x89PNG\r\n\x1a\n" else "jpg"
        path = Path(out_dir) / f"lens-test-{int(time.time())}.{suffix}"
        path.write_bytes(img)
        click.echo(f"screenshot: saved {path} ({len(img)} bytes)")

    asyncio.run(_run())


@cli.group("camera")
def camera_group() -> None:
    """Camera capture + media enumeration over the control channel."""


def _send_control(mac: str | None, dry_run: bool, label: str, payload: bytes) -> None:
    """Send a one-shot control payload (dry-run just reports it)."""
    if dry_run:
        click.echo(f"[dry-run] {label}: {len(payload)} bytes -> {payload.hex()}")
        return
    from .media_source import InmoMediaSession

    session = InmoMediaSession(mac=_resolve_mac(mac))
    session.open()
    try:
        session.send(payload)
        click.echo(f"{label}: sent {len(payload)} bytes")
    finally:
        session.close()


@camera_group.command("take-photo")
@click.option(
    "--mac", default=None, help="Target glasses MAC (default: $INMO_MAC / driver default)."
)
@click.option("--dry-run", is_flag=True, help="Build the payload only, no Bluetooth.")
@click.option(
    "--ask", default=None, help="Take the photo and ask the assistant this question about it."
)
def camera_take_photo_cmd(mac: str | None, dry_run: bool, ask: str | None) -> None:
    """Trigger a photo capture (optionally with an assistant question)."""
    from . import camera_control

    if ask:
        _send_control(
            mac, dry_run, f"take-photo-and-ask {ask!r}", camera_control.take_photo_and_ask(ask)
        )
    else:
        _send_control(mac, dry_run, "take-photo", camera_control.take_photo())


@camera_group.command("page")
@click.argument(
    "action",
    type=click.Choice(
        sorted(
            [
                "enter-photo",
                "exit-photo",
                "enter-record",
                "exit-record",
                "state",
                "shoot",
                "record-start",
                "record-stop",
            ]
        )
    ),
)
@click.option(
    "--mac", default=None, help="Target glasses MAC (default: $INMO_MAC / driver default)."
)
@click.option("--dry-run", is_flag=True, help="Build the payload only, no Bluetooth.")
def camera_page_cmd(action: str, mac: str | None, dry_run: bool) -> None:
    """Drive the camera page (enter/exit photo/record, shoot, request state)."""
    from . import camera_control

    _send_control(mac, dry_run, f"camera page {action}", camera_control.camera_action(action))


@camera_group.command("list-media")
@click.argument(
    "kind",
    type=click.Choice(sorted(["all", "photos", "videos", "notes", "records"])),
    default="all",
)
@click.option(
    "--mac", default=None, help="Target glasses MAC (default: $INMO_MAC / driver default)."
)
@click.option("--dry-run", is_flag=True, help="Build the payload only, no Bluetooth.")
def camera_list_media_cmd(kind: str, mac: str | None, dry_run: bool) -> None:
    """Enumerate new on-glasses media of a kind (queryAllUnsyncedData)."""
    from . import camera_control

    _send_control(mac, dry_run, f"list-media {kind}", camera_control.query_unsynced_media(kind))


@camera_group.command("describe")
@click.argument("image_path", type=click.Path(exists=True))
@click.option("--dry-run", is_flag=True, help="Fake VL client, no network.")
@click.option(
    "--vl-url",
    default=GB10_VL_URL,
    show_default=True,
    help="GB10 VL /v1/chat/completions base URL.",
)
@click.option("--vl-model", default=GB10_VL_MODEL, show_default=True)
@click.option("--prompt", default=None, help="Override the describe prompt.")
def camera_describe_cmd(
    image_path: str, dry_run: bool, vl_url: str, vl_model: str, prompt: str | None
) -> None:
    """Describe a local image file via the GB10 VL model (offline with --dry-run)."""
    from .screenshot import build_vision_client
    from .vision import DEFAULT_DESCRIBE_PROMPT

    with open(image_path, "rb") as fh:
        image_bytes = fh.read()
    vision = build_vision_client(dry_run=dry_run, vl_url=vl_url, vl_model=vl_model)
    result = vision.describe(image_bytes, prompt or DEFAULT_DESCRIBE_PROMPT)
    click.echo(f"describe [{result.model}]: {result.text}")


if __name__ == "__main__":
    cli()
