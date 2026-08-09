"""Live end-to-end probe: meeting start -> WS mic audio -> transcript + translation.

Drives a RUNNING meeting-scribe instance from the outside exactly like the
browser does: starts a meeting over the HTTP API, streams a WAV as s16le
PCM frames over /api/ws using the audio-worklet wire format
([u32 LE sample rate][s16le payload], ~250ms per frame), and asserts that
final transcript events with translations come back before the deadline.

This is the functional probe the mode-switch tooling needs (a /v1/models
200 proves a backend booted, not that the pipeline works), and the
backend-isolation audio gate reuses it with a fixed PCM set.

Usage:
  python benchmarks/e2e_live_probe.py --base-url https://192.168.3.60 \
      --wav benchmarks/samples/<clip>.wav [--wav ...] [--timeout 120]

Exit codes: 0 = PASS, 2 = meeting start refused, 3 = no final transcript,
4 = transcript but no translation, 5 = transport failure.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import ssl
import struct
import sys
import wave
from pathlib import Path

import httpx
import websockets

FRAME_MS = 250
SILENCE_TAIL_S = 3.0


def _load_pcm(path: Path) -> tuple[bytes, int]:
    """Return (s16le mono bytes, sample_rate). WAVs in benchmarks/ are
    16k mono s16le already; anything else is rejected rather than
    resampled so the probe never masks a capture-chain bug."""
    with wave.open(str(path), "rb") as wav:
        if wav.getnchannels() != 1 or wav.getsampwidth() != 2:
            raise SystemExit(f"{path}: probe needs mono s16le WAV")
        return wav.readframes(wav.getnframes()), wav.getframerate()


def _frames(pcm: bytes, rate: int):
    """Yield audio-worklet wire frames: 4-byte LE rate header + payload."""
    header = struct.pack("<I", rate)
    step = int(rate * FRAME_MS / 1000) * 2
    for off in range(0, len(pcm), step):
        yield header + pcm[off : off + step]
    silence = b"\x00" * step
    for _ in range(int(SILENCE_TAIL_S * 1000 / FRAME_MS)):
        yield header + silence


async def run_probe(base_url: str, wavs: list[Path], timeout: float) -> int:
    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE

    async with httpx.AsyncClient(base_url=base_url, verify=False, timeout=30) as api:
        status = (await api.get("/api/status")).json()
        print(f"backends: {json.dumps(status.get('backends'))}")

        start = await api.post("/api/meeting/start", json={})
        if start.status_code != 200:
            print(f"FAIL meeting start: HTTP {start.status_code} {start.text[:300]}")
            return 2
        meeting_id = (start.json().get("meeting") or {}).get("id") or start.json().get("id")
        print(f"meeting started: {meeting_id}")

        ws_url = base_url.replace("https://", "wss://") + "/api/ws"
        finals: list[dict] = []
        translated: list[dict] = []
        try:
            async with websockets.connect(ws_url, ssl=ssl_ctx, max_size=None) as ws:

                async def pump_audio() -> None:
                    for wav_path in wavs:
                        pcm, rate = _load_pcm(wav_path)
                        print(f"streaming {wav_path.name} ({len(pcm) // 2 / rate:.1f}s @ {rate}Hz)")
                        for frame in _frames(pcm, rate):
                            await ws.send(frame)
                            await asyncio.sleep(FRAME_MS / 1000)

                async def collect_events() -> None:
                    while True:
                        raw = await ws.recv()
                        if isinstance(raw, bytes):
                            continue
                        event = json.loads(raw)
                        text = event.get("text") or ""
                        translation = (event.get("translation") or {}).get("text")
                        if text and event.get("is_final", event.get("final")):
                            finals.append(event)
                            print(f"  final: [{event.get('language')}] {text[:70]}")
                        if translation:
                            translated.append(event)
                            print(f"  translation: {translation[:70]}")

                pump = asyncio.create_task(pump_audio())
                collector = asyncio.create_task(collect_events())
                try:
                    await asyncio.wait_for(pump, timeout=timeout)
                    # Finals often land a few seconds after the last frame;
                    # give the pipeline a grace window before judging.
                    grace = time_left = 20.0
                    while time_left > 0 and (not finals or not translated):
                        await asyncio.sleep(1.0)
                        time_left -= 1.0
                    print(f"grace window used: {grace - time_left:.0f}s")
                finally:
                    collector.cancel()
        except (OSError, websockets.WebSocketException) as exc:
            print(f"FAIL transport: {exc}")
            return 5
        finally:
            stop = await api.post("/api/meeting/stop", json={})
            print(f"meeting stop: HTTP {stop.status_code}")

    print(f"finals={len(finals)} translated={len(translated)}")
    if not finals:
        print("FAIL: no final transcript events")
        return 3
    if not translated:
        print("FAIL: transcripts but no translations")
        return 4
    print("PASS")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--wav", action="append", required=True, type=Path)
    parser.add_argument("--timeout", type=float, default=120.0)
    args = parser.parse_args()
    sys.exit(asyncio.run(run_probe(args.base_url, args.wav, args.timeout)))


if __name__ == "__main__":
    main()
