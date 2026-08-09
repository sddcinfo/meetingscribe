# SovereignSight hub (GB10) - live translation loop

GB10-side adapters that bridge the reverse-engineered INMO GO3 driver
(`../INMO-go3`, the `inmo_go3` package) to the local **meeting-scribe** ASR /
translation service, with **no INMO cloud**. This is workstream A of the
SovereignSight plan: the glasses' microphone feeds meeting-scribe's Qwen3-ASR +
local translation, and the finished bilingual result renders on the lens.

meeting-scribe and inmo-go3 are treated as external, unmodified: we import
`inmo_go3` for transport/framing/protobuf, and we consume meeting-scribe's local
HTTP/WS surface as a service. Nothing in those repos is changed.

## Two components

### 1. `mic-bridge` (glasses mic -> ASR)

```
GO3 mic --ch5 Opus--> InmoMicSource --> OpusMicDecoder --> PipeWireVirtualMic
                                                              (pw-loopback sink)
                                                                    |
                                              meeting-scribe audio route
                                              --mic-node sovereignsight_go3_mic --use-mic
                                                                    v
                                       ServerMicCapture (pw-record) --> Qwen3-ASR --> translate
```

Bond + connect the GO3, set pickup to omni (`ELEVOC_NON_DIRECTIONAL`) for rooms,
enter translation mode, capture the ch5 `AudioData` stream, decode Opus to
16 kHz s16le PCM, and pump it into a PipeWire virtual source named
`sovereignsight_go3_mic`. Then point meeting-scribe's `ServerMicCapture` at that
node with `meeting-scribe audio route --mic-node sovereignsight_go3_mic --use-mic`.

### 2. `display-sidecar` (translation -> lens), decoupled

```
ws://127.0.0.1:8444/api/ws/view --> ViewClient --> bounded queue --> serialized BT writer --> lens
   (meeting-scribe kiosk loopback)   DONE-filter    (drop-oldest)     (inmo translate text)
                                     then dedupe
```

One asyncio task reads the meeting-scribe view WS, applies the DONE-filter FIRST
(keep only `is_final` events with `translation.status == done`), dedupes by
`(segment_id, revision, original, translation)`, and on connect collapses the
replayed journal (up to 500 lines) to the single newest completed segment. Each
qualifying line goes into a bounded queue with **drop-oldest** backpressure. A
**separate serialized writer task** drains the queue and calls the inmo driver's
translate-text push (`originalText = event.text`, `translationText =
event.translation.text`, role). A hung or slow BT write can only ever cost queued
lines; it can never stall the WS reader.

### 3. `tts-say` / `speaker-bridge` (TTS -> glasses speaker), workstream B

```
"<text>" --> MeetingScribeTtsSource --> LinearResampler --> OpusTtsEncoder --> InmoAudioOutSink
  (POST /v1/audio/speech,             (24 kHz -> 16 kHz)   (16 kHz PCM ->     (AudioData -> AUDIO
   pcm @ 24 kHz mono)                                       Opus/AudioData)    envelope -> aa55 -> ch5)
                                                                    |
                                                       HalfDuplexGate suppresses the mic
                                                       for the utterance (no TTS->ASR feedback)
```

The mirror of the mic bridge. Pull synthesized speech from meeting-scribe's TTS
service (OpenAI-compatible `POST /v1/audio/speech`, `response_format=pcm`, raw
int16 @ 24 kHz mono at the `10.96.0.22:8002` ClusterIP), resample to 16 kHz mono
s16le, frame it into 20 ms Opus packets, pack several packets per `AudioData`
with a `frameLength` split, wrap each in the MessageProto AUDIO envelope, and
send on ch5 via the inmo driver's transport (aa55 + CRC). The `HalfDuplexGate`
shared with the mic bridge shuts the mic for the utterance so the played TTS is
never re-transcribed; a barge-in cancels an in-progress reply and reopens the
mic.

**This whole direction is DECOMPILE-ONLY and NEEDS HARDWARE VALIDATION.** The GO3
companion app plays its own TTS through an Android audio device (`AudioTrack`,
not this ch5 AudioData path), so the encode/frame/route assumptions below are
hypotheses to confirm with a hardware spike, not validated behavior.

### 4. `screenshot` / `camera` (display verification + image fetch + vision), workstream D

```
screenshot  --ControlCommand SCREENSHOT-->  glasses
   ^                                            | IMAGE(ImageData.imageData = framebuffer JPEG)
   |                                            v
   +-- describe (GB10 VL) <-- save file <-- MediaFrameReassembler -> ImageAssembler
       screenshot ack -------------------------^  (aa55 fragments -> whole protobuf -> image bytes)
```

The autonomous display-verification loop plus off-device capture. `screenshot`
sends the exact command the GO3 console's screenshot button sends (a
`ControlCommand{type=SCREENSHOT}`, decompile
`HomeConsoleFragment...controlCommandButton(CommandType.SCREENSHOT)`); the glasses
answer with an `IMAGE` message whose `ImageData.imageData` carries the framebuffer.
The transport frames are reassembled (`MediaFrameReassembler`, the aa55
packetId/totalPackets/currentPacket join the app does in `BluetoothPacketParser`),
the image bytes are extracted (`ImageAssembler`), written to disk, and acked
(`screenShotAck`, as `ScreenShotProbufProcessManager.pushImage` does). Optionally
the saved image is described by the GB10 VL model, closing a loop the rest of the
system can assert on ("push a line to the lens -> screenshot -> the line is on
screen").

`camera` builds the capture + enumeration surface: `take-photo` (AiChat
take-photo, optionally with an assistant question), `page` (enter/exit photo or
record page, shoot, request camera state, via `ImgManager.CameraCommandType`),
`list-media` (`queryAllUnsyncedData` for photos/videos/notes/records), and
`describe` (VL on any local image). Off-device image fetch also reassembles the
`PhotoTranslate` image and the chunked `FileLogBinData` file transfer (see below).

**This whole workstream is DECOMPILE-ONLY and NEEDS HARDWARE VALIDATION.** No
screenshot/photo/transfer has been exercised against a real GO3 from this hub.

## What is wired vs stubbed

| Area | State |
|---|---|
| AudioData / Opus / frameLength parse + split | Wired, unit-tested (fake decoder + real libopus roundtrip). NEEDS HARDWARE VALIDATION of the wire assumptions (below). |
| Opus -> 16 kHz s16le PCM (opuslib / libopus) | Wired; libopus-backed decoder + `decode` offline validator. |
| PipeWire virtual source (pw-loopback + pw-cat) | Wired; command construction unit-tested. NEEDS HOST VALIDATION against the live PipeWire graph. |
| meeting-scribe route (`audio route --mic-node ... --use-mic`) | Wired (subprocess to the `meeting-scribe` CLI). |
| Pickup omni/directional (ElevocModelId mdlId=7) | Wired; omni is byte-identical to the driver, directional appends field 7. |
| View WS read -> DONE-filter -> dedupe -> newest-only catch-up | Wired, unit-tested. |
| Bounded queue, drop-oldest, serialized BT writer, hung/slow-writer faults | Wired, unit-tested (fault injection). |
| Bond/connect + ch5 send/recv (real Bluetooth) | Wired via inmo driver, exercised ONLY in the hardware step. Offline runs use `--dry-run`/fakes. |
| PCM -> Opus -> AudioData encode (opuslib / libopus) | Wired, unit-tested (fake encoder + real libopus PCM<->Opus<->AudioData roundtrip through the mic-side decoder). NEEDS HARDWARE VALIDATION of the encode/frame assumptions (below). |
| meeting-scribe TTS source (`/v1/audio/speech` + 24->16 kHz resample) | Wired (lazy `httpx`, dependency-light linear resampler). Service path; offline runs use `FakeTtsSource`. |
| Speaker routing (self -> external INMO Speaker, other -> internal glasses) | Wired as a first-class `SpeakerRoute` stamped + logged per send. The on-wire realization is DECOMPILE-ONLY, NEEDS HARDWARE VALIDATION (below). |
| Audio-out send (AudioData -> AUDIO envelope -> aa55 -> ch5) | Wired via inmo driver `send_payload`, exercised ONLY in the hardware step. Offline runs use `FakeAudioOutSink`. |
| Half-duplex mic suppression during TTS | **Wired** (`half_duplex.py`): LISTENING/SPEAKING state machine with a deadline safety net and a barge-in cancel, unit-tested. |
| Single ch5 link shared by mic + display + speaker | **Open question** (see caveat). Each component owns its own session offline. |
| Camera/screenshot/media control builders (`camera_control.py`) | Wired; compose the inmo driver's producers, byte-parity unit-tested. The screenshot trigger's exact bytes are pinned in a test. NEEDS HARDWARE VALIDATION of device acceptance. |
| Off-device image reassembly (`image_transfer.py`) | **Wired, unit-tested** with fixtures: aa55 frame reassembly + ImageData/PhotoTranslate single-shot + chunked FileLogBinData accumulation. NEEDS HARDWARE VALIDATION of the transfer assumptions (below). |
| Screenshot loop (request -> receive -> save -> ack -> describe) | Wired (`screenshot.py`), unit-tested against a fake media session. Live path NEEDS HARDWARE VALIDATION (section H). |
| Media session (send request + read image frames) | Wired via inmo driver `send_payload`/`recv_frames`, exercised ONLY in the hardware step. Offline runs use `FakeMediaSession`. |
| GB10 vision describe/identify (`vision.py`) | Pluggable `VisionClient`; `FakeVisionClient` unit-tested, `Gb10VisionClient` is the intended OpenAI-compatible VL wiring (no VL service deployed yet, below). |

## Opus / AudioData assumptions (need hardware validation)

Derived from the decompile (`~/inmo-go3-re/jadx-out/.../AudioDataProto.java`,
`utils/OpusProcessor.java`) and the plan's capability matrix ("Mic stream Opus
16 kHz over ch5: E2E received / decode-to-PCM DECODED"). None is confirmed
against a decoded-and-audible capture yet:

1. **`AudioData` layout**: `header`(1) `AudioHeader{sampleRate=1, channels=2,
   bitrate=3, audioType=4}`, `timestamp`(2), `dataLength`(3), `opusData`(4,
   bytes), `frameLength`(5, packed repeated int). Field numbers are lifted
   verbatim from the proto.
2. **`frameLength` semantics (load-bearing)**: we assume one `AudioData` may
   carry several concatenated Opus packets in `opusData`, and `frameLength` is
   the byte length of each, in order, so the receiver splits before decoding. If
   the split does not sum to `len(opusData)` we fall back to one packet and log a
   warning. The inmo `mic capture` command currently ignores `frameLength`
   entirely; that is the gap this closes and the thing to confirm.
3. **Codec + rate**: raw Opus packets (theeasiestway `Opus.decode`, not Ogg),
   decoder configured for the header's sample rate + channels (16 kHz mono per
   the header). We do not resample on the bridge.
4. **Transport of the mic stream**: the plan and `AudioDataProto` say the mic is
   Opus over ch5. The older `~/inmo-go3-re/PROTOCOL.md` note ("Mic = HFP uplink")
   is a conflicting hypothesis. If ch5 does not carry the audio, the fallback is
   an HFP/SCO PipeWire source pointed at the same virtual-mic node; the decoder
   and display paths are unaffected.

Validate 1-3 offline the moment a real capture exists:
`sovereignsight mic-bridge --capture captures/go3.audiodata ...` then
`sovereignsight decode captures/go3.audiodata out.wav` and listen.

## Audio-out + routing assumptions (need hardware validation)

Workstream B sends audio TO the glasses. None of it is confirmed on hardware;
these are the load-bearing assumptions the audio-out spike must settle:

1. **A phone->glasses `AudioData` is accepted at all.** We reuse the exact proto
   the glasses SEND on the mic path (`AudioData` in the AUDIO envelope, field 3,
   `MSG_TYPE` AUDIO omitted) and assume the glasses will decode + play one built
   the same way. The companion app does NOT do this: it plays TTS through an
   Android `AudioTrack` / BT audio device (`InmoTranslateTtsClient`), not ch5
   AudioData. So the ch5-encode direction is the central hypothesis. If it is
   rejected, the fallback is an A2DP/HFP audio route to the glasses as a normal
   Bluetooth sink, with the encoder retained only for a native-ch5 device.
2. **`frameLength` on the send side.** We pack several 20 ms Opus packets into one
   `opusData` and list each packet's byte length in `frameLength` (packed), the
   inverse of the mic-side split. Confirm the glasses split on `frameLength` and
   do not expect one packet per message.
3. **`dataLength`(3) semantics.** We set it to the `opusData` byte count. Its true
   meaning (opus bytes vs decoded sample count) is unconfirmed; it is overridable
   in `build_audiodata` if the glasses want the other reading.
4. **`audioType`.** We emit `AUDIO_TTS_TIMBRE`(0), the proto3 default (omitted).
   The glasses may instead key playback routing off `audioType` (the enum has
   `AUDIO_LIVETRANSLATE_MASTER`=8 / `AUDIO_CHATTRANSLATE_MASTER`=9); if so, set it
   explicitly.

### Speaker routing (self vs other)

The GO3 app (`InmoTranslateClientManage`) has two TTS destinations:

* `sendTTS` / `speakerPlayback` -> the glasses' own audio device: the **wearer**
  hears it. This is `SpeakerRoute.INTERNAL`, used for the **other party's**
  translated line ("what they said, in your language, in your ear").
* `sendTTSBroadcastOther` / `savedBroadcastOtherState` -> an external speaker (the
  INMO Speaker accessory): the **other party** hears it. This is
  `SpeakerRoute.EXTERNAL`, used for **your own** translated reply ("what you
  said, in their language, out loud to them").

So the direction->route map the caller uses is `self -> EXTERNAL`,
`other -> INTERNAL` (`route_for_direction`). How that reaches the wire is the
open item, with three plausible realizations (none validated):

1. `TranslationSetting.translateSelfSound`(5): `YES`(1) for the broadcast-other /
   external case, `NOT`(0) for internal. Surfaced as
   `SpeakerRoute.translate_self_sound` for the caller to fold into the
   translation setting it already sends (`messages_ext`).
2. A dedicated speaker-target control message sent before the AudioData stream.
3. Purely a host-side output-device selection, never on ch5 (what the app does).

The sink therefore **stamps and logs** the route on every send but does not
fabricate an unvalidated control message. The mapping and the hypotheses are the
deliverable; the exact bytes are for the spike (checklist section G).

## Off-device image transfer + reassembly assumptions (need hardware validation)

Workstream D fetches images FROM the glasses. The reassembly is unit-tested from
fixtures, but the on-wire behavior is decompile-derived. Load-bearing assumptions
for the spike:

1. **Screenshot trigger.** The console screenshot button sends
   `ControlCommand{type=SCREENSHOT=18}` (decompile
   `HomeConsoleFragment$initView$1$11 -> controlCommandButton(CommandType.SCREENSHOT)`).
   Wire form, pinned in `test_camera_control.py`: `10 02 2a 02 08 12`. Confirm the
   glasses answer with an IMAGE message rather than needing a preceding
   photo-page or camera-state handshake.
2. **Screenshot carrier.** The framebuffer arrives as
   `IMAGE`(msgType 1) -> `ImageData{imageData(4)=<JPEG/PNG>, imageType(5)=IAMGE_SCREENSHOT_IDENTIFY(2)}`
   (decompile `BleProtocolManager.imageByteProcess -> ScreenShotProbufProcessManager.pushImage`).
   We ack with `screenShotAck` (`ImageData{imageType=SCREENSHOT, imageIsReceived=true}`).
   Confirm the image is one whole `ImageData` after frame reassembly, not an
   application-level multi-message stream.
3. **Transport frame reassembly (load-bearing).** A multi-KB image is split
   across aa55 frames sharing a `packetId`, ascending `currentPacket`, joined
   when all `totalPackets` arrive (mirrors `BluetoothPacketParser`). Confirm the
   image transfer uses the same framing as control, and that CRC/fragment order
   hold over a real large transfer.
4. **Transfer channel.** The request goes on the control channel (SDP UUID
   0x2025, ch5). The bulk image MAY arrive on the high-speed channel (SDP UUID
   **0x2030**, `SPPHighSpeedChannel.HIGH_SPEED_UUID`) rather than ch5. The plan
   brief's "0x7033/ch4" is a working label; the decompile shows 0x2030 and the
   RFCOMM channel number is resolved by SDP at connect time, not fixed. Confirm
   which channel the image lands on and whether a second RFCOMM connection to the
   high-speed service is required (`InmoMediaSession` reads the control channel by
   default and takes a `channel` override for the spike).
5. **`FileLogBinData` chunking.** The media/file transfer carrier
   (`FileLogBinData{fileDataMainMcu(3), totalSizeMainMcu(4), ...}`, decompile
   `FileLogProbufProcessManager.FileChunkAssembler`) has no explicit chunk index.
   We append chunks in arrival order keyed by (timestamp, fileName) and complete
   at `totalSize` or `fileIsReceived`. Confirm ordering + keying, and whether a
   photo/video uses this path or the `ImageData`/`PhotoTranslate` single-shot
   path.

## GB10 vision wiring

The vision leg sends a fetched image to a local VL model for describe / identify
/ photo-translate. **No VL endpoint is deployed today**: meeting-scribe serves
Qwen3 ASR + translation (`/v1/chat/completions`) and TTS (`/v1/audio/speech`),
neither a vision model; aidp's vision tower is a retrieval embedding model, not a
describe/VQA chat endpoint. So `vision.py` defines a pluggable `VisionClient`:

* `FakeVisionClient` for offline / tests (deterministic, no network).
* `Gb10VisionClient` for the **intended wiring**: an OpenAI-compatible
  `/v1/chat/completions` served by a vLLM Qwen3-VL (or equivalent), brought up as
  its own k3s service and dialed by a pinned ClusterIP the way ASR/TTS are. The
  image rides as a base64 `data:` URI in the standard multimodal message, so any
  OpenAI-compatible VL server answers unchanged. The URL/model are overridable
  via `--vl-url`/`--vl-model` or `$SOVEREIGNSIGHT_VL_URL`/`$SOVEREIGNSIGHT_VL_MODEL`;
  the default is a neutral localhost placeholder so nothing dials a fabricated
  address. To wire it live: deploy the VL model, then point `--vl-url` at it. The
  result returns to the hub for display on the lens (`display-sidecar`) or TTS out
  the speaker (`tts-say`).

## Single ch5 link caveat (needs a coordinated decision)

Bluetooth Classic RFCOMM ch5 is one link. `mic-bridge` reads audio on it and
`display-sidecar` writes translate-text on it. Offline they are fully decoupled
and each opens its own session; on hardware, decide whether to (a) run one shared
ch5 session for both directions (one process, a lock around the socket), or (b)
two processes with two RFCOMM connections (only if the stack allows it). This is
a hardware-validation item, not resolved here.

## Sovereignty

No INMO endpoints and no INMO app are involved. ASR + translation are the local
meeting-scribe backends on the GB10; the glasses are driven over our own
protocol. The fully-offline profile (default-deny egress) is a later plan step;
this component adds no external network calls of its own.

## Install (dev)

`inmo_go3` is a sibling repo, not on any index, so install it editable first:

```
mise trust && mise install          # python + .venv (uv-created)
python -m ensurepip --upgrade        # the uv venv ships without pip
pip install -e ../INMO-go3           # the sibling driver (never modified)
pip install -e '.[dev]'              # this package + ruff + pytest
```

Runtime host prerequisites for the LIVE paths: `libopus0` (for opuslib), PipeWire
tools (`pw-loopback`, `pw-cat`), BlueZ (`bluetoothctl`), and the `meeting-scribe`
CLI on PATH.

## Test + lint

```
pytest                # 66 tests, all offline (no Bluetooth / glasses / TTS service)
ruff check .
```

The libopus roundtrip tests (mic decode AND mic-encode<->decode) self-skip
without `opuslib` + `libopus`; the pickup byte-parity test self-skips without
`inmo_go3`. The TTS-service source (`httpx`, network) is never exercised in
tests; the fake source + linear resampler are.

## CLI

```
# Offline wiring checks (no hardware):
sovereignsight -v mic-bridge --dry-run --max-messages 5 --no-route
sovereignsight display-sidecar --dry-run
sovereignsight -v tts-say --dry-run --direction self "hello, this is a test"
sovereignsight -v tts-say --dry-run --route internal --language ja "おはよう"

# Offline Opus decode validation from a real capture:
sovereignsight decode captures/go3.audiodata out.wav

# Workstream D offline (no hardware): screenshot loop + camera + vision
sovereignsight -v screenshot --dry-run --describe
sovereignsight camera take-photo --dry-run
sovereignsight camera page shoot --dry-run
sovereignsight camera list-media photos --dry-run
sovereignsight camera describe path/to/image.jpg --dry-run

# LIVE (hardware step only, see checklist):
sovereignsight mic-bridge --mac <MAC> --pickup omni --source-lang en --target-lang ja
sovereignsight display-sidecar --mac <MAC> --ws-url ws://127.0.0.1:8444/api/ws/view
sovereignsight tts-say --mac <MAC> --direction other --language en "this is the reply"
sovereignsight screenshot --mac <MAC> --describe --vl-url http://<VL-CLUSTERIP>:8003
sovereignsight camera take-photo --mac <MAC> --ask "what does this sign say?"
```

`tts-say` direction: `self` (your reply) routes to the external INMO Speaker,
`other` (their line) routes to the internal glasses speaker; `--route` sets it
explicitly and `--direction` overrides `--route`.

`--mac` defaults to `$INMO_MAC` then the inmo driver's device-under-test default.

## Hardware-validation checklist (do NOT run offline; coordinated step)

Run on the GB10 with the one GO3, meeting-scribe up, after the mic-bridge/
display-sidecar dry-runs are green.

**A. Preconditions**
- [ ] meeting-scribe is running and healthy (`meeting-scribe status`).
- [ ] Host has `libopus0`, `pw-loopback`, `pw-cat`, `bluetoothctl`, `pw-record`.
- [ ] The GO3 is unpaired from any phone and discoverable/hostless.
- [ ] Confirm the ch5 coexistence decision (shared session vs two connections).

**B. Bond + control sanity (inmo driver)**
- [ ] `inmo bt bond <MAC>` succeeds; `bluetoothctl info <MAC>` shows `Bonded: yes`.
- [ ] `inmo bind query --mac <MAC>` returns a bind-state reply.
- [ ] `inmo translate open --mac <MAC>` switches the glasses into translation.
- [ ] Confirm a fresh, unpaired host is refused on ch5 (security gate).

**C. Mic stream capture + Opus decode (validates assumptions 1-3)**
- [ ] `sovereignsight mic-bridge --mac <MAC> --no-route --capture captures/go3.audiodata --max-messages 200`
- [ ] `sovereignsight decode captures/go3.audiodata out.wav`; play `out.wav` and
      confirm intelligible speech (no clicks/garble from a bad frame split).
- [ ] If decode is garbled, check the "frameLength sum != opusData len" warnings
      and re-derive the `frameLength` semantics before proceeding.
- [ ] Confirm `AudioHeader` reports sampleRate 16000 / channels 1.

**D. Virtual mic + meeting-scribe route (validates the PipeWire wiring)**
- [ ] `sovereignsight mic-bridge --mac <MAC>` (full path, routes meeting-scribe).
- [ ] `pw-cli ls Node | grep sovereignsight_go3_mic` shows the source node.
- [ ] `meeting-scribe audio status` shows `route.server_mic_active_live: true` on
      `sovereignsight_go3_mic`.
- [ ] Speak into the glasses; confirm ASR partials/finals appear in meeting-scribe.
- [ ] Verify omni pickup by moving around the room (all directions captured);
      re-run with `--pickup directional` for a 1:1 comparison.

**E. Display sidecar -> lens (the E2E loop)**
- [ ] `sovereignsight display-sidecar --mac <MAC>` (or the shared-session variant).
- [ ] With both running, speak; confirm the bilingual line (original +
      translation) renders on the lens, is final-only, and does not flicker
      through partials.
- [ ] Confirm on reconnect the lens catches up to only the newest completed
      segment, not the whole 500-line backlog.

**F. Fault + teardown**
- [ ] Drop Bluetooth mid-session; confirm the sidecar reconnects with backoff and
      the reader never wedges.
- [ ] `Ctrl-C` each; confirm `meeting-scribe audio status` shows server-mic
      disabled and the virtual node is gone.
- [ ] No captures/PCM/WAV or MACs are committed (all `.gitignore`d).

**G. Audio-out spike (workstream B, validates the encode/routing assumptions)**

The whole send direction is decompile-only; treat this as an exploratory spike,
not a smoke test. Do it on the bench, one GO3, with the mic bridge STOPPED (so
half-duplex is not a confound) unless a step says otherwise.

- [ ] TTS service reachable: `curl -s http://10.96.0.22:8002/v1/models` (or the
      meeting-scribe TTS health probe) responds.
- [ ] `sovereignsight tts-say --dry-run "..."` is green first (fakes, no hardware).
- [ ] **Does the glasses accept a phone->glasses `AudioData` at all?** (assumption
      1) `sovereignsight tts-say --mac <MAC> --route internal --language en "test
      one two three"`; listen on the glasses' own speaker. Silence = the ch5
      AudioData encode path is wrong; fall back to the A2DP/HFP hypothesis.
- [ ] Clean audio, no clicks/garble = the `frameLength` pack + `dataLength` guesses
      (assumptions 2, 3) hold. Garble = vary `--packets-per-message` (try 1) and
      re-derive `dataLength` semantics in `build_audiodata`.
- [ ] **Internal vs external routing** (self/other): with `--route external` (or
      `--direction self`), confirm the audio comes out the INMO Speaker /
      broadcast-other path, NOT the wearer's ear; with `--route internal`
      (`--direction other`) confirm the reverse. If route has no audible effect,
      the route is not on the ch5 wire: try realization 1 (send
      `TranslationSetting.translateSelfSound=YES` first) then 2, then accept 3
      (host-side device selection) and wire A2DP.
- [ ] Confirm `audioType`: if routing keys off it, set `AUDIO_LIVETRANSLATE_MASTER`
      / `AUDIO_CHATTRANSLATE_MASTER` in `build_audiodata` and recheck.
- [ ] **Half-duplex end to end**: mic bridge + `tts-say` sharing one
      `HalfDuplexGate`; speak, get a translated reply spoken back, confirm the
      reply is NOT re-transcribed (no feedback loop). Then talk over the reply and
      confirm barge-in cancels playback and the mic reopens.
- [ ] Resolve the single-ch5-link decision for three roles now (mic read +
      display write + speaker write): one shared session with a socket lock, or
      separate connections if the stack allows.
- [ ] No PCM/WAV/audio artifacts or MACs are committed.

**H. Camera + screenshot + image fetch + vision spike (workstream D)**

Decompile-only; an exploratory spike, not a smoke test. Bench, one GO3.

- [ ] `sovereignsight screenshot --dry-run` and `sovereignsight camera ... --dry-run`
      are green first (fakes, no hardware).
- [ ] **Screenshot request accepted?** `sovereignsight screenshot --mac <MAC>`:
      confirm the glasses answer the `ControlCommand{type=SCREENSHOT}` (bytes
      `10 02 2a 02 08 12`) with an IMAGE message. Silence = a photo-page or
      camera-state handshake may be required first; try
      `sovereignsight camera page enter-photo --mac <MAC>` then retry.
- [ ] **Reassembles to a valid image?** The saved `screenshots/*.jpg|png` opens
      and shows the current lens framebuffer. Garble/truncation = check the
      "reassembled N bytes != declared total" warning and re-derive the transfer
      framing (assumptions 2, 3, 5).
- [ ] **Transfer channel.** Confirm whether the image arrives on the control
      channel (ch5) or the high-speed channel (SDP 0x2030); if the latter, wire
      `InmoMediaSession(channel=...)` (or a second RFCOMM connection) and recheck.
- [ ] **Ack.** Confirm the glasses accept `screenShotAck` and stop resending
      (the app clears its 5s screenshot-view timeout on ack).
- [ ] **Photo capture.** `sovereignsight camera take-photo --mac <MAC>`; confirm a
      capture happens. `--ask "..."` should route through the assistant photo
      path. Then `sovereignsight camera list-media photos --mac <MAC>` enumerates
      the new image.
- [ ] **FileLogBinData / large media transfer.** Pull a full photo (not just the
      screenshot) and confirm the chunked `FileLogBinData` path reassembles to a
      byte-exact file (ordering + (timestamp, fileName) keying assumption).
- [ ] **Vision.** Deploy a VL model as a k3s service, then
      `sovereignsight screenshot --mac <MAC> --describe --vl-url http://<CLUSTERIP>:8003`;
      confirm the description matches what is on the lens. Wire the result back to
      the lens (`display-sidecar`) or speaker (`tts-say`).
- [ ] No device images (`screenshots/`, `media/`, `*.jpg|png`) or MACs are
      committed (all `.gitignore`d).
```
