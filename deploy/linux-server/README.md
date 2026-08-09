# meeting-scribe backends on a linux-server host (k3s)

Serving is k3s only (no podman anywhere), so the scribe GPU backends coexist in
the same cluster as the rest of the stack. `scribe-backends.yaml` deploys the
two vLLM backends a 12 GB linux-server runs: ASR (Qwen3-ASR-1.7B, sm_86 image)
and translation (Qwen3-4B-Instruct-2507-GPTQ-Int8, stock upstream image). TTS
and diarization are intentionally absent on a single 12 GB card.

The host-run `scribe-app` dials the pinned ClusterIPs (10.43.200.3:8003 ASR,
10.43.200.11:8011 translate) via `SCRIBE_ASR_VLLM_URL` / `SCRIBE_TRANSLATE_VLLM_URL`
in its unit; a node reaches ClusterIPs through kube-proxy. This mirrors the GB10
`cluster_ips.py` static-pin pattern.

## Deploy

The ASR image is built locally for x86/sm_86 (`containers/vllm-asr/Dockerfile.x86`)
and must be imported into k3s containerd once (it is not on a registry):

    sudo podman save localhost/scribe-vllm-asr-x86:<tag> | sudo k3s ctr images import -

The translate image is stock upstream and pulls normally. Then:

    sudo kubectl apply -f deploy/linux-server/scribe-backends.yaml

GPU: `runtimeClassName: nvidia` (passthrough, same as the aidp deploys on this
box); `Recreate` strategy so a rollout never runs two GPU replicas on the single
card. Mode-exclusive with aidp: aidp's GPU deploys stay scaled to 0 while these
run (`sddc scribe mode`, forthcoming, arbitrates the handoff).
