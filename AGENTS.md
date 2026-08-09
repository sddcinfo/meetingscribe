# meeting-scribe agent guide

Read this first when working in this repo. The goal is to skip the "where do I
look, how do I poke the running server" round-trips.

## Live system access

The server runs as a systemd unit (`meeting-scribe.service`) on
`https://10.42.0.1:443`, NOT `localhost:8080`. The HTTPS listener binds only to
the AP IP. Browser-facing admin endpoints require auth; the CLI handles that for
you via the deterministic local admin password.

The single source of truth for "is it up, what's the meeting":

    meeting-scribe status

Useful, auth-handled CLI probes (under `meeting-scribe audio ...`):

    meeting-scribe audio status               # route + interpretation + listeners (JSON)
    meeting-scribe audio devices              # PipeWire sources/sinks
    meeting-scribe audio interpretation --disabled / --enabled

The CLI's `_api_request` helper in `src/meeting_scribe/cli/_common.py`
auto-authorizes against `_mint_admin_password()`, so prefer extending the CLI
over raw `curl` (raw curl needs a cookie jar against `/api/admin/authorize`).

## Dev sidecar (`meeting-scribe dev`)

To develop the `:443` front-end without risking the production instance, run a
second front-end on `:8080` that **shares the k3s GPU backends** but isolates
its own config / state / data / auth / temp:

    meeting-scribe dev install     # from a SEPARATE dev clone (not /data/repos/meetingscribe)
    meeting-scribe dev up          # systemctl --user start meeting-scribe-dev.service
    curl -k https://localhost:8080/api/status
    meeting-scribe dev restart     # pick up dev-clone source edits
    meeting-scribe dev logs -f
    meeting-scribe dev down / uninstall

The dev unit runs as the same operator user, from the dev clone, with
`SCRIBE_INSTANCE=dev`. What that buys:

* **Shared, arbitrated GPU.** Both front-ends dial the same ASR/TTS/pyannote/
  translate ClusterIPs. A host-global admission lease (`runtime/gpu_admission.py`)
  makes prod always win: every dev GPU action runs immediately when prod is
  idle and is cleanly refused (HTTP 409) or preempted while prod records.
  Full-audio diarization is excluded from the dev path entirely (it is
  non-abortable). Dev never restarts a shared backend pod.
* **Isolated everything else.** Separate config (`~/.config-meeting-scribe-dev`),
  state, data (`/data/meeting-scribe-dev`), auth (own admin secret + session
  salt), temp, and per-profile browser cookies (`scribe_admin_dev`, ...), so a
  dev factory-reset / password change / enrollment never touches prod.
* **No device touch.** Dev never claims the WiFi AP, USB mic, PipeWire, BlueZ,
  captive `:80`, mDNS, or the kiosk/speakerphone sockets (prod owns them).

Backend endpoints are chart-pinned ClusterIP constants (`cluster_ips.py`),
shared with prod by construction; the old `dev sync-backends` .env mirroring
is gone. A `SCRIBE_*_URL` line in the dev clone's `.env` is a manual override.

## When `meeting-scribe` exits 0 with no output

The console-script wrapper in `.venv/bin/meeting-scribe` can get truncated to a
`#!/bin/sh` stub if a stray editable install races. Recovery:

    python3 scripts/repair_venv.py

That script also detects python-version drift between `mise.toml` and the
existing `.venv` and rebuilds in place when they diverge. It runs automatically
at the tail of `bootstrap.sh`, so a fresh bootstrap self-heals. The root cause of
the wrapper truncation (a test fixture that wrote a stub into the real
`.venv/bin/`) is fixed; see `docs/known-issues/wrapper-truncation.md`.

## CLI surface: where each verb lives

`src/meeting_scribe/cli/` is the click group root (`__init__.py`). Each topic
module registers commands on import:

| topic file               | sample verbs                                |
| ------------------------ | ------------------------------------------- |
| `lifecycle.py`           | `start`, `stop`, `restart`, `status`, `logs`|
| `audio.py`               | `audio status / devices / route / interpretation` |
| `meetings.py`            | meeting CRUD, cleanup                       |
| `bt.py`                  | Bluetooth pairing / status                  |
| `wifi.py`                | AP / hotspot lifecycle (`wifi up/down/status`) |
| `gb10.py`                | GB10-specific install / model pulls         |
| `doctor.py`              | smoke + diagnostic checks                   |
| `finalize.py`            | finalize a recorded meeting                 |
| `validate.py`            | validate customer-device install posture    |
| `bench.py`, `benchmark.py` | benchmark harnesses                       |

The full topic list is in `cli/__init__.py`'s import block; add the import when
you add a topic module.

## Audio architecture (the bit that confuses most sessions)

* **Mic capture path** is split:
  - Browser mic via WebSocket (`ws/audio_input.py`) for laptop-mic sessions.
  - Server-side capture via `audio/server_mic.py` using `pw-record` when the
    configured `mic_node` is a real PipeWire source (e.g. the Poly).
    `state.server_mic_active` is the gate; `audio_input.py` drops browser frames
    inside its capture window so the two never feed ASR concurrently.
    `route.server_mic_active_live` in `audio status` is the live truth.
* **TTS fan-out** is listener-driven. Producers in `pipeline/transcript_event.py`
  and `runtime/meeting_loops.py` only enqueue when `_listener_tts_demand`
  returns a non-empty set. Listeners register themselves into
  `state._audio_out_clients` / `state._audio_out_prefs`.
* **Local-sink (room speaker / GB10 TTS)** listeners come from
  `audio/local_sink.py:ensure_local_sink_listener_registered`. Watch out: the
  function returns early when `should_enable_local_sink()` is False and does
  **not** unregister already-present listeners. That is the "TTS stalled despite
  disabling outputs" failure mode, since stale listeners keep
  `_listener_tts_demand` non-empty.

## TTS health / "stalled" indicator

The red "TTS stalled" badge in the UI is driven by
`runtime/metrics.py:tts_health_evaluator`. It commits `stalled` when:
* the TTS backend reports `degraded`, OR
* `in_flight > 0` AND no `last_delivery_at` progress within
  `_TTS_NO_PROGRESS_STALL_S`, OR
* end-to-end p95 > 6000 ms.

If you see `stalled` while outputs are configured as "off", the prime suspect is
a leaked listener still in `_audio_out_prefs` (see Audio architecture).

## GB10 port / mode ownership (splatfarm coexistence)

The GB10 shares one MT7925 radio and a fixed port set with splatfarm; `sddc k3s
mode` runs one heavy consumer at a time. In **splat mode** splatfarm owns the AP,
the captive on `10.42.0.1:80`, and the viewer on `:443`, so meeting-scribe stands
down: the ExecCondition preflight for both `meeting-scribe.service` and
`meeting-scribe-net.service` returns `EXIT_SKIP` (2), so the units show
inactive/condition, NOT failed. **A down meeting-scribe in splat mode is CORRECT,
not an outage.** The radio claim is `/run/splatfarm/radio-claimed`, read via the
dependency-free `meeting_scribe.radio_claim` leaf module (re-exported by
`wifi_ap_state`); `build_listeners` also cedes `:80` when it is set. The admin
console on `:4443` stays up in every mode. See the whole picture (mode + port
owners + a coherence verdict) with `sddc gb10 doctor`.

## Hard constraints

* **Never** stop the vLLM translation container: the 35B model takes ~3 min to
  warm. Use the `autosre` CLI for vLLM lifecycle, not raw `docker`.
* **Never** `pkill` the meeting-scribe server. Use `meeting-scribe stop/start`.
* **Never** invoke `.venv/bin/<cmd>` directly. Call by name; mise's
  `_.python.venv` activates the venv inside the repo.
* **Never** `pip install` from the agent. Edit `pyproject.toml` or
  `requirements.lock` and run `bootstrap.sh` (or `scripts/repair_venv.py`).
* Use `meeting-scribe wifi ...` for hotspot ops.

## Tests / CI parity

* Full local CI mirror: `scripts/ci_local.py`.
* Pre-push hook lives at `.githooks/pre-push`; enable with
  `git config core.hooksPath .githooks`. Don't bypass with `--no-verify`.
* Merge method is **rebase only**: no squash, no merge commit.

## Branch hygiene

All work happens on `dev`; promotion to `main` is via PR `dev -> main`, never
through a `feature/*` branch. The pre-push hook (`.githooks/pre-push`) refuses
pushes to `refs/heads/feature/*`, `refs/heads/feat/*`, and `refs/heads/main`
before the network round-trip; `refs/heads/dev` is allowed.

```
git add -A && git commit -m "..."
git push                                # -> dev
gh pr create --base main --head dev     # when a slice is main-ready
```

The `dev -> main` PR governs normal development. The public mirror is released
differently: `sddc release publish-all` (the fixed, sanctioned release path)
aligns `main` from `dev` and wipe-and-republishes the public repo. That tool
intentionally fast-forwards `main` from `dev` rather than going through the PR,
so its direct push to `main` is documented behavior for the wipe-and-republish
mirrors, not a bypass to be re-routed.

## Styling

* All admin / static-page CSS is built by **Tailwind v4** from
  `static/css/src/**/*.css` into `static/css/dist/*.css`. The build is driven by
  `scripts/build_css.py` (`--mode check` for the CI gate).
* The unified token system uses the **`--color-*` namespace** in
  `static/css/src/lib/tokens.css`.
* Body-state cascades (`body.recording`, `body[data-popout-view]`, ...) live in
  **one** file: `static/css/src/components/_state.css`. Don't add new cascade
  rules in feature CSS.
* Full styling guide + token catalog: `docs/styling.md`.

## Writing conventions (enforced on every push)

Everything committed must read as human-written, in comments and docstrings as
much as in user-facing strings:

* No em-dashes or en-dashes. Use a comma, a colon, or parentheses.
* No AI-speak: skip stock hype words and filler openers; write plainly. The
  prose gate carries the exact banned-phrase list.
* No decorative emoji (functional UI glyphs are fine).
* No hand-authored code file over 1000 lines. Split into modules.
* No noise comments: never narrate the next line ("# Build the payload") and
  never commit commented-out code (ruff ERA enforces the latter). Comments
  say why, not what.

The full pytest suite (which includes the prose-hygiene and ceiling checks) runs
in pre-push, so a freshly committed dash or oversized file is blocked before it
reaches the remote. Don't bypass with `--no-verify`. Auto-fix dashes and emoji
with `sddc repo audit prose --fix`; reword AI-speak and delete narration by hand.

## Appliance conventions (onboarding + upgrade)

* **Code lives at `/data/repos/<name>`**, never `~`. Resolve it with
  `paths.repo_root()` (`MEETING_SCRIBE_REPO_ROOT` env, default `/data/repos`).
  Never hardcode an operator home or a checkout path.
* **Versionless**: the public repos are wipe-and-republished, so `origin/main`
  HEAD is "latest". Sync with `git_sync.clone_or_refresh` / `sync_to_main`
  (fetch + `reset --hard origin/main`). Never `git pull`, never a release tag.
* **Touch only OUR subdirs under `/data`** (`/data/repos/*`, `/data/meeting-scribe`,
  `/data/huggingface`). Never `/data` itself, never a recursive `chown`/`rm`.
  Identity-gate every clone mutation with `git_sync.assert_is_ours`: a path that
  is not our clone is left untouched, not clobbered.
* The downloadable entry is `install.sh` (root) then `bootstrap.sh` (operator);
  everything past the clone is Python. The HF-token gate lives at provision step
  0 and is required only with `--enable-diarization`.
