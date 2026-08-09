// Admin TTS-output card - CSP-clean external script.
//
// Renders the master TTS gate plus one row per local-sink track
// (Room / Glasses / Admin). Reads /api/admin/audio/tts/status; writes:
//   - master toggle  -> POST /api/admin/audio/tts/master  {enabled}
//   - per-track toggle-> POST /api/admin/audio/tts/track   {track, enabled}
//   - volume slider   -> POST /api/admin/audio/volume      {node_name, volume}
//
// The "playing" dot is driven by the sink layer's last-delivery
// timestamp (status.tracks[t].playing), NOT by listener registration,
// so it lights only while audio is actually reaching the device.
//
// All DOM writes go through textContent (no innerHTML): sink node names
// derive from USB descriptors and must never be interpreted as markup.

(function () {
  const card = document.getElementById("tts-output-card");
  if (!card) return;

  const statusLine = card.querySelector(".tts-output-status");
  const masterToggle = card.querySelector(".tts-master-toggle");
  const trackRows = Array.from(card.querySelectorAll(".tts-output-track"));

  const POLL_MS = 4000;
  const VOLUME_DEBOUNCE_MS = 220;
  const volumeTimers = new Map(); // node_name -> setTimeout handle
  let pollHandle = null;
  let lastStatus = null;

  function setStatus(text, kind) {
    if (!statusLine) return;
    statusLine.textContent = text;
    statusLine.classList.toggle("ok", kind === "ok");
    statusLine.classList.toggle("err", kind === "err");
    statusLine.classList.toggle("warn", kind === "warn");
  }

  function trackByName(name) {
    return trackRows.find(function (row) {
      return row.dataset.track === name;
    });
  }

  function applyTrack(row, data) {
    if (!row || !data) return;
    const toggle = row.querySelector(".tts-track-toggle");
    const playing = row.querySelector(".tts-track-playing");
    const volumeWrap = row.querySelector(".tts-track-volume");
    const slider = row.querySelector(".tts-track-slider");
    const readout = row.querySelector(".tts-track-readout");
    const sinkLine = row.querySelector(".tts-track-sink");

    if (toggle && document.activeElement !== toggle) toggle.checked = !!data.enabled;

    if (playing) {
      const isPlaying = !!data.playing;
      playing.textContent = isPlaying ? "Playing" : "Idle";
      playing.classList.toggle("ok", isPlaying);
    }

    const hasSink = typeof data.sink_node === "string" && data.sink_node !== "";
    if (sinkLine) {
      sinkLine.textContent = hasSink
        ? "Sink: " + data.sink_node
        : "No sink configured (set one under Audio routing).";
    }

    // Volume is only meaningful when a sink node is configured AND the
    // device reported a volume (wpctl get-volume succeeded).
    const hasVolume = hasSink && data.volume != null;
    if (volumeWrap) volumeWrap.hidden = !hasVolume;
    if (hasVolume) {
      const pct = Math.round(Number(data.volume) * 100);
      const muted = !!data.muted;
      if (slider && document.activeElement !== slider) slider.value = String(pct);
      if (readout) readout.textContent = pct + "%" + (muted ? " (muted)" : "");
    }
  }

  function apply(status) {
    if (!status) return;
    lastStatus = status;
    const master = !!status.master_enabled;
    if (masterToggle && document.activeElement !== masterToggle) {
      masterToggle.checked = master;
    }
    const tracks = status.tracks || {};
    let playingCount = 0;
    ["room", "glasses", "admin"].forEach(function (name) {
      const data = tracks[name];
      if (data && data.playing) playingCount += 1;
      applyTrack(trackByName(name), data || {});
    });
    if (!master) {
      setStatus("Master off - all TTS output suppressed", "warn");
    } else if (playingCount > 0) {
      setStatus(playingCount + " track" + (playingCount === 1 ? "" : "s") + " playing", "ok");
    } else {
      setStatus("Master on - idle", "ok");
    }
  }

  function refresh() {
    fetch("/api/admin/audio/tts/status", { credentials: "include" })
      .then(function (resp) {
        if (resp.status === 401 || resp.status === 403) {
          setStatus("Not authorized - admin cookie missing or expired", "err");
          return null;
        }
        if (!resp.ok) {
          setStatus("TTS status error (HTTP " + resp.status + ")", "err");
          return null;
        }
        return resp.json();
      })
      .then(apply)
      .catch(function () {
        setStatus("TTS output controls unavailable (network error)", "err");
      });
  }

  function postJson(path, body) {
    return fetch(path, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
    }).then(function (resp) {
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      return resp.json();
    });
  }

  if (masterToggle) {
    masterToggle.addEventListener("change", function () {
      postJson("/api/admin/audio/tts/master", { enabled: !!masterToggle.checked })
        .then(function () {
          refresh();
        })
        .catch(function () {
          setStatus("Master change failed", "err");
        });
    });
  }

  trackRows.forEach(function (row) {
    const name = row.dataset.track;
    const toggle = row.querySelector(".tts-track-toggle");
    const slider = row.querySelector(".tts-track-slider");
    const readout = row.querySelector(".tts-track-readout");

    if (toggle) {
      toggle.addEventListener("change", function () {
        postJson("/api/admin/audio/tts/track", { track: name, enabled: !!toggle.checked })
          .then(function () {
            refresh();
          })
          .catch(function () {
            setStatus("Track change failed", "err");
          });
      });
    }

    if (slider) {
      slider.addEventListener("input", function () {
        if (readout) readout.textContent = slider.value + "%";
      });
      slider.addEventListener("change", function () {
        const data = lastStatus && lastStatus.tracks && lastStatus.tracks[name];
        const sinkNode = data && data.sink_node;
        if (!sinkNode) return;
        const existing = volumeTimers.get(sinkNode);
        if (existing) clearTimeout(existing);
        const volume = Number(slider.value) / 100;
        const timer = setTimeout(function () {
          volumeTimers.delete(sinkNode);
          postJson("/api/admin/audio/volume", { node_name: sinkNode, volume: volume })
            .then(function (body) {
              if (body && body.node_name && readout) {
                const pct = Math.round(Number(body.volume || 0) * 100);
                readout.textContent = pct + "%" + (body.muted ? " (muted)" : "");
              }
            })
            .catch(function () {
              setStatus("Volume change failed", "err");
            });
        }, VOLUME_DEBOUNCE_MS);
        volumeTimers.set(sinkNode, timer);
      });
    }
  });

  function start() {
    refresh();
    pollHandle = setInterval(refresh, POLL_MS);
  }

  function stop() {
    if (pollHandle != null) {
      clearInterval(pollHandle);
      pollHandle = null;
    }
  }

  document.addEventListener("visibilitychange", function () {
    if (document.hidden) {
      stop();
    } else if (pollHandle == null) {
      start();
    }
  });

  start();
})();
