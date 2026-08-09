/* Direction A source: mirror this laptop's screen to every viewer of the
 * `present` stream (the HDMI kiosk + any admin pop-out presentation tile).
 *
 * The signaling hub is one-source-N-sinks: when a sink joins, the hub
 * sends us {type:"sink-joined",sink:<id>} and we open a dedicated
 * RTCPeerConnection for it (tagging our offer/ICE with {to:<id>}); the hub
 * stamps {from:<id>} on the sink's answer/ICE so we route it back. One
 * captured screen, fanned out to N peer connections (browser-side; no SFU).
 */
(() => {
  const startBtn = document.getElementById("start");
  const stopBtn = document.getElementById("stop");
  const statusEl = document.getElementById("status");
  const setStatus = (s) => {
    statusEl.textContent = s;
  };

  let sig = null;
  let stream = null;
  const pcs = new Map(); // sinkId -> RTCPeerConnection

  function viewersLabel() {
    return pcs.size ? `sharing to ${pcs.size} viewer(s)` : "waiting for a viewer…";
  }

  function closePc(sinkId) {
    const pc = pcs.get(sinkId);
    if (pc) {
      pc.close();
      pcs.delete(sinkId);
    }
  }

  function teardown() {
    for (const id of [...pcs.keys()]) closePc(id);
    if (stream) {
      stream.getTracks().forEach((t) => t.stop());
      stream = null;
    }
    if (sig) {
      sig.ws.close();
      sig = null;
    }
    startBtn.disabled = false;
    stopBtn.disabled = true;
    setStatus("idle");
  }

  async function offerTo(sinkId) {
    closePc(sinkId); // replace any stale PC for this sink id
    const pc = ScreenRTC.newPeer((m) => sig.send({ ...m, to: sinkId }));
    pcs.set(sinkId, pc);
    pc.addEventListener("connectionstatechange", () => setStatus(viewersLabel()));
    stream.getTracks().forEach((t) => pc.addTrack(t, stream));
    const offer = await pc.createOffer();
    await pc.setLocalDescription(offer);
    sig.send({ type: "offer", sdp: offer.sdp, to: sinkId });
  }

  async function onSignal(msg) {
    if (msg.type === "sink-joined") {
      await offerTo(String(msg.sink));
      setStatus(viewersLabel());
    } else if (msg.type === "answer") {
      const pc = pcs.get(String(msg.from));
      if (pc) await pc.setRemoteDescription({ type: "answer", sdp: msg.sdp });
    } else if (msg.type === "ice" && msg.candidate) {
      const pc = pcs.get(String(msg.from));
      if (pc) {
        try {
          await pc.addIceCandidate(msg.candidate);
        } catch (e) {
          /* ignore late/duplicate candidates */
        }
      }
    } else if (msg.type === "sink-left") {
      closePc(String(msg.sink));
      setStatus(viewersLabel());
    } else if (msg.type === "superseded") {
      setStatus("another presenter took over");
      teardown();
    }
  }

  startBtn.addEventListener("click", async () => {
    try {
      startBtn.disabled = true;
      setStatus("requesting screen…");
      stream = await navigator.mediaDevices.getDisplayMedia({
        video: { frameRate: 30 },
        audio: false,
      });
      stream.getVideoTracks()[0].addEventListener("ended", teardown);
      setStatus("authorizing…");
      const ticket = await ScreenRTC.mintTicket("present");
      setStatus("connecting…");
      sig = ScreenRTC.connect({
        path: "/api/ws/screen/present",
        hello: { type: "hello", role: "source", ticket },
        onMessage: onSignal,
        onClose: () => setStatus("signaling closed"),
      });
      stopBtn.disabled = false;
      setStatus(viewersLabel());
    } catch (e) {
      setStatus("error: " + e.message);
      teardown();
    }
  });

  stopBtn.addEventListener("click", () => {
    setStatus("stopped");
    teardown();
  });
})();
