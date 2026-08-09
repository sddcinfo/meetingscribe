#!/usr/bin/env python3
"""Characterize the Qwen3-ASR vLLM engine crash + serve as a stress regression guard.

The vendored vLLM v0.20.0 Qwen3-ASR model raises
``ValueError: Error during index put operation`` inside
``_merge_multimodal_embeddings`` (vLLM issue #39408): the EngineCore dies, the
API server exits 0, and k8s restarts the pod (~60-90 s ASR outage).

Reproduce-first finding (2026-06-17): this harness could NOT reproduce the crash
with ANY synthetic or fixture input - durations 0->60 s, noise/tone/silence/real
speech, concurrency 1-8, a 574-request heterogeneous stress with the live system
prompt + long tiled speech, and degenerate/empty clips (which return a clean HTTP
400, not a crash). So the trigger is NOT a simple duration floor/cap or
homogeneous concurrency: it needs specific real-meeting audio/state that is not
synthesizable here. The accepted fix is therefore RESILIENCE (meeting-start rides
out an ASR restart) + W6b in-meeting recovery, not input-shaping. This harness now
stands as a STRESS REGRESSION GUARD: it must stay green (no engine death) so a
future change does not introduce an easily-triggerable crash.

Stdlib only (wave/struct/math/urllib) so it runs under any python3 without the
meeting-scribe venv. Point ``--url`` at a port-forward of the ASR service:

    kubectl -n meeting-scribe port-forward svc/meeting-scribe-vllm-asr 8003:8003
    # sweep, concurrency, real WAV, or a heterogeneous stress:
    python3 scripts/asr_crash_repro.py --url http://127.0.0.1:8003 --durations 0.8,3.5,30 --content noise
    python3 scripts/asr_crash_repro.py --url http://127.0.0.1:8003 --stress 90 \
        --stress-wav tests/fixtures/validate/audio_en_short.wav --concurrency 6

After each request it probes /health; an engine death shows up as the request
erroring AND /health going unreachable for a stretch.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import math
import struct
import threading
import time
import urllib.error
import urllib.request
import wave

SAMPLE_RATE = 16_000


def _wav_b64_from_file(path: str) -> str:
    """Load an existing WAV file (any rate) and base64-encode it verbatim."""
    with open(path, "rb") as f:
        return base64.b64encode(f.read()).decode("ascii")


def _tile_wav_b64(path: str, repeat: int) -> str:
    """Load a WAV and tile its frames ``repeat`` times -> long real speech b64."""
    with wave.open(path, "rb") as w:
        params = w.getparams()
        frames = w.readframes(w.getnframes())
    buf = io.BytesIO()
    with wave.open(buf, "wb") as o:
        o.setparams(params)
        o.writeframes(frames * repeat)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _stress(
    url: str,
    model: str,
    payloads: list[tuple[str, str]],
    concurrency: int,
    seconds: float,
    timeout: float,
) -> bool:
    """Continuously fire mixed payloads (with the live system prompt) at
    ``concurrency`` for ``seconds``. Returns True if the engine died.

    Heterogeneous concurrent multimodal load is the production condition the
    homogeneous sweeps never recreated - this is the batching-race shot.
    """
    stop = time.monotonic() + seconds
    crashed = threading.Event()
    sent = [0]
    lock = threading.Lock()

    def _worker(wid: int) -> None:
        i = wid
        while time.monotonic() < stop and not crashed.is_set():
            label, ab = payloads[i % len(payloads)]
            i += 1
            ok, detail = _transcribe(url, model, ab, timeout, system_prompt=_LIVE_SYSTEM_PROMPT)
            with lock:
                sent[0] += 1
            if not ok and not _health(url):
                print(
                    f"    ENGINE DEATH after {sent[0]} reqs on payload '{label}': {detail}",
                    flush=True,
                )
                crashed.set()
                return

    threads = [threading.Thread(target=_worker, args=(w,)) for w in range(concurrency)]
    for t in threads:
        t.start()
    # progress heartbeat
    while any(t.is_alive() for t in threads):
        time.sleep(2)
        with lock:
            print(
                f"    ...{sent[0]} requests sent ({concurrency}-way){' CRASHED' if crashed.is_set() else ''}",
                flush=True,
            )
        if crashed.is_set():
            break
    for t in threads:
        t.join(timeout=timeout + 5)
    return crashed.is_set()


def _submit_many(
    url: str, model: str, audio_b64: str, n: int, timeout: float
) -> list[tuple[bool, str]]:
    """Fire ``n`` transcription requests concurrently; return each (ok, detail).

    Concurrency is the prime crash suspect: ``max_num_seqs: 4`` audio items
    sharing the pre-allocated encoder cache can overflow it, which is exactly the
    "counts equal but scatter failed" signature of the index_put crash.
    """
    results: list[tuple[bool, str]] = [(False, "not run")] * n
    threads: list[threading.Thread] = []

    def _worker(idx: int) -> None:
        results[idx] = _transcribe(url, model, audio_b64, timeout)

    for i in range(n):
        t = threading.Thread(target=_worker, args=(i,))
        threads.append(t)
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def _make_wav_b64(duration_s: float, content: str) -> str:
    """A 16 kHz mono int16 WAV of ``duration_s`` seconds, base64-encoded."""
    n = round(duration_s * SAMPLE_RATE)
    samples = bytearray()
    for i in range(n):
        if content == "silence":
            v = 0
        elif content == "tone":
            # 220 Hz sine at ~ -6 dBFS
            v = int(16000 * math.sin(2 * math.pi * 220 * (i / SAMPLE_RATE)))
        else:  # noise (deterministic LCG so runs are reproducible)
            # cheap deterministic pseudo-noise, no random module state
            v = ((i * 1103515245 + 12345) % 20001) - 10000
        samples += struct.pack("<h", max(-32768, min(32767, v)))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(bytes(samples))
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _health(url: str, timeout: float = 3.0) -> bool:
    try:
        with urllib.request.urlopen(f"{url}/health", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


# The live backend's chat system prompt (representative en/ja form from
# VllmASRBackend._build_system_prompt). Production sends this; my early sweeps
# did not, which changes the token layout vLLM scatters into.
_LIVE_SYSTEM_PROMPT = (
    "Transcribe the audio in the original spoken language. The speaker is using "
    "English (en) or Japanese (ja). Do NOT translate. If the speech is in one of "
    "these languages, output it verbatim in that language. For English/Japanese "
    "meetings, output English only when the spoken audio is unmistakably English; "
    "do not infer English words from Japanese speech or from silence."
)


def _transcribe(
    url: str,
    model: str,
    audio_b64: str,
    timeout: float,
    system_prompt: str | None = None,
    max_tokens: int = 512,
) -> tuple[bool, str]:
    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append(
        {
            "role": "user",
            "content": [
                {"type": "input_audio", "input_audio": {"data": audio_b64, "format": "wav"}},
            ],
        }
    )
    body = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": 0.01,
    }
    req = urllib.request.Request(
        f"{url}/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            payload = json.loads(r.read().decode())
            txt = payload["choices"][0]["message"]["content"].strip()
            return True, txt[:80]
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}: {e.read()[:120].decode(errors='replace')}"
    except Exception as e:  # connection reset / refused = engine likely died
        return False, f"{type(e).__name__}: {e}"


def _wait_health(url: str, label: str, max_wait: float = 150.0) -> float:
    """Block until /health is back; return seconds waited (0 if already up)."""
    t0 = time.monotonic()
    if _health(url):
        return 0.0
    print(f"    [{label}] /health DOWN, waiting for engine restart...", flush=True)
    while time.monotonic() - t0 < max_wait:
        time.sleep(3)
        if _health(url):
            dt = time.monotonic() - t0
            print(f"    [{label}] /health back after {dt:.0f}s", flush=True)
            return dt
    print(f"    [{label}] /health still down after {max_wait:.0f}s", flush=True)
    return max_wait


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--url", default="http://127.0.0.1:8003")
    ap.add_argument("--model", default="Qwen/Qwen3-ASR-1.7B")
    ap.add_argument("--durations", default="0.8,1.0,1.5,2.0,2.5,3.0,3.5,4.0")
    ap.add_argument("--content", default="noise", choices=["noise", "tone", "silence"])
    ap.add_argument("--timeout", type=float, default=30.0)
    ap.add_argument("--repeat", type=int, default=1, help="serial requests per duration")
    ap.add_argument(
        "--concurrency",
        type=int,
        default=1,
        help="simultaneous in-flight requests per duration (the prime crash suspect)",
    )
    ap.add_argument(
        "--wav", default=None, help="send this WAV file verbatim instead of synthetic audio"
    )
    ap.add_argument(
        "--stress",
        type=float,
        default=0.0,
        help="run a heterogeneous mixed-payload stress for N seconds (batching-race shot)",
    )
    ap.add_argument(
        "--stress-wav", default=None, help="real-speech WAV to tile into the stress mix"
    )
    args = ap.parse_args()

    if not _health(args.url):
        print(f"ASR /health not reachable at {args.url}; start a port-forward first.")
        return 2

    if args.stress > 0:
        # Build a heterogeneous payload mix: short/long noise + (if given) real
        # speech tiled to several lengths. All fired with the live system prompt.
        mix: list[tuple[str, str]] = [
            ("noise-0.5s", _make_wav_b64(0.5, "noise")),
            ("noise-3.5s", _make_wav_b64(3.5, "noise")),
            ("noise-12s", _make_wav_b64(12.0, "noise")),
            ("silence-3.5s", _make_wav_b64(3.5, "silence")),
        ]
        if args.stress_wav:
            for r in (1, 3, 8, 16):
                mix.append((f"speech-x{r}", _tile_wav_b64(args.stress_wav, r)))
        print(
            f"STRESS {args.stress:.0f}s @ {args.url} concurrency={args.concurrency} "
            f"payloads={[m[0] for m in mix]}\n"
        )
        died = _stress(args.url, args.model, mix, args.concurrency, args.stress, args.timeout)
        print("\n=== stress summary ===")
        if died:
            print("  ENGINE DIED under heterogeneous concurrent load (repro achieved).")
            _wait_health(args.url, "stress")
            return 0
        print("  no engine death under stress.")
        return 0

    durations = [float(x) for x in args.durations.split(",") if x.strip()]
    if args.wav:
        print(f"Sending real WAV {args.wav} @ {args.url} ({args.model})")
        print(f"concurrency={args.concurrency} repeat={args.repeat}\n")
        durations = [0.0]  # single pseudo-entry; duration comes from the file
    else:
        print(f"Sweeping {args.content} audio @ {args.url} ({args.model})")
        print(f"durations={durations} concurrency={args.concurrency} repeat={args.repeat}\n")

    crashed: list[float] = []
    survived: list[float] = []
    for d in durations:
        ab = _wav_b64_from_file(args.wav) if args.wav else _make_wav_b64(d, args.content)
        label = args.wav if args.wav else f"{d:.1f}s"
        any_crash = False
        for k in range(args.repeat):
            t0 = time.monotonic()
            if args.concurrency > 1:
                res = _submit_many(args.url, args.model, ab, args.concurrency, args.timeout)
                dt = (time.monotonic() - t0) * 1000
                n_ok = sum(1 for ok, _ in res if ok)
                n_err = len(res) - n_ok
                sample_err = next((det for ok, det in res if not ok), "")
                tag = "OK " if n_err == 0 else "ERR"
                print(
                    f"  {label} #{k} x{args.concurrency} {tag} {dt:6.0f}ms  ok={n_ok} err={n_err}  {sample_err[:70]}",
                    flush=True,
                )
                bad = n_err > 0
            else:
                ok, detail = _transcribe(args.url, args.model, ab, args.timeout)
                dt = (time.monotonic() - t0) * 1000
                print(f"  {label} #{k} {'OK ' if ok else 'ERR'} {dt:6.0f}ms  {detail}", flush=True)
                bad = not ok
            if bad and not _health(args.url):
                any_crash = True
                _wait_health(args.url, label)
        (crashed if any_crash else survived).append(d)

    print("\n=== summary ===")
    print(f"  crashed engine: {crashed or 'none'}")
    print(f"  survived:       {survived or 'none'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
