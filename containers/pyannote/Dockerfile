# pyannote speaker diarization container for NVIDIA GB10 (aarch64, Blackwell)
#
# pyannote.audio 4.x. GB10 is Blackwell sm_121 (compute capability 12.1);
# torch's sm_120 kernels run on it via same-major forward compatibility, so
# the server applies no arch spoof and we build for 12.0 (see below).
#
# The NGC base only seeds the OS + CUDA runtime: pyannote pulls the latest
# torch (currently 2.12.x+cu130) transitively, which is what actually runs.
# We then pin cuDNN forward to a build carrying the sm_121 illegal-memory-
# access fix (cuDNN 9.23.1+). Host driver 580.159.03 supports the CUDA 13
# runtime.
#
# Build:
# docker build -t pyannote-diarize:latest containers/pyannote/
#
# Run:
# docker run -d --gpus all --network host --name scribe-diarization \
# -e HF_TOKEN=$HF_TOKEN \
# -e DIARIZE_MAX_SPEAKERS=4 \
# -v /data/huggingface:/root/.cache/huggingface \
# pyannote-diarize:latest

FROM nvcr.io/nvidia/pytorch:25.01-py3

# pyannote 4.x dropped sox/soundfile audio backends; only ffmpeg/torchcodec
# work. NGC PyTorch 25.01 may not ship ffmpeg by default.
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

# A throttled uplink (the GB10 builds over WiFi STA) times out on the multi-GB
# CUDA wheel pulls with pip's default 15s socket timeout, so give every pip step
# a long read timeout + retries. The build is otherwise network-fragile.
ENV PIP_DEFAULT_TIMEOUT=300
ENV PIP_RETRIES=10

# Fix torchvision circular import (NVIDIA PyTorch 25.01 issue)
RUN pip install --no-cache-dir --force-reinstall torchvision

# Install pyannote.audio 4.x and server dependencies. pyannote 4.x pulls
# transformers as a transitive dep; we don't upper-bound it here because
# pyannote 4 is transformers-v5-compatible upstream.
RUN pip install --no-cache-dir \
    'pyannote.audio==4.0.6' \
    'fastapi==0.135.3' \
    'uvicorn==0.44.0' \
    'soundfile==0.13.1'

# GB10 is Blackwell sm_121. Build/JIT for 12.0, NOT 12.1: torch ships sm_120
# SASS (runs on sm_121 via same-major forward compat) and compute_120 PTX JITs
# to sm_121, while the arch whitelists in flash-attn/CUTLASS/etc. accept 12.0.
# This is NVIDIA's guidance for GB10; do not set 12.1.
ENV TORCH_CUDA_ARCH_LIST="12.0"

# pyannote's torch bundles cuDNN 9.20.0. cuDNN 9.23.1 fixed illegal-memory-
# access and matmul-correctness bugs on sm_120/sm_121 (the Xid 31 MMU fault the
# segmentation LSTM hit under GPU contention), so pin the runtime cuDNN forward
# to the latest 9.23.2.x. torch dlopens the pip-installed nvidia-cudnn-cu13
# libs, so replacing that package bumps the cuDNN that torch loads.
RUN pip install --no-cache-dir --force-reinstall --no-deps 'nvidia-cudnn-cu13==9.23.2.1'

COPY server.py /app/server.py

ENV DIARIZE_PORT=8001
ENV DIARIZE_MAX_SPEAKERS=4

EXPOSE 8001

CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8001"]
