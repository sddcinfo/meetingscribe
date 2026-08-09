"""SovereignSight GB10 hub adapters for the live translation loop.

Two decoupled components bridge the reverse-engineered INMO GO3 driver
(``inmo_go3``) to the local meeting-scribe models, with no INMO cloud:

* ``mic_bridge``: GO3 mic (Opus over ch5) -> PipeWire virtual source ->
  meeting-scribe ASR/translate.
* ``display_sidecar``: meeting-scribe transcript WS -> bounded queue ->
  serialized Bluetooth writer -> bilingual text on the lens.
* ``speaker_bridge``: meeting-scribe TTS -> Opus encode -> ch5 AudioData ->
  glasses speaker (workstream B, the mirror of ``mic_bridge``). Half-duplex with
  the mic so the TTS does not feed back into ASR.
* ``screenshot`` / ``camera`` + ``image_transfer`` + ``vision``: camera capture,
  the autonomous screenshot display-verification loop, off-device image
  reassembly, and GB10 vision describe/identify (workstream D).

Everything runs offline behind ``--dry-run`` / fake transports; the live-glasses
path is exercised only in the coordinated hardware-validation step (see README).
"""

__version__ = "0.1.0"
