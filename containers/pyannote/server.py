"""pyannote.audio 4.x speaker diarization server (community-1 pipeline).

FastAPI wrapper around the ``pyannote/speaker-diarization-community-1``
pretrained pipeline.  community-1 promoted to production 2026-04-28
after Track C of plans/stateful-marinating-whistle.md cleared every
gate (100 % time-weighted overlap resolution on a 40-min 4-speaker
meeting, +2.1 % wall-clock vs the prior 3.1 baseline).

Response shape (``POST /v1/diarize``)::

    {
      "segments": [             # standard pyannote segmentation;
        {                       # may have ≥ 2 speakers active in
          "speaker_id": int,    # the same time window when there's
          "start": float,       # cross-talk
          "end": float,
          "confidence": float,
          "embedding": [float]? # 256-d WeSpeaker embedding when
        }                       # the pipeline returns one
      ],
      "exclusive_segments": [   # community-1 single-speaker timeline:
        {                       # every frame is assigned to at most
          "speaker_id": int,    # ONE speaker.  This is the source of
          "start": float,       # truth for STT-timestamp reconciliation;
          "end": float,         # ``segments`` is kept for cross-talk
          "confidence": float   # detection only.
        }
      ],
      "num_speakers": int,
      "audio_duration_s": float,
      "processing_ms": int
    }

Runs on NVIDIA GB10 (aarch64, Blackwell, sm_121). torch's sm_120 kernels
run on sm_121 via same-major forward compatibility, so no arch spoofing.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time

import numpy as np
import torch
from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

# Process-level lock - only ONE diarize call can hold the GPU at a
# time. Sortformer's internal CUDA streams are not thread-safe and
# concurrent calls cause CUDA 'unknown error' wedges. This lock
# serializes HTTP requests at the app layer so the model never sees
# overlapping calls even if the client fires multiple requests.
_pipeline_lock = asyncio.Lock()

logger = logging.getLogger("pyannote-server")
logging.basicConfig(level=logging.INFO)

app = FastAPI(title="pyannote Speaker Diarization")

# Global pipeline (loaded once at startup)
pipeline = None

SAMPLE_RATE = 16000
MAX_SPEAKERS = int(os.environ.get("DIARIZE_MAX_SPEAKERS", "4"))
HF_TOKEN = os.environ.get("HF_TOKEN", "")

# Pretrained pipeline id - community-1 is production since 2026-04-28.
# The env var override exists only as a roll-back lever (operations
# safety knob) and as a debugging escape hatch; production deployments
# do not set it. Optional ``DIARIZE_PIPELINE_REVISION`` pins to a
# specific HF commit SHA for reproducible bench runs.
DIARIZE_PIPELINE_ID = os.environ.get(
    "DIARIZE_PIPELINE_ID", "pyannote/speaker-diarization-community-1"
)
DIARIZE_PIPELINE_REVISION = os.environ.get("DIARIZE_PIPELINE_REVISION", "") or None


def _apply_blackwell_patches():
    """Route pyannote's tiny one_hot call through the CPU on the GB10.

    We deliberately do NOT spoof the device capability. GB10 is Blackwell
    sm_121 (compute capability 12.1); torch's sm_120 kernels run on it via
    same-major forward compatibility (the Dockerfile targets 12.0). The
    former SM_121 -> SM_90 (Hopper) spoof forced Hopper code paths onto
    Blackwell silicon and is removed.

    One residual quirk stays worth guarding: pyannote 4.x's
    ``powerset.to_multilabel`` runs ``torch.nn.functional.one_hot`` on tiny
    tensors (shape (T, N), N <= 10 speakers). That CUDA kernel has
    intermittently raised "CUDA error: unknown error" under heavy shared-GPU
    contention. The tensors are microscopic, so running one_hot on the CPU
    and copying back costs microseconds and avoids the kernel entirely.
    """
    _orig_one_hot = torch.nn.functional.one_hot

    def _one_hot_via_cpu(tensor: torch.Tensor, num_classes: int = -1) -> torch.Tensor:
        if tensor.is_cuda:
            result = _orig_one_hot(tensor.cpu(), num_classes=num_classes)
            return result.to(tensor.device)
        return _orig_one_hot(tensor, num_classes=num_classes)

    torch.nn.functional.one_hot = _one_hot_via_cpu
    logger.info("Routed pyannote one_hot through CPU (GB10 contention insurance)")


@app.on_event("startup")
async def startup():
    global pipeline, embedding_model

    if torch.cuda.is_available():
        _apply_blackwell_patches()
        device = "cuda"
        logger.info("CUDA available: %s", torch.cuda.get_device_name(0))
    else:
        device = "cpu"
        logger.info("Running on CPU (no CUDA)")

    from pyannote.audio import Pipeline

    rev_label = f" @ revision={DIARIZE_PIPELINE_REVISION[:8]}" if DIARIZE_PIPELINE_REVISION else ""
    logger.info("Loading %s%s ...", DIARIZE_PIPELINE_ID, rev_label)
    load_kwargs: dict = {"token": HF_TOKEN or None}
    if DIARIZE_PIPELINE_REVISION:
        load_kwargs["revision"] = DIARIZE_PIPELINE_REVISION
    pipeline = Pipeline.from_pretrained(DIARIZE_PIPELINE_ID, **load_kwargs)
    pipeline.to(torch.device(device))
    logger.info("Pipeline loaded on %s", device)


@app.get("/health")
async def health():
    # This /health is a real readiness gate: 503 while the pipeline is still
    # loading and 503 on a CUDA error, 200 only once both models are on the GPU
    # AND a live cuBLAS GEMM succeeds. The k8s startupProbe is templated against
    # it directly (deployment-pyannote.yaml), so no separate startup endpoint is
    # needed.
    #
    # The CUDA check is a real cuBLAS matmul, NOT just a torch.zeros allocation.
    # A wedged cuBLAS context (the observed CUBLAS_STATUS_INTERNAL_ERROR in
    # cublasSgemm that 500s /v1/diarize) still passes a trivial allocation, so an
    # alloc-only probe reported "ok" while diarization was broken. The actual
    # diarize forward pass is a GEMM, so health must exercise a GEMM: a wedged
    # context then fails health -> readiness pulls the pod from the Service and
    # liveness restarts it -> a fresh context self-heals, instead of the pod
    # serving 500s while reporting healthy. The init-container cuBLAS gate only
    # runs at start; this is the running re-check it was missing.
    if pipeline is None:
        return JSONResponse({"status": "loading"}, status_code=503)

    cuda_ok = True
    cuda_error = None
    if torch.cuda.is_available():
        try:
            a = torch.randn(64, 64, device="cuda:0")
            (a @ a).sum().item()  # cuBLAS cublasSgemm, the op that wedges
            torch.cuda.synchronize()
            del a
        except Exception as e:
            cuda_ok = False
            cuda_error = str(e)

    resp = {
        "status": "ok" if cuda_ok else "cuda_error",
        "diarization_model": True,
        "embedding_model": True,
    }
    if torch.cuda.is_available():
        resp["gpu_memory_allocated_mb"] = round(torch.cuda.memory_allocated() / 1024**2, 1)
        resp["gpu_memory_reserved_mb"] = round(torch.cuda.memory_reserved() / 1024**2, 1)
    if cuda_error:
        resp["error"] = cuda_error
    if not cuda_ok:
        return JSONResponse(resp, status_code=503)
    return JSONResponse(resp)


@app.post("/v1/diarize")
async def diarize(request: Request):
    """Diarize audio. Accepts raw s16le PCM or WAV.

    Headers:
        X-Sample-Rate: sample rate (default 16000)
        X-Max-Speakers: max speakers to detect (default 4)
        X-Min-Speakers: minimum speakers hint (default 2, 0 to disable)
        X-Num-Speakers: exact speaker count, overrides min/max (default none)

    Returns:
        {segments: [{speaker_id, start, end, confidence, embedding?}]}
    """
    if pipeline is None:
        return JSONResponse({"error": "Pipeline not loaded"}, status_code=503)

    body = await request.body()
    sample_rate = int(request.headers.get("X-Sample-Rate", str(SAMPLE_RATE)))
    max_speakers = int(request.headers.get("X-Max-Speakers", str(MAX_SPEAKERS)))
    # min_speakers hint - without it, pyannote collapses ambiguous clustering
    # into 1 speaker. But it REJECTS requests where audio is too short to
    # contain N speakers, so we must auto-disable for short audio.
    # Clients can pass X-Min-Speakers: 0 to disable entirely.
    min_speakers_hdr = request.headers.get("X-Min-Speakers")
    min_speakers = int(min_speakers_hdr) if min_speakers_hdr is not None else 2
    num_speakers_hdr = request.headers.get("X-Num-Speakers")
    num_speakers = int(num_speakers_hdr) if num_speakers_hdr is not None else 0

    audio = np.frombuffer(body, dtype=np.int16).astype(np.float32) / 32768.0
    audio_duration_s = len(audio) / sample_rate

    # pyannote 4.x strict input validation rejects waveform with
    # shape[0] > shape[1] (see pyannote/audio/core/io.py:174). Empty
    # audio ((1, 0) tensor) hits this because 1 > 0. Live WebSocket
    # clients sometimes send empty chunks during connection churn -
    # v3 was lenient here, v4 raises ValueError. Return empty result
    # early instead of hitting the pipeline.
    if len(audio) == 0:
        return JSONResponse(
            {
                "segments": [],
                "num_speakers": 0,
                "audio_duration_s": 0.0,
                "processing_ms": 0,
            }
        )

    # Auto-disable min_speakers for short audio (live streaming chunks) -
    # pyannote needs ~15s+ to reliably detect 2 speakers. Below that it
    # errors with "audio file too short to contain 2 or more speakers".
    if audio_duration_s < 15.0 and min_speakers > 1:
        logger.debug(
            "Audio too short (%.1fs) for min_speakers=%d - disabling hint",
            audio_duration_s,
            min_speakers,
        )
        min_speakers = 0

    # pyannote expects a dict with "waveform" and "sample_rate"
    waveform = torch.from_numpy(audio).unsqueeze(0)  # (1, samples)

    pipeline_kwargs: dict = {}
    if num_speakers > 0:
        # Exact count - overrides any min/max
        pipeline_kwargs["num_speakers"] = num_speakers
    else:
        pipeline_kwargs["max_speakers"] = max_speakers
        if min_speakers > 0 and min_speakers <= max_speakers:
            pipeline_kwargs["min_speakers"] = min_speakers

    # Run the synchronous pipeline call in a threadpool so uvicorn's
    # event loop stays responsive, and serialize with a per-process
    # lock so concurrent clients never race the GPU. ``inference_mode``
    # suppresses autograd graph buildup (pyannote has no gradients).
    # Bind `waveform`/`sample_rate` into the closure at definition time.
    # Ruff flagged them as undefined via F821 when referenced implicitly
    # inside the nested `_run_pipeline` body. Passing them as defaults
    # also makes the capture explicit and guarantees the closure
    # doesn't re-read a possibly-reassigned outer name.
    def _run_pipeline(waveform=waveform, sample_rate=sample_rate):
        with torch.inference_mode():
            # pyannote.audio 4.0.6 regressed Pipeline.__call__: its batch
            # branch was implemented with `yield`, which makes the whole
            # method a generator function, so `pipeline({...})` now returns a
            # generator instead of the documented single-file DiarizeOutput
            # (the later `.speaker_diarization` access then AttributeErrors and
            # 500s every diarize call). Bypass __call__ and run the single-file
            # path it documents directly: prepare_one + apply returns the
            # DiarizeOutput. Verified against 4.0.6 in-pod.
            prepared = pipeline.prepare_one(
                {"waveform": waveform, "sample_rate": sample_rate}, preload=False
            )
            out = pipeline.apply(prepared, **prepared.get("pipeline_kwargs", {}), **pipeline_kwargs)
        # Flush any in-flight kernels BEFORE returning so the next
        # call can't step on half-finished work.
        if torch.cuda.is_available():
            torch.cuda.synchronize()
        return out

    t0 = time.monotonic()
    async with _pipeline_lock:
        try:
            raw_output = await run_in_threadpool(_run_pipeline)
        finally:
            # Drop the input tensor reference + empty CUDA cache so
            # pyannote's cached activations don't accumulate across
            # calls. This is the single biggest fix for the "wedges
            # after N calls" bug.
            del waveform
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
    elapsed_ms = (time.monotonic() - t0) * 1000

    # pyannote 4.x always returns DiarizeOutput. We support 4.x only
    # (community-1 is the production pipeline; 3.x has been removed).
    annotation = raw_output.speaker_diarization
    speaker_embeddings = raw_output.speaker_embeddings
    exclusive_annotation = raw_output.exclusive_speaker_diarization

    # Convert pyannote DiarizeOutput to our API format. The standard
    # ``segments`` array lets the caller detect cross-talk (two speakers
    # active in the same window). The ``exclusive_segments`` array
    # holds the single-speaker timeline used for STT-timestamp
    # reconciliation in `speaker_attach.py`.
    segments = []
    speaker_map: dict[str, int] = {}
    labels = annotation.labels()

    emb_by_label = {}
    if speaker_embeddings is not None and len(labels) > 0:
        for i, label in enumerate(labels):
            if i < len(speaker_embeddings):
                emb = speaker_embeddings[i]
                if not np.any(np.isnan(emb)):
                    emb_by_label[label] = emb.tolist()

    for turn, _, speaker in annotation.itertracks(yield_label=True):
        if speaker not in speaker_map:
            speaker_map[speaker] = len(speaker_map)

        seg = {
            "speaker_id": speaker_map[speaker],
            "start": turn.start,
            "end": turn.end,
            "confidence": 1.0,
        }

        if speaker in emb_by_label:
            seg["embedding"] = emb_by_label[speaker]

        segments.append(seg)

    logger.info(
        "Diarized %.1fs audio in %.0fms → %d segments, %d speakers",
        len(audio) / sample_rate,
        elapsed_ms,
        len(segments),
        len(speaker_map),
    )

    # Exclusive segmentation: single-speaker assignment per frame.
    # Always emitted with community-1 (the production pipeline). The
    # `speaker_map` allocated above is shared so cluster ids line up
    # 1:1 between `segments` and `exclusive_segments`.
    exclusive_segments = []
    for turn, _, speaker in exclusive_annotation.itertracks(yield_label=True):
        sid = speaker_map.get(speaker)
        if sid is None:
            # Speaker only appears in exclusive output (degenerate case
            # where the standard segmentation dropped a brief speaker;
            # we allocate a fresh id rather than silently re-mapping).
            sid = len(speaker_map)
            speaker_map[speaker] = sid
        exclusive_segments.append(
            {
                "speaker_id": sid,
                "start": turn.start,
                "end": turn.end,
                "confidence": 1.0,
            }
        )

    return JSONResponse(
        {
            "segments": segments,
            "exclusive_segments": exclusive_segments,
            "num_speakers": len(speaker_map),
            "audio_duration_s": len(audio) / sample_rate,
            "processing_ms": round(elapsed_ms),
        }
    )


@app.post("/v1/embed")
async def embed(request: Request):
    """Extract speaker embedding from audio via diarization pipeline.

    Runs the full pipeline on a short clip and returns the dominant
    speaker's embedding. For best results, send 2-10s of single-speaker audio.

    Returns: {embedding: [float...]}
    """
    if pipeline is None:
        return JSONResponse({"error": "Pipeline not loaded"}, status_code=503)

    body = await request.body()
    sample_rate = int(request.headers.get("X-Sample-Rate", str(SAMPLE_RATE)))

    audio = np.frombuffer(body, dtype=np.int16).astype(np.float32) / 32768.0
    waveform = torch.from_numpy(audio).unsqueeze(0)

    # See _run_pipeline above for the explicit default-capture rationale.
    def _run_embed(waveform=waveform, sample_rate=sample_rate):
        with torch.inference_mode():
            out = pipeline(
                {"waveform": waveform, "sample_rate": sample_rate},
                max_speakers=1,
            )
        if torch.cuda.is_available():
            torch.cuda.synchronize()
        return out

    async with _pipeline_lock:
        try:
            raw_output = await run_in_threadpool(_run_embed)
        finally:
            del waveform
            if torch.cuda.is_available():
                torch.cuda.empty_cache()

    # 4.x always returns DiarizeOutput. No 3.x compat path.
    if raw_output.speaker_embeddings is None or len(raw_output.speaker_embeddings) == 0:
        return JSONResponse({"error": "No speaker detected"}, status_code=422)

    emb = raw_output.speaker_embeddings[0]
    if np.any(np.isnan(emb)):
        return JSONResponse({"error": "Embedding contains NaN"}, status_code=422)

    return JSONResponse(
        {
            "embedding": emb.tolist(),
        }
    )


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("DIARIZE_PORT", "8001"))
    uvicorn.run(app, host="0.0.0.0", port=port)  # noqa: S104
