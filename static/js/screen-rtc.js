/* Shared WebRTC signaling helpers for screen streaming.
 *
 * The meeting-scribe FastAPI server is a pure signaling relay: it
 * forwards offer/answer/ICE between the two peers of a room and emits
 * control frames ({type:"peer-ready"|"peer-left"|"superseded"}). Media
 * flows peer-to-peer over the AP, so we use no STUN/TURN - same-subnet
 * host ICE candidates are sufficient.
 *
 * Loaded as a classic script (CSP script-src 'self', no inline) before
 * each page's own script, exposing a single `window.ScreenRTC` global.
 */
window.ScreenRTC = (() => {
  // No ICE servers: laptop, kiosk and the GB10 daemon are all on the AP
  // subnet (10.42.0.x), so host candidates connect directly.
  const RTC_CONFIG = { iceServers: [] };

  async function mintTicket(direction) {
    const r = await fetch("/api/admin/screen/mint-ticket", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ direction }),
    });
    if (!r.ok) throw new Error("mint-ticket failed: HTTP " + r.status);
    return (await r.json()).ticket;
  }

  // Open the signaling WebSocket. `hello` (if given) is sent first - the
  // {type:"hello",ticket} handshake the admin routes require. Returns a
  // `send(obj)` helper and the raw socket.
  function connect({ path, hello, onMessage, onClose }) {
    const scheme = location.protocol === "https:" ? "wss" : "ws";
    const ws = new WebSocket(scheme + "://" + location.host + path);
    const send = (obj) => {
      if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(obj));
    };
    ws.addEventListener("open", () => {
      if (hello) send(hello);
    });
    ws.addEventListener("message", (ev) => {
      let msg;
      try {
        msg = JSON.parse(ev.data);
      } catch {
        return;
      }
      if (onMessage) onMessage(msg);
    });
    ws.addEventListener("close", () => onClose && onClose());
    return { ws, send };
  }

  function newPeer(send) {
    const pc = new RTCPeerConnection(RTC_CONFIG);
    pc.addEventListener("icecandidate", (e) => {
      // Forward trickled candidates (null = end-of-candidates).
      send({ type: "ice", candidate: e.candidate });
    });
    return pc;
  }

  return { RTC_CONFIG, mintTicket, connect, newPeer };
})();
