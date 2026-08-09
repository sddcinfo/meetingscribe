/* Direction A sink: the cage+chromium kiosk renders the laptop's shared
 * screen fullscreen on the GB10 HDMI output.
 *
 * Runs on the loopback listener (http://127.0.0.1:8444), authenticated by
 * the host-only `scribe_kiosk` cookie - so it sends NO hello/ticket. It
 * answers the laptop source's offer and displays the received track.
 */
(() => {
  const video = document.getElementById("v");
  const idle = document.getElementById("idle");
  let pc = null;
  let sig = null;

  function ensurePC() {
    if (pc) return;
    pc = ScreenRTC.newPeer((m) => sig.send(m));
    pc.addEventListener("track", (e) => {
      video.srcObject = e.streams[0];
      idle.style.display = "none";
      video.play().catch(() => {});
    });
    pc.addEventListener("connectionstatechange", () => {
      if (["failed", "disconnected", "closed"].includes(pc.connectionState)) {
        showIdle();
      }
    });
  }

  function showIdle() {
    if (pc) {
      pc.close();
      pc = null;
    }
    video.srcObject = null;
    idle.style.display = "flex";
  }

  async function onSignal(msg) {
    if (msg.type === "peer-ready") {
      ensurePC();
    } else if (msg.type === "offer") {
      ensurePC();
      await pc.setRemoteDescription({ type: "offer", sdp: msg.sdp });
      const answer = await pc.createAnswer();
      await pc.setLocalDescription(answer);
      sig.send({ type: "answer", sdp: answer.sdp });
    } else if (msg.type === "ice" && msg.candidate) {
      try {
        await pc.addIceCandidate(msg.candidate);
      } catch (e) {
        /* ignore */
      }
    } else if (msg.type === "peer-left" || msg.type === "superseded") {
      showIdle();
    }
  }

  function connect() {
    sig = ScreenRTC.connect({
      path: "/api/ws/screen/present",
      hello: null, // kiosk-cookie auth on the loopback listener
      onMessage: onSignal,
      onClose: () => {
        showIdle();
        // The kiosk page is long-lived; reconnect after a short delay.
        setTimeout(connect, 2000);
      },
    });
  }

  connect();
})();
