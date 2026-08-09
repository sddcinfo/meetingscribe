/* Direction B viewer: view and control the GB10's headless X11 desktop.
 *
 * The unprivileged `ms-remote` daemon is the WebRTC source (offerer) and
 * creates an "input" DataChannel. This page answers, renders the desktop
 * track, and - while input is "captured" - forwards normalized pointer
 * and keyboard events over that channel. The daemon injects them via
 * XTEST into its own Xvfb display.
 *
 * Input protocol (JSON over the DataChannel):
 * {t:"mm", x, y} pointer move, x/y in 0..1 of the desktop
 * {t:"md", b} button down (b: 0=left,1=middle,2=right)
 * {t:"mu", b} button up
 * {t:"sc", dy} wheel (dy<0 = up)
 * {t:"kd"|"ku", key, code} key down/up (browser KeyboardEvent fields)
 */
(() => {
  const video = document.getElementById("v");
  const statusEl = document.getElementById("status");
  const hintEl = document.getElementById("hint");
  const bar = document.getElementById("bar");
  const btnRelease = document.getElementById("btn-release");
  const btnFullscreen = document.getElementById("btn-fullscreen");
  const setStatus = (s) => {
    statusEl.textContent = s;
  };

  let pc = null;
  let sig = null;
  let inputCh = null;
  let captured = false;
  let watchdog = null;
  let lastFramesDecoded = -1;
  let stallTicks = 0;

  function sendInput(obj) {
    if (inputCh && inputCh.readyState === "open") inputCh.send(JSON.stringify(obj));
  }

  // Map a pointer event to 0..1 coords within the letterboxed video
  // content (object-fit: contain). Returns null when outside the image.
  function mapPoint(e) {
    const r = video.getBoundingClientRect();
    const vw = video.videoWidth || r.width;
    const vh = video.videoHeight || r.height;
    if (!vw || !vh) return null;
    const scale = Math.min(r.width / vw, r.height / vh);
    const dw = vw * scale;
    const dh = vh * scale;
    const ox = r.left + (r.width - dw) / 2;
    const oy = r.top + (r.height - dh) / 2;
    const x = (e.clientX - ox) / dw;
    const y = (e.clientY - oy) / dh;
    if (x < 0 || x > 1 || y < 0 || y > 1) return null;
    return { x, y };
  }

  async function lockKeys(on) {
    // Route browser/OS-reserved combos (Ctrl+W, Ctrl+T, F5, Alt+Tab, ...) to
    // the page so they reach the remote desktop instead of the local browser.
    // Only effective in fullscreen; a no-op where the API is unsupported.
    try {
      if (on) await navigator.keyboard?.lock?.();
      else navigator.keyboard?.unlock?.();
    } catch (e) {
      /* keyboard lock unsupported or blocked; nothing to do */
    }
  }

  function setCaptured(on) {
    captured = on;
    bar.classList.toggle("captured", on);
    btnRelease.hidden = !on;
    hintEl.textContent = on
      ? "input captured; all keys go to the desktop (Release to give control back)"
      : "click the desktop to capture keyboard & mouse";
    lockKeys(on);
  }

  btnRelease.addEventListener("click", () => setCaptured(false));
  btnFullscreen.addEventListener("click", () => {
    if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
    else document.documentElement.requestFullscreen().catch(() => {});
  });
  document.addEventListener("fullscreenchange", () => {
    btnFullscreen.textContent = document.fullscreenElement ? "Exit fullscreen" : "Fullscreen";
    // Re-assert the keyboard lock once we are actually fullscreen (where it works).
    if (captured) lockKeys(true);
  });

  // ── input listeners (pointer events always forwarded; keyboard only
  // while captured, so the admin's own browser stays usable) ──
  video.addEventListener("mousemove", (e) => {
    if (!inputCh) return;
    const p = mapPoint(e);
    if (p) sendInput({ t: "mm", x: p.x, y: p.y });
  });
  video.addEventListener("mousedown", (e) => {
    setCaptured(true);
    const p = mapPoint(e);
    if (p) sendInput({ t: "md", b: e.button });
    e.preventDefault();
  });
  video.addEventListener("mouseup", (e) => {
    sendInput({ t: "mu", b: e.button });
    e.preventDefault();
  });
  video.addEventListener("contextmenu", (e) => e.preventDefault());
  video.addEventListener(
    "wheel",
    (e) => {
      if (!inputCh) return;
      sendInput({ t: "sc", dy: e.deltaY });
      e.preventDefault();
    },
    { passive: false },
  );
  window.addEventListener("keydown", (e) => {
    if (!captured) return;
    // Forward every key, Escape included: nothing is blocked while captured.
    // Control is released with the on-screen Release button (a mouse action),
    // so no key needs to be reserved for it.
    sendInput({ t: "kd", key: e.key, code: e.code });
    e.preventDefault();
  });
  window.addEventListener("keyup", (e) => {
    if (!captured) return;
    sendInput({ t: "ku", key: e.key, code: e.code });
    e.preventDefault();
  });

  function ensurePC() {
    if (pc) return;
    pc = ScreenRTC.newPeer((m) => sig.send(m));
    pc.addEventListener("track", (e) => {
      video.srcObject = e.streams[0];
      video.play().catch(() => {});
      setStatus("connected");
    });
    pc.addEventListener("datachannel", (e) => {
      if (e.channel.label === "input") {
        inputCh = e.channel;
        setCaptured(false);
      }
    });
    pc.addEventListener("connectionstatechange", () => {
      setStatus("connection: " + pc.connectionState);
    });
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
      setStatus(msg.type === "superseded" ? "another viewer took over" : "desktop source gone");
      if (msg.type === "superseded" && watchdog) {
        // Another viewer owns the 1:1 session now; reconnecting from here
        // would just steal it back and forth.
        clearInterval(watchdog);
        watchdog = null;
      }
      if (pc) {
        pc.close();
        pc = null;
      }
      inputCh = null;
      video.srcObject = null;
    }
  }

  function teardown() {
    if (watchdog) {
      clearInterval(watchdog);
      watchdog = null;
    }
    if (pc) {
      pc.close();
      pc = null;
    }
    if (sig) {
      try {
        sig.ws.close();
      } catch (e) {
        /* already closed */
      }
      sig = null;
    }
    inputCh = null;
    video.srcObject = null;
  }

  // Decode-stall watchdog. RTP can keep arriving while the decoder starves
  // (a lost keyframe fragment leaves every later frame undecodable), which
  // renders as a frozen image on a page that still says "connected".
  // Rebuilding the whole session makes the daemon start a fresh pipeline
  // with a clean keyframe.
  function armWatchdog() {
    lastFramesDecoded = -1;
    stallTicks = 0;
    watchdog = setInterval(async () => {
      if (!pc || pc.connectionState !== "connected") return;
      let frames = -1;
      let stats;
      try {
        stats = await pc.getStats();
      } catch (e) {
        return;
      }
      stats.forEach((s) => {
        if (s.type === "inbound-rtp" && s.kind === "video" && s.framesDecoded !== undefined) {
          frames = s.framesDecoded;
        }
      });
      // The source streams a constant 30fps regardless of screen activity
      // (use-damage=0), so a healthy session always advances framesDecoded.
      if (frames >= 0 && frames === lastFramesDecoded) {
        stallTicks += 1;
        if (stallTicks >= 3) {
          setStatus("stream stalled; reconnecting");
          teardown();
          connectSession();
          return;
        }
      } else {
        stallTicks = 0;
      }
      lastFramesDecoded = frames;
    }, 2000);
  }

  async function connectSession() {
    try {
      const ticket = await ScreenRTC.mintTicket("desktop");
      sig = ScreenRTC.connect({
        path: "/api/ws/screen/desktop",
        hello: { type: "hello", ticket },
        onMessage: onSignal,
        onClose: () => setStatus("signaling closed"),
      });
      armWatchdog();
    } catch (e) {
      setStatus("error: " + e.message);
    }
  }

  connectSession();
})();
