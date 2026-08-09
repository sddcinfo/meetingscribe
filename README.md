# Meeting Scribe

> **Disclaimer: unofficial and unsupported.** Provided for testing and
> evaluation only, on an "AS IS" basis, with no warranty and no support. Not
> affiliated with or endorsed by Dell. See [DISCLAIMER.md](DISCLAIMER.md).

Real-time multilingual meeting transcription running on the Dell Pro Max with GB10. Transcribes and translates live speech between any pair of 20 supported languages (10 of them TTS-capable for synthesized interpretation audio), identifies speakers via diarization, streams the interpretation audio track to guests over a local WiFi hotspot, and records the full meeting.

Live demo + technical details: <https://sddcinfo.github.io/meetingscribe/>

## Model Stack

All models run locally on a single GB10 node (aarch64 Linux, 128 GB unified memory, CUDA 13.0) - no cloud dependency:

| Component | Model | Backend | Default port |
|-----------|-------|---------|------|
| ASR | Qwen3-ASR-1.7B | vLLM | 8003 |
| Translation | Qwen3.6-35B-A3B-FP8 | vLLM | 8010 |
| TTS (interpretation audio) | Qwen3-TTS-12Hz-0.6B-Base | faster-qwen3-tts | 8002 |
| Diarization | pyannote.audio 4.0.4 (`speaker-diarization-community-1`) | Custom container | 8001 |

The 35B FP8 translation model is the heaviest component (≈35 GB VRAM when loaded + KV cache). Combined footprint runs ≈43 GB, well inside the GB10's 128 GB unified pool. The translate vLLM endpoint is also the primary sharing point if you run [autosre](https://github.com/sddcinfo/autosre) on the same box - both point at `:8010`.

Operational details for the live ASR -> translate -> TTS path, including the
GB10 TTS runtime choice and saved-meeting regression gates, are documented in
[`docs/gb10-live-stack.md`](docs/gb10-live-stack.md).

## Features

- **Multi-language ASR** - Qwen3-ASR with 52-language support + auto-detection. Per-language quality verified on 19 of the 20 (most languages clear ≤5% p50 normalized error on Fleurs). Malay (`ms`) is best-effort: Fleurs has no Malay split, so we score Indonesian (`id`) as a proxy.
- **Configurable language pairs** - Any pair from **20 supported languages**. 10 of those are TTS-capable (English, Chinese, Japanese, Korean, French, German, Spanish, Italian, Portuguese, Russian) and enable the interpretation-audio feature end-to-end. The other 10 (Dutch, Arabic, Thai, Vietnamese, Indonesian, Malay, Hindi, Turkish, Polish, Ukrainian) work for ASR + translate only - no synthesized interpretation audio. Default pair is `en,ja`; set `SCRIBE_LANGUAGE_PAIR` to change.
- **Interpretation audio** - For TTS-capable language pairs only. Near-real-time translated audio track, per-client language preference, streamed to hotspot guests over a dedicated WebSocket.
- **GB10 audio routing** - Server-side mic capture and local playback routing for the Poly room device plus private admin/headset TTS. The same controls are available before a meeting on the setup page, during a meeting in the admin controls, and from `meeting-scribe audio`.
- **Speaker diarization** - pyannote-based speaker identification with optional voice enrollment
- **1:1 conversation mode** - Full-screen split for 2-person bilingual conversations
- **Metrics dashboard** - Split-view real-time performance stats (memory, ASR, translation latency)
- **Bilingual transcript view** - Every utterance shown in its original language side-by-side with the translation
- **Slide translation** - Upload a PPTX; the deck is translated slide-by-slide and rendered progressively during the meeting (adaptive batching + concurrent LibreOffice renders for fast first-paint)
- **Audio recording** - Time-aligned PCM with segment-level playback and a podcast-style player
- **Room setup** - Drag-and-drop table/seat editor with 8 presets
- **Meeting history** - Browse and replay past meetings with full transcript and audio
- **WiFi hotspot** - QR code for guest device access with captive portal breakout
- **Multi-browser sync** - Late-joining clients receive a journal replay
- **Zero build step** - Static HTML/CSS/JS, instant refresh during development

## Prerequisites

A "fresh GB10" for this README means:

- **Dell Pro Max with GB10** running aarch64 Linux. `nvidia-smi` must work - driver ≥ 580 + CUDA 13.
- **No container runtime to pre-install.** Bootstrap stands up a single-node k3s cluster and loads the model images into it.
- **A HuggingFace token** with the two pyannote gated models below accepted in a browser. Bootstrap prompts for it (or pre-set `HF_TOKEN` for unattended installs).
- **`sudo` access** for the invoking user. Bootstrap runs as root and configures everything else (apt packages, capability grants, scoped passwordless sudo for the service, systemd units, wifi radio, regdomain).

### HuggingFace gated models

Only the two pyannote models require a one-time browser click-through.
Open each URL once, click *Agree and access*:

- <https://huggingface.co/pyannote/speaker-diarization-community-1> - diarization (required; bootstrap aborts if it is not accepted)
- <https://huggingface.co/pyannote/segmentation-3.0> - diarization dependency

The three Qwen models (`Qwen/Qwen3-ASR-1.7B`,
`Qwen/Qwen3-TTS-12Hz-0.6B-Base`, and `Qwen/Qwen3.6-35B-A3B-FP8`) are
Apache-2.0 open-weight models - they download with the same HF token
but need no per-model acceptance.

Then create a token at <https://huggingface.co/settings/tokens> with *Read* scope.

### First-run timing

Plan **~30-50 minutes** of disk I/O on first install: ~24 GB for
the `vllm/vllm-openai` base image, ~90 GB of HF model weights
(ASR + TTS + diarization + the autosre-managed Qwen3.6-35B-A3B-FP8
translate model - `meeting-scribe gb10 pull-models` defaults to
`--include-shared` so the install is fully self-contained), plus
container build layers and editable-install layers. Subsequent
runs are idempotent and re-use everything cached.

## Quick Start

One downloadable command on a fresh GB10:

```bash
curl -fsSL -O https://raw.githubusercontent.com/sddcinfo/meetingscribe/main/install.sh
sudo HF_TOKEN=hf_xxx bash install.sh
```

`install.sh` clones this repo into `/data/repos/meetingscribe` and hands off to
`bootstrap.sh`. If you already have the repo checked out, run bootstrap directly:

```bash
git clone https://github.com/sddcinfo/meetingscribe.git
cd meetingscribe && sudo ./bootstrap.sh
```

That's the wipe-and-reinstall flow. Bootstrap exits non-zero if any
post-install validation phase fails - there is no "partial install"
state where the customer has to chase down what went wrong.

What `sudo ./bootstrap.sh` does, in order:

1. **Platform gate** - aarch64 Linux + `nvidia-smi` available.
2. **Locale prompts** - country code (wifi regdomain), timezone,
   default language pair. Defaults are auto-detected from the
   system; press Enter to accept or type to override. Pass
   `--yes` (or set `MEETING_SCRIBE_YES=1`) to accept defaults
   for unattended installs.
3. **OS packages** - `apt install` ffmpeg, libportaudio, rfkill, iw, etc.
4. **WiFi radio** - `rfkill unblock wifi` + `nmcli radio wifi on`
   (two independent kill switches). Persists the regdomain so
   subsequent reboots keep the right country code.
5. **Scoped sudoers** - installs `/etc/sudoers.d/meeting-scribe`
   granting passwordless sudo *only* on `nmcli`, `iw`, `rfkill`,
   `iptables`, `ip6tables`, `setcap`. Validated with `visudo -c`
   before being moved into place.
6. **Python toolchain + venv** - runs as the invoking user via
   `sudo -u $SUDO_USER` so file ownership is correct. mise pins
   Python 3.14, creates `.venv`, editable-installs meeting-scribe.
7. **Sister-clone autosre** - clones into `../autosre`, sets up
   its venv, installs the autosre user systemd unit so the
   translate vLLM autostarts on boot.
8. **App-layer config** - `meeting-scribe setup` runs (HF token
   prompt if not in env, TLS cert generation, port-80
   `cap_net_bind_service`).
9. **HF model pre-pull** - downloads ~80 GB of model weights to
   `/data/huggingface` so containers boot offline.
10. **Container builds** - pyannote-diarize, qwen3-tts, vllm-asr.
11. **Backend deploy** - `meeting-scribe k3s deploy` brings the model
    pods (ASR, diarization, TTS) to healthy in the k3s cluster.
12. **systemd units** - installs `meeting-scribe.service` as a
    user unit, runs `loginctl enable-linger` so it autostarts at
    boot before any console login.
13. **Server start + acceptance gate** - starts
    `meeting-scribe.service` and runs `meeting-scribe validate
    --customer-flow` (see [Verify](#verify) below). Bootstrap
    exits with the validator's return code.

The only manual step left after bootstrap returns is **`autosre
start --no-scribe`** to cold-load the 35 B FP8 translate model (3-7
minutes). Or just reboot - the autosre unit is enabled, so systemd
brings it up automatically on next boot.

### Verify

The acceptance gate runs at the end of bootstrap. Re-run it any
time on the device:

```bash
meeting-scribe validate --customer-flow
```

Seven phases, each guarding a specific failure mode that has bitten
us in production:

| Phase | What it checks |
|-------|----------------|
| `systemd_unit` | `meeting-scribe.service` is `active` under the user manager |
| `wifi_radio` | rfkill clear AND `nmcli radio wifi=enabled` (both kill switches) |
| `sudoers_d` | `/etc/sudoers.d/meeting-scribe` is installed |
| `multipart_dep` | `python_multipart` importable (PPTX upload depends on it) |
| `status_latency` | 3 back-to-back `GET /api/status`, p95 < 500ms |
| `slides_upload` | Real multipart POST of `tests/fixtures/test_slides.pptx`; fails only on the python-multipart assertion |
| `meeting_qr` | Starts a temp meeting, polls `/api/meeting/wifi` for up to 60s, asserts SSID + password + QR SVG come back, cancels the meeting |

`VALIDATE GREEN` = customer-ready. Any `FAIL` exits non-zero with
a remediation hint. `meeting-scribe validate --quick` is the older
backend-liveness sweep and is still available for quick diagnostic
sweeps that don't need to start a meeting.

### Unattended installs (CI / re-imaging)

```bash
HF_TOKEN=hf_xxx MEETING_SCRIBE_YES=1 sudo -E ./bootstrap.sh
```

`-E` preserves `HF_TOKEN` through the `sudo` boundary; `MEETING_SCRIBE_YES=1`
accepts every prompt with its auto-detected default. Bootstrap still exits
non-zero if `validate --customer-flow` fails, so CI gets a hard signal
either way.

Manual install (for dev machines where you want to manage the pieces yourself):

```bash
git clone https://github.com/sddcinfo/meetingscribe.git
cd meetingscribe
python3 -m venv .venv
.venv/bin/pip install -e .

# Configure environment
cp .env.gb10 .env
$EDITOR .env

# Start model backends (ASR + TTS + diarization pods in k3s)
.venv/bin/meeting-scribe k3s deploy

# Start the translate vLLM separately. Two options:
# (a) with the autosre helper (recommended):
# autosre start # https://github.com/sddcinfo/autosre
# (b) without autosre, run vLLM directly (see the vLLM docs for the
# Qwen3.6-35B-A3B-FP8 flags).

# Run the scribe server
.venv/bin/meeting-scribe start
# Web UI: https://10.42.0.1/ (cookie picks admin vs guest)
# Captive HTTP: http://10.42.0.1/ (308 → canonical HTTPS + OS probes)
```

## Customer Install Media

Build a wipe-and-reinstall USB / PXE bundle that runs the entire flow above
without any human keystrokes after the F7 boot prompt - useful for shipping
a turnkey GB10 to a customer or re-imaging a borked system. Implemented as
three `sddc` subcommands.

### One-time prerequisites (on the build machine)

```bash
sudo apt install -y xorriso whois # whois → mkpasswd
```

### Three commands end-to-end

```bash
# 1. Fetch the Dell DGX OS recovery ISO (~9.21 GB, public Akamai mirror)
sddc dgx-iso fetch \
  --service-tag <YOUR-SERVICE-TAG> \
  --url 'https://dl.dell.com/FOLDER<id>M/1/Dell_Pro_Max_with_GB10_FCM1253_<region>_DGX_OS7_A01_Recovery_Image.iso' \
  --save-mapping \
  --out ~/Downloads/dgx-os.iso
# Find the URL on dell.com/support → enter service tag → Drivers & Downloads
# → "Operating System" → DGX OS Reinstallation Image. The first run with
# --save-mapping caches it; subsequent fetches just need --service-tag.

# 2. Build the customized install ISO
sddc build-customer-iso \
  --base-iso ~/Downloads/dgx-os.iso \
  --out ./dist/meeting-scribe-customer.iso \
  --scribe-ref main
# Default: SSH disabled on the installed system. Verify success via local
# console (cat /var/log/meeting-scribe-firstboot.json). Add
# `--ssh-key ~/.ssh/id_ed25519.pub` for permanent remote access, or
# `--ephemeral-validation-key` for a one-shot key auto-removed after success.

# 3. Flash to USB (or stage dist/pxe-bundle/ on a netboot HTTP root)
sddc flash-usb /dev/sdX ./dist/meeting-scribe-customer.iso
```

Plug the USB into the customer GB10, press **F7** at the Dell logo, select
the USB. Walk away. ≤30 minutes later: `validate --customer-flow` has run
under the installer, the result is at `/var/log/meeting-scribe-firstboot.json`
on the installed disk, and the system is ready for the one remaining manual
step (`autosre start --no-scribe` with `HF_TOKEN` for the first vLLM cold-load).

### What the ISO does

1. Subiquity autoinstall partitions the disk and lays down DGX OS 7.x with
   `linux-nvidia-64k`, the operator's chosen locale/keyboard, and the
   `meetingscribe` user (force-change console password, no remote password).
2. A one-shot `meeting-scribe-firstboot.service` waits for connectivity
   (DNS + curl probe of GitHub/PyPI/Docker Hub/mise + `apt-get update`),
   clones meeting-scribe at the **commit SHA pinned at build time**,
   verifies the SHA matches, then runs `bootstrap.sh` in unattended mode
   and `validate --customer-flow` as the acceptance gate.
3. On success it writes `/var/lib/meeting-scribe/firstboot.done` and
   disables itself. Transient network failures retry up to 10× per hour
   via `Restart=on-failure`.

### Security defaults

- **No remote SSH on fresh install.** `sshd` is masked unless you opt in.
- **No vendor SSH keys baked in.** Every authorized key is explicit
  (`--ssh-key` repeatable; no auto-discovery from `~/.ssh/`).
- **Pinned-SHA supply chain.** The build resolves the requested ref to a
  commit SHA via `git ls-remote` and bakes that exact SHA into the
  firstboot script. Firstboot aborts with exit 11 if the cloned HEAD
  doesn't match - moved tags or repo takeover fail closed.
- **No blanket sudo grant during install.** Firstboot runs as root and
  uses `bootstrap.sh`'s native dual-mode (`SUDO_USER` env) to drop
  privileges. There's no temporary `/etc/sudoers.d/...` NOPASSWD entry
  that could leak on failure.
- **Apt connectivity probed by apt itself.** `apt-get update` honors
  every `Acquire::*::Proxy` setting natively - including path-prefixed
  proxies that a curl-based probe would mishandle.

### PXE bundle

`dist/pxe-bundle/` contains `customer.iso`, `vmlinuz`, `initrd`,
`user-data`, `meta-data`, `boot.cfg.snippet`, and a `README.md` documenting
how to wire it into iPXE or GRUB-via-HTTP. Same artifact either way - the
kernel/initrd boot, then mount the served ISO via `iso-scan/filename=`.

### Secure Boot

**No need to disable it.** The build preserves the Secure Boot trust chain
intact:

- shim (MS-signed `bootaa64.efi`) - byte-identical to base ISO
- grub (Canonical-signed `grubaa64.efi`) - byte-identical
- MOK Manager (`mmaa64.efi`) - byte-identical
- Kernel (Canonical-signed `/casper/vmlinuz`) - byte-identical

Ubuntu's chain validates the **binaries** (firmware → shim → grub → kernel
→ modules). `grub.cfg` and the autoinstall payload we add are plain text,
not signature-verified - so our edits don't break anything. The build
asserts byte-identity of every signed binary as a final acceptance gate
and fails loudly if any of them changed (catches future regressions where
someone accidentally swaps a signed file).

### Troubleshooting on the customer side

If the install never finishes: SSH or console in, then:

```bash
cat /var/log/meeting-scribe-firstboot.json | jq .
journalctl -u meeting-scribe-firstboot.service --no-pager
cat /var/log/meeting-scribe-firstboot.log | tail -100
```

Exit codes: `10` = connectivity exhausted retries, `11` = clone SHA mismatch
(supply-chain failure), `12` = `validate --customer-flow` did not pass,
`13` = no apt sources configured (structural). The unit is `Restart=on-failure`,
so transient connectivity failures retry up to 10× per hour automatically.

## Architecture

```
Selected audio source
  --> GB10 server-side PipeWire capture (preferred: Poly USB input)
      or browser AudioWorklet fallback
  --> FastAPI Server
        --> time-aligned PCM recording
        --> torchaudio resample to 16kHz
        --> Qwen3-ASR (vLLM, port 8003) -- real-time transcription
        --> Qwen3.6-35B-A3B-FP8 (vLLM, port 8010) -- multilingual translation + name extraction (shared)
        --> pyannote (port 8001) -- speaker diarization
        --> bounded TTS queue
        --> Qwen3-TTS (faster-qwen3-tts, port 8002) -- interpretation audio synthesis
  --> WebSocket (TranscriptEvent JSON) --> host/admin transcript view
  --> WebSocket (audio-out WAV frames) --> web listeners
  --> PipeWire local sink writers --> admin headset and/or Poly room speaker
```

The room sink is route-validated: if the Poly is selected as the in-room
speaker, the matching Poly input must also be the active server mic so device
echo cancellation can help keep room TTS out of the capture path. See
[`docs/gb10-live-stack.md`](docs/gb10-live-stack.md) for the current TTS queue,
quality-gate, and recovery policy.

## Configuration

All settings via environment variables (see `.env.gb10` for the full template):

| Variable | Default | Description |
|----------|---------|-------------|
| `SCRIBE_PROFILE` | | Set to `gb10` for production mode |
| `SCRIBE_HOST` | `127.0.0.1` | Bind address (`0.0.0.0` for network access) |
| `SCRIBE_PORT` | `443` | HTTPS listener port (production v1.0; `IP_FREEBIND` lets the bind succeed before NM brings up 10.42.0.1) |
| `SCRIBE_CAPTIVE_HTTP_PORT` | `80` | Captive HTTP sub-app port (`SCRIBE_GUEST_PORT` is the deprecated alias, kept for one release) |
| `SCRIBE_ASR_MODEL` | `Qwen/Qwen3-ASR-1.7B` | ASR model served by vLLM |
| `SCRIBE_TRANSLATE_BACKEND` | `vllm` | Translation backend |
| `SCRIBE_TRANSLATE_VLLM_URL` | `http://10.96.0.30:8010` | vLLM translation endpoint (chart-pinned ClusterIP, shared with autosre); set only to override |
| `SCRIBE_DIARIZE` | `true` | Enable pyannote speaker diarization |
| `SCRIBE_DIARIZE_URL` | `http://10.96.0.21:8001` | pyannote endpoint (chart-pinned ClusterIP); set only to override |
| `SCRIBE_TTS_VLLM_URL` | `http://10.96.0.22:8002` | TTS endpoint (faster-qwen3-tts, chart-pinned ClusterIP); set only to override |
| `TTS_BACKEND` | `faster` | TTS container runtime. Production GB10 uses `faster-qwen3-tts==0.2.6` on pinned PyTorch 2.11. |
| `TTS_MAX_AUDIO_S` | `12` | Absolute TTS output cap. Prevents runaway synthesis from producing long junk audio. |
| `TTS_MAX_AUDIO_BASE_S` / `TTS_MAX_AUDIO_PER_CHAR_S` | `1.5` / `0.22` | Dynamic phrase-length TTS cap used by the saved-meeting benchmark gate. |
| `SCRIBE_TTS_CONTAINER_CONCURRENCY` | `1` | App-side TTS concurrency. Keep at 1 on the single-replica GB10 profile. |
| `SCRIBE_TTS_QUEUE_MAXSIZE` / `SCRIBE_TTS_WORKER_COUNT` | `32` / `2` | Live TTS backlog and worker count. Kept intentionally modest so stale speech is dropped instead of building a long delayed queue. |
| `SCRIBE_LOCAL_SINK_QUEUE_MAXSIZE` / `SCRIBE_LOCAL_SINK_WRITE_TIMEOUT_S` | `64` / `2.5` | Local headset/room playback queue and PipeWire write timeout. Prevents slow USB/BT writes from looking like TTS synthesis stalls. |
| `SCRIBE_TTS_MAX_SPEECH_LAG_S` | `20` | Maximum live TTS age budget from source speech start to playback. Larger values improve completeness but make delayed room audio worse. |
| `SCRIBE_TTS_SYNTH_TIMEOUT_BASE_S` | `45` | App-side synthesis timeout budget before a request is treated as stalled. |
| `SCRIBE_TRANSLATE_QUEUE_MAXSIZE` / `SCRIBE_TRANSLATE_TIMEOUT_SECONDS` | `50` / `30` | Live translation backlog and request timeout. |
| `SCRIBE_LIVE_TRANSLATE_CONTEXT_DIRECTIONS` | `ja:en` | Language directions that receive live translation context by default. |
| `SCRIBE_SPEECH_ACTIVITY_RMS_THRESHOLD` | `0.0035` | Conservative speech activity floor for live segmentation. Keep low enough for distant or quiet room voices. |
| `SCRIBE_LIVE_DIARIZE_QUEUE_MAX` | `256` | Live diarization backlog cap. |
| `SCRIBE_AUDIO_OUT_MAX_CLIENTS` | `32` | Maximum simultaneous web TTS listeners. |
| `SCRIBE_AUDIO_FORMAT_GRACE_S` / `SCRIBE_AUDIO_FORMAT_PENDING_CAP_S` | `1.0` / `1.0` | Grace window for browser audio format negotiation before capture frames are accepted. |
| `SCRIBE_LANGUAGE_PAIR` | `en,ja` | Default meeting language pair (comma-separated ISO 639-1 codes, any pair from the 20 supported languages) |
| `SCRIBE_TRANSLATE_REALTIME_VLLM_URL` | | Optional: smaller model for live translation |
| `SCRIBE_TRANSLATE_OFFLINE_VLLM_URL` | | Optional: separate vLLM endpoint for the refinement worker. Strongly recommended if `SCRIBE_ENABLE_REFINEMENT=1` - running refinement on the same backend as live-path translation degrades live p95/p99. |
| `SCRIBE_ENABLE_REFINEMENT` | `false` | Enable the refinement worker (rolling polished transcript, trails 45 s). Off by default - see the Refinement feature note above. |
| `SCRIBE_SLIDE_RENDER_PARALLELISM` | `4` | Concurrent LibreOffice slide-render processes. Clamped to [1, 16]. Measured sweet spot on GB10 is 4. |
| `SCRIBE_NAME_EXTRACTION` | `auto` | LLM-based speaker name extraction |
| `HF_CACHE_DIR` | `/data/huggingface` | HuggingFace model cache directory |

### Backend services (k3s)

The model backends (`scribe-asr`, `scribe-diarization`, `scribe-tts`) run as
pods in the single-node k3s cluster that bootstrap stands up. The translate vLLM
endpoint on `:8010` is normally owned by autosre and shared with meeting-scribe.

```bash
# Deploy / refresh the model backends
meeting-scribe k3s deploy

# Check status
meeting-scribe gb10 status
```

## CLI

```bash
meeting-scribe start [--port 443] [--debug] [--foreground]
meeting-scribe stop
meeting-scribe restart # with smoke-test
meeting-scribe status
meeting-scribe logs [-f]
meeting-scribe health # Read backend health summary
meeting-scribe containers # Container status summary
meeting-scribe k3s deploy # Deploy model backend pods (k3s)
meeting-scribe gb10 status # Health check all backends
meeting-scribe gb10 pull-models # Download required HF models
meeting-scribe audio devices # Authenticated PipeWire device inventory
meeting-scribe audio status # Current mic/sink route + interpretation settings
meeting-scribe audio route --mic-node <node> --room-sink-node <node> --use-mic
meeting-scribe audio interpretation --enabled --admin-language en --room-language all
meeting-scribe wifi up --mode {admin,meeting} # Bring up WiFi hotspot
meeting-scribe wifi down
meeting-scribe wifi status # Live nmcli/wpa_cli state
meeting-scribe wifi wan ... # Upstream WAN (wired + WiFi STA) - replaces GL-MT3000 (docs/wifi-wan.md)
meeting-scribe validate [--quick|--full|--e2e] # End-to-end backend health + quality probes
meeting-scribe demo-smoke [--host HOST] # Real e2e gate: meeting + PPTX upload + render + translate
meeting-scribe hf-probe # Validate HF token + model EULA acceptance
meeting-scribe doctor watch-pressure # Tail /proc/pressure/memory with severity classification
meeting-scribe versions list -m <id> # List reprocess snapshots for a meeting
meeting-scribe versions diff -m <id> # Diff a snapshot against the current state
meeting-scribe precommit # Scan the working tree for sensitive data before commit
```

### Pre-flight: HuggingFace credential check

Before any 30 GB model download, validate your token and per-model
EULA acceptance - saves you a 20-minute round-trip on a 401/403:

```bash
# Interactive (reads HF_TOKEN from .env, prints the EULA URLs you may need):
meeting-scribe hf-probe

# Orchestrator/CI (token via stdin, machine-readable JSON, exit 0/64/65):
printf '%s' "$HF_TOKEN" | meeting-scribe hf-probe --read-token-from-stdin --json
```

The `setup` first-run prompt now lists every gated-model URL and
validates the token you paste before saving it to `.env`. See
plan §1 of `plans/steady-plotting-eich.md` for the full design.

### Audio routing and interpretation controls

The browser UI and CLI use the same authenticated admin APIs:

- setup page: choose the GB10 mic, admin/private TTS sink, room TTS sink, and
  interpretation language policy before starting a meeting.
- live meeting admin controls: mute/unmute room speaker, web listeners, and BT
  headset playback without opening Settings.
- Settings panel: persistent route defaults plus advanced interpretation timing.
  The pause/flush and idle/drain controls are shown in seconds in the UI, but
  stored in milliseconds for the backend.
- CLI: `meeting-scribe audio devices`, `meeting-scribe audio status`,
  `meeting-scribe audio route`, and `meeting-scribe audio interpretation`.

Admin/private TTS is intentionally a single target language, useful for a
headset on the operator's machine or a BT/USB headset on the GB10. Room TTS can
be a single target language or `all` for bidirectional room interpretation. The
CLI authenticates against the same admin cookie flow as the UI; local GB10 use
falls back to the deterministic setup password derived from the device ID, or
you can set `SCRIBE_ADMIN_PASSWORD` / `SCRIBE_ADMIN_URL`.

Run the saved-meeting regression gate before asking for live manual testing:

```bash
CI_LOCAL_PY=.venv/bin/python .venv/bin/python scripts/ci_local.py --only quality
```

### Real demo gate: `demo-smoke`

`meeting-scribe validate --quick` only checks backend liveness.
`demo-smoke` drives the actual demo path: starts a meeting, uploads
a real PPTX fixture, polls until the deck renders + translates, then
fires a live translate probe at the autosre vLLM. Target wall-time
≤30 s on warm GPU. Use this as the acceptance gate after every cold
install or post-upgrade restart:

```bash
meeting-scribe demo-smoke --host 192.168.1.100
```

## Per-Meeting Artifacts

```
meetings/{id}/
  meta.json # Meeting state + metadata
  room.json # Table + seat layout
  speakers.json # Enrolled speaker embeddings
  journal.jsonl # Append-only transcript events
  detected_speakers.json # Auto-detected speakers
  timeline.json # Segment manifest for podcast player
  summary.json # Eager-computed AI summary (refreshed on finalize)
  speaker_lanes.json # Per-speaker timeline lanes (+ _exclusive variant)
  polished.json # Refinement worker output (when SCRIBE_ENABLE_REFINEMENT=1)
  audio/
    recording.pcm # Time-aligned s16le 16kHz mono
  slides/ # Present only if a deck was uploaded
    {deck_id}/ # Source PPTX, rendered thumbnails, translated text
  versions/ # Reprocess snapshots (one subdir per run)
    {ts}__{label}/
      manifest.json # Snapshot inputs + git hash
      journal.jsonl # Snapshot of pre-reprocess artifacts
      summary.json
      timeline.json
      detected_speakers.json
```

## WiFi Hotspot

Meeting-scribe manages the WiFi AP directly - no separate `sddc-cli` dependency required. The GB10's MT7925 radio supports one AP at a time in three modes:

| Mode | SSID | Captive Portal | Admin UI over WiFi |
|------|------|---------------|--------------------|
| **off** | No AP | No | No |
| **meeting** | Rotating per session (e.g. "Dell Demo A7F3") | Yes - auto-redirect on connect | No - LAN only |
| **admin** | Fixed (configurable, default "Dell Admin") | No | Yes - `https://10.42.0.1/` |

### CLI

```bash
# Admin mode - fixed SSID, admin UI reachable over WiFi
meeting-scribe wifi up --mode admin

# Meeting mode - rotating SSID, captive portal, guest isolation
meeting-scribe wifi up --mode meeting

# Check live status (reads from nmcli/wpa_cli, not just state file)
meeting-scribe wifi status

# Tear down (persists wifi_mode=off, survives reboot)
meeting-scribe wifi down
```

### Admin And Setup Panels

The WiFi mode, admin SSID, and admin password are configurable from the admin UI settings panel at `https://10.42.0.1/` (gear icon, signed in as admin). Changing the mode triggers an async AP reconfiguration (returns HTTP 202, UI polls until the switch completes). The admin password is write-only - it is never returned in API GET responses. The setup page also exposes the audio route and interpretation controls so the operator can confirm the Poly/headset route before a meeting starts; Settings keeps the same controls for persistent defaults and recovery.

### Auto-Bring-Up on Boot

If `wifi_mode` in `~/.config/meeting-scribe/settings.json` is not `"off"`, meeting-scribe automatically brings up the WiFi AP in the configured mode during server startup (in the FastAPI lifespan). No separate `hotspot up` step is needed.

### Security

- **OWE** (open, no passphrase) for the admin AP - the captive portal +
  admin sign-in are the access gate, not an AP-layer PSK. The SSID is
  fixed by convention: `Dell Meeting <pin>`.
- **Admin mode firewall** (single posture): AP-iface INPUT allows DHCP
  (67), DNS (53), captive HTTP (80), HTTPS (443), the net-daemon admin
  page (4443), and admin-gated SSH (22); default-deny everything else
  from the hotspot subnet. AP→WAN egress is allowed **only** for the
  `ms-allowed-admins` ipset (admin-authenticated); see
  [docs/captive-gateway.md](docs/captive-gateway.md). Captive portal DNS
  + DHCP option 114 (RFC 8910) for instant portal detection.
- **Admin login password** defaults to `DellMeetingAdmin<pin>` but is
  operator-settable on the General settings tab; changing it rotates the
  `delladmin` SSH password too (one shared secret).

### Settings Storage

| Field | Location | Description |
|-------|----------|-------------|
| `wifi_mode` | `~/.config/meeting-scribe/settings.json` | `"off"` or `"admin"` |
| `wifi_regdomain` | `~/.config/meeting-scribe/settings.json` | 2-letter country code (default: JP) |

The admin SSID is fixed by convention (`Dell Meeting <pin>`) and not
stored/editable; the AP is OWE so there is no WiFi password. A custom
admin **login** password (if set) lives in a 0600 file
(`<state>/admin-login-password`), never in `settings.json`.

## Frontend build

The admin SPA + static pages are styled by **Tailwind v4** built
offline from `static/css/src/**/*.css` into committed `static/css/dist/*.css`.
The Tailwind binary is installed offline-safely from a sha256-pinned
manifest.

```bash
# One-time: download the platform-matched Tailwind v4 binary
# (verifies sha256 from scripts/tailwind_versions.json - no network
# beyond the GitHub releases CDN).
python3 scripts/install_tailwind.py

# Rebuild dist + rewrite ?v= cache-bust stamps in HTML.
python3 scripts/build_css.py

# CI gate (also wired into .githooks/pre-push):
python3 scripts/build_css.py --mode check
```

Migration guide, token namespace, and the unlayered-vs-layered
cascade rationale live in [`docs/styling.md`](docs/styling.md).

## License

MIT - see [LICENSE](LICENSE). Anyone is free to use, fork, and modify this
software.

### Third-party model licenses

The MIT license above covers **this repository's source code only**. The
HuggingFace models that meeting-scribe pulls and runs are governed by their
own upstream licenses, summarized below.

> **Scope:** this table reflects the **specific model IDs and versions
> currently wired into this repo** (see [Model Stack](#model-stack) and
> [HuggingFace gated models](#huggingface-gated-models)). If you swap a
> model for a different revision, sibling variant (e.g. `-Instruct` vs
> `-Base`), or a successor release, **re-verify the license** - Qwen
> maintains other model lines under non-Apache terms (custom
> "Qwen License", etc.) and pyannote ships premium pipelines under
> separate commercial terms. Always check the model card before
> upgrading.

| Model | License | Gated | Commercial use | Key obligations |
|-------|---------|-------|----------------|-----------------|
| `pyannote/speaker-diarization-community-1` | **CC-BY-4.0** | Yes (contact-info acceptance) | | Attribution required; credit pyannote and link the license |
| `pyannote/segmentation-3.0` | **MIT** | Yes (contact-info acceptance, dependency of community-1) | | Preserve license + NOTICE on redistribution |
| `Qwen/Qwen3-ASR-1.7B` | **Apache-2.0** | No | | Preserve license + NOTICE on redistribution |
| `Qwen/Qwen3-TTS-12Hz-0.6B-Base` | **Apache-2.0** | No | | Preserve license + NOTICE on redistribution |
| `Qwen/Qwen3.6-35B-A3B-FP8` | **Apache-2.0** | No | | Preserve license + NOTICE on redistribution |

Notes:

- **All five permit commercial use** with attribution. None are copyleft
  or NonCommercial.
- **Only pyannote is gated.** A HuggingFace token with prior in-browser
  acceptance is required for the two pyannote URLs - see
  [HuggingFace gated models](#huggingface-gated-models). The Qwen
  models are Apache-2.0 open-weight and download with the same token
  without per-model acceptance.
- **CC-BY-4.0 (pyannote) is the only attribution-strict license** in the
  set - if you ship a product UI, an "About" / credits screen
  acknowledging pyannote satisfies it.

## Contributions

This repository is published for consumption, not co-development. Pull
requests, feature requests, and issues from external contributors are **not
accepted**. Fork freely - you own your fork.
