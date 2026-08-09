// Admin Glasses card - CSP-clean external script.
//
// Dual-mounts on #glasses-card (Settings -> Audio tab, full controls +
// truthful connection status) and #setup-glasses (meeting setup screen,
// compact persistent-default toggle only) - mirrors admin-audio-card.js's
// settings/setup dual mount. Both roots share the same fetch/post path so
// a change made on either one is reflected in the other's next poll.
//
// Reads:
//   GET /api/admin/audio/glasses         -> {enabled, sink_node, language,
//                                             listener_active, display_enabled}
//   GET /api/admin/audio/glasses/status  -> {ok, mac, sink_present,
//                                             bt_connected, lens_service_active,
//                                             presentation_mode, presentation_version,
//                                             presentation_available,
//                                             glasses: {pct, available, stale, age_s},
//                                             ring: {pct, available, stale, age_s}}
//                                             (glasses/ring come from the display
//                                             sidecar's own battery poll, published
//                                             to a runtime file the server reads -
//                                             see sovereignsight_hub/battery_status.py)
//   GET /api/languages                   -> {languages: [{code, name,
//                                             tts_supported, ...}]}, fetched
//                                             once to populate the language select
// Writes (all via the same endpoint apply_glasses_core validates):
//   POST /api/admin/audio/glasses {display_enabled}  -> lens toggle
//   POST /api/admin/audio/glasses {enabled}           -> TTS toggle. Same
//     underlying glasses_tts_enabled setting the Phase 4 TTS-output card's
//     glasses track reads/writes via /api/admin/audio/tts/track, so a poll
//     of either card reflects a change made through the other.
//   POST /api/admin/audio/glasses {language}          -> TTS language select
//
// Control panel (settings mount only):
//   POST /api/admin/audio/glasses/display-mode {mode}  -> lens display-only
//     filter (both|en|ja). Reflected from the /status payload's
//     lens_display_mode and from live lens_display_mode_changed WS frames
//     (dispatched by the admin audio-WS cascade as meeting-scribe:lens-display-mode).
//   POST /api/admin/audio/tts/track  {track:"glasses", enabled}  -> pause/resume
//     glasses audio (the clean-teardown path, not the glasses base endpoint).
//   POST /api/admin/audio/tts/master {enabled}                   -> pause/resume
//     all TTS. Master state read from GET /api/admin/audio/tts/master.
//   POST /api/admin/audio/glasses/presentation {enabled}          -> presentation
//     mode toggle -> {presentation_mode, version}. Disabled in the UI unless
//     the /status payload's presentation_available is true (a live meeting
//     with a deck that has notes). Version-guarded: a refresh() racing an
//     in-flight toggle must never flip the checkbox back to a stale value,
//     so the applied version only ever moves forward (see
//     presentationVersionApplied below).
//   The GO/ring button telemetry readout renders the /status payload's
//   button_telemetry field when present, a neutral state when absent.
//
// listener_active from the base endpoint means only "settings permit
// registration" - it is NEVER rendered as "connected" here. Connection
// state comes solely from /api/admin/audio/glasses/status's three
// independent signals.
//
// All DOM writes go through textContent (no innerHTML): sink node names
// and MAC addresses derive from device descriptors and must never be
// interpreted as markup.

(function () {
  const roots = [
    document.getElementById("glasses-card"),
    document.getElementById("setup-glasses"),
  ].filter(Boolean);
  if (!roots.length) return;

  const POLL_MS = 5000;
  const LENS_POLL_MS = 3000;

  function postGlasses(patch) {
    return fetch("/api/admin/audio/glasses", {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(patch),
    }).then(function (resp) {
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      return resp.json();
    });
  }

  function fetchAuthed(path) {
    return fetch(path, { credentials: "include" }).then(function (resp) {
      if (resp.status === 401 || resp.status === 403) {
        const err = new Error("auth");
        err.kind = "auth";
        throw err;
      }
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      return resp.json();
    });
  }

  function boolLabel(value, whenTrue, whenFalse, whenUnknown) {
    if (value === true) return whenTrue;
    if (value === false) return whenFalse;
    return whenUnknown;
  }

  roots.forEach(initGlassesCard);

  function initGlassesCard(root) {
    const mode = root.dataset.mode === "setup" ? "setup" : "settings";
    const statusLine = root.querySelector(".glasses-status");
    const lensToggle = root.querySelector(".glasses-lens-toggle");
    const ttsToggle = root.querySelector(".glasses-tts-toggle");
    const langSelect = root.querySelector(".glasses-tts-language-select");
    const sinkLine = root.querySelector(".glasses-tts-sink");
    const displayModeSelect = root.querySelector(".glasses-display-mode-select");
    const presentationToggle = root.querySelector(".glasses-presentation-toggle");
    const presentationHelp = root.querySelector(".glasses-presentation-help");
    const ttsPauseBtn = root.querySelector(".glasses-tts-pause-btn");
    const allTtsPauseBtn = root.querySelector(".glasses-alltts-pause-btn");
    const ttsPauseStatus = root.querySelector(".glasses-tts-pause-status");
    const buttonsStatus = root.querySelector(".glasses-buttons-status");
    const connBt = root.querySelector(".glasses-conn-bt");
    const connSink = root.querySelector(".glasses-conn-sink");
    const connLens = root.querySelector(".glasses-conn-lens");
    const connBattery = root.querySelector(".glasses-conn-battery");
    const lensImage = root.querySelector(".glasses-lens-image");
    const lensVerdict = root.querySelector(".glasses-lens-verdict");
    const lensWrite = root.querySelector(".glasses-lens-write");
    const lensError = root.querySelector(".glasses-lens-error");

    let pollHandle = null;
    let lensHandle = null;
    // Last-known TTS gates, driving the pause/resume button labels. Glasses
    // comes from the base glasses payload's `enabled`; master from
    // GET /api/admin/audio/tts/master. null until the first poll lands.
    let glassesTtsEnabled = null;
    let masterTtsEnabled = null;
    // Floor for the version guard: the highest presentation_version this
    // card has actually applied to the checkbox, from either a refresh() or
    // a user toggle's own response. null until the first value lands. A
    // refresh() carrying an older version than this must not touch the
    // checkbox - it is a stale poll racing a newer POST, not new truth.
    let presentationVersionApplied = null;

    // Recent-successful-WRITE staleness reads distinct from a fresh screenshot:
    // a captured frame is not proof a translation line was written, so the write
    // line is driven by the delivered-send ts, not the last-capture ts.
    const WRITE_STALE_S = 30;

    function setStatus(text, kind) {
      if (!statusLine) return;
      statusLine.textContent = text;
      statusLine.classList.toggle("ok", kind === "ok");
      statusLine.classList.toggle("err", kind === "err");
      statusLine.classList.toggle("warn", kind === "warn");
    }

    function populateLanguageOptions() {
      if (!langSelect) return Promise.resolve();
      return fetchAuthed("/api/languages")
        .then(function (body) {
          const langs = body && Array.isArray(body.languages) ? body.languages : [];
          langSelect.textContent = "";
          langs
            .filter(function (l) {
              return !!l.tts_supported;
            })
            .forEach(function (l) {
              const opt = document.createElement("option");
              opt.value = l.code;
              opt.textContent = l.name;
              langSelect.appendChild(opt);
            });
        })
        .catch(function () {
          // Leave whatever the server-rendered placeholder option was -
          // language editing degrades, the rest of the card still works.
        });
    }

    function applyGlasses(data) {
      if (!data) return;
      if (lensToggle && document.activeElement !== lensToggle) {
        lensToggle.checked = !!data.display_enabled;
      }
      if (ttsToggle && document.activeElement !== ttsToggle) {
        ttsToggle.checked = !!data.enabled;
      }
      if (langSelect && document.activeElement !== langSelect && data.language) {
        langSelect.value = data.language;
      }
      if (sinkLine) {
        sinkLine.textContent = data.sink_node
          ? "Sink: " + data.sink_node
          : "No glasses sink configured (set one under Audio routing).";
      }
      glassesTtsEnabled = data.enabled === true;
      renderPauseButtons();
    }

    // Only set the select when the server actually reports a mode, so a
    // status payload predating the display-mode field never clobbers the
    // operator's pick back to the default. The focus guard keeps a live
    // poll from yanking the value out from under an in-progress choice.
    function applyDisplayMode(modeValue) {
      if (!displayModeSelect) return;
      if (document.activeElement === displayModeSelect) return;
      if (modeValue === "both" || modeValue === "en" || modeValue === "ja") {
        displayModeSelect.value = modeValue;
      }
    }

    function applyMasterState(data) {
      if (!data) return;
      masterTtsEnabled = data.master_enabled === true;
      renderPauseButtons();
    }

    function renderPauseButtons() {
      if (ttsPauseBtn) {
        const paused = glassesTtsEnabled === false;
        ttsPauseBtn.textContent = paused ? "Resume glasses audio" : "Pause glasses audio";
        ttsPauseBtn.setAttribute("aria-pressed", paused ? "true" : "false");
      }
      if (allTtsPauseBtn) {
        const paused = masterTtsEnabled === false;
        allTtsPauseBtn.textContent = paused ? "Resume all TTS" : "Pause all TTS";
        allTtsPauseBtn.setAttribute("aria-pressed", paused ? "true" : "false");
      }
    }

    // GO/ring button telemetry placeholder. Renders whatever subset of the
    // button_telemetry shape the status payload provides (the telemetry
    // backend lands in a later phase), and a neutral line when the field is
    // absent, so the readout is forward-compatible with the eventual field.
    function renderButtonTelemetry(telemetry) {
      if (!buttonsStatus) return;
      if (!telemetry || typeof telemetry !== "object") {
        buttonsStatus.textContent = "Button control: not yet available.";
        return;
      }
      if (telemetry.inactive_reason) {
        buttonsStatus.textContent = "Buttons inactive: " + telemetry.inactive_reason;
        return;
      }
      const parts = [];
      if (telemetry.control) parts.push(String(telemetry.control));
      if (telemetry.gesture) parts.push(String(telemetry.gesture));
      if (telemetry.action) parts.push("-> " + String(telemetry.action));
      if (telemetry.outcome) parts.push("(" + String(telemetry.outcome) + ")");
      const age = ageSeconds(telemetry.last_event_ts);
      const when = age == null ? "" : " " + age + "s ago";
      buttonsStatus.textContent = parts.length
        ? "Last button:" + when + " " + parts.join(" ")
        : "Buttons active, no press yet.";
    }

    // Disabling always follows the latest payload (availability carries no
    // version - it is live meeting/deck state, not a set-able value). Only
    // the checked state is version-guarded, since that is the field a user
    // toggle and a racing refresh() can actually disagree about.
    function applyPresentation(data) {
      if (!presentationToggle) return;
      const available = !!(data && data.presentation_available);
      presentationToggle.disabled = !available;
      if (presentationHelp) {
        presentationHelp.textContent = available
          ? ""
          : "Needs a deck with notes for the current meeting.";
      }
      if (!data || typeof data.presentation_version !== "number") return;
      if (
        presentationVersionApplied !== null &&
        data.presentation_version < presentationVersionApplied
      ) {
        return; // stale refresh racing a newer user action - do not clobber
      }
      presentationVersionApplied = data.presentation_version;
      if (document.activeElement !== presentationToggle) {
        presentationToggle.checked = !!data.presentation_mode;
      }
    }

    function applyGlassesStatusExtras(data) {
      if (!data) return;
      if (typeof data.lens_display_mode === "string") applyDisplayMode(data.lens_display_mode);
      renderButtonTelemetry(data.button_telemetry);
      applyPresentation(data);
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

    // One device's battery line: "glasses 100%", "glasses 40% (last seen 90s
    // ago)" once past the server's freshness window, or "glasses unavailable"
    // when the sidecar has never decoded a reading for it.
    function formatBatteryDevice(label, device) {
      if (!device || !device.available || typeof device.pct !== "number") {
        return label + " unavailable";
      }
      if (device.stale) {
        const age = typeof device.age_s === "number" ? Math.round(device.age_s) : 0;
        return label + " " + device.pct + "% (last seen " + age + "s ago)";
      }
      return label + " " + device.pct + "%";
    }

    function applyBatteryStatus(data) {
      if (!connBattery) return;
      connBattery.textContent =
        "Battery: " +
        formatBatteryDevice("glasses", data && data.glasses) +
        ", " +
        formatBatteryDevice("ring", data && data.ring);
    }

    function applyConnectionStatus(data) {
      if (!data) return;
      if (connBt) {
        connBt.textContent =
          "Bluetooth: " +
          boolLabel(data.bt_connected, "connected", "not connected", "no glasses MAC configured");
      }
      if (connSink) {
        connSink.textContent = "Audio sink: " + (data.sink_present ? "present" : "not present");
      }
      if (connLens) {
        connLens.textContent = "Lens service: " + (data.lens_service_active ? "active" : "inactive");
      }
      applyBatteryStatus(data);
      if (data.lens_service_active) {
        setStatus("Lens is running", "ok");
      } else if (data.bt_connected) {
        setStatus("Bluetooth connected, lens service not running", "warn");
      } else if (data.bt_connected === false) {
        setStatus("Glasses not connected", "err");
      } else {
        setStatus("No glasses MAC configured", "warn");
      }
    }

    function ageSeconds(ts) {
      if (ts == null) return null;
      return Math.max(0, Math.round(Date.now() / 1000 - ts));
    }

    function applyLensWrite(health) {
      if (lensWrite) {
        const age = health ? ageSeconds(health.last_delivered_ts) : null;
        if (age == null) {
          lensWrite.textContent = "Last line written: none yet";
        } else {
          const seq =
            health.last_delivered_seq != null ? " (seq " + health.last_delivered_seq + ")" : "";
          const label = age > WRITE_STALE_S ? "Write stalled: last " : "Last line written: ";
          lensWrite.textContent = label + age + "s ago" + seq;
        }
      }
      if (lensError) {
        lensError.textContent =
          health && health.last_error ? "Last error: " + health.last_error : "";
      }
    }

    function applyLens(data) {
      if (!lensVerdict) return;
      applyLensWrite(data ? data.health : null);
      if (!data || data.active === false) {
        if (lensImage) {
          lensImage.removeAttribute("src");
          lensImage.removeAttribute("data-frame");
        }
        lensVerdict.textContent = "Live lens: no meeting recording";
        return;
      }
      const frameId = data.frame_id;
      if (lensImage) {
        if (frameId) {
          // Fetch the exact frame_id the manifest named (frame + verdict never
          // disagree). Only reassign when it changed, to avoid reflicker.
          if (lensImage.getAttribute("data-frame") !== frameId) {
            lensImage.setAttribute("data-frame", frameId);
            lensImage.src = "/api/admin/lens/frame/" + encodeURIComponent(frameId);
          }
        } else {
          lensImage.removeAttribute("src");
          lensImage.removeAttribute("data-frame");
        }
      }
      if (!frameId) {
        lensVerdict.textContent = "Live lens: waiting for first frame";
        return;
      }
      const verdict = data.verdict || null;
      if (verdict && verdict.verdict) {
        let text = "Read-back: " + verdict.verdict;
        if (typeof verdict.score === "number") text += " (" + verdict.score.toFixed(2) + ")";
        lensVerdict.textContent = text + " (best-effort)";
      } else {
        lensVerdict.textContent = "Read-back: unavailable (best-effort)";
      }
    }

    function refreshLens() {
      return fetchAuthed("/api/admin/lens/current")
        .then(applyLens)
        .catch(function (err) {
          if (!lensVerdict) return;
          lensVerdict.textContent =
            err && err.kind === "auth"
              ? "Live lens: not authorized"
              : "Live lens: unavailable";
        });
    }

    function refresh() {
      const requests = [fetchAuthed("/api/admin/audio/glasses")];
      if (mode === "settings") {
        requests.push(fetchAuthed("/api/admin/audio/glasses/status"));
        requests.push(fetchAuthed("/api/admin/audio/tts/master"));
      }
      return Promise.all(requests)
        .then(function (results) {
          applyGlasses(results[0]);
          if (mode === "settings") {
            applyConnectionStatus(results[1]);
            applyGlassesStatusExtras(results[1]);
            applyMasterState(results[2]);
          }
        })
        .catch(function (err) {
          if (err && err.kind === "auth") {
            setStatus("Not authorized - admin cookie missing or expired", "err");
          } else {
            setStatus("Glasses controls unavailable (network error)", "err");
          }
        });
    }

    if (lensToggle) {
      lensToggle.addEventListener("change", function () {
        postGlasses({ display_enabled: !!lensToggle.checked })
          .then(function () {
            setStatus("Saved.", "ok");
            return refresh();
          })
          .catch(function () {
            setStatus("Save failed", "err");
          });
      });
    }
    if (ttsToggle) {
      ttsToggle.addEventListener("change", function () {
        postGlasses({ enabled: !!ttsToggle.checked })
          .then(function () {
            setStatus("Saved.", "ok");
            return refresh();
          })
          .catch(function () {
            setStatus("Save failed", "err");
          });
      });
    }
    if (langSelect) {
      langSelect.addEventListener("change", function () {
        postGlasses({ language: langSelect.value })
          .then(function () {
            setStatus("Saved.", "ok");
            return refresh();
          })
          .catch(function () {
            setStatus("Save failed", "err");
          });
      });
    }
    if (displayModeSelect) {
      displayModeSelect.addEventListener("change", function () {
        postJson("/api/admin/audio/glasses/display-mode", { mode: displayModeSelect.value })
          .then(function (body) {
            // Reflect the authoritative applied mode even while the select
            // holds focus (the change handler bypasses applyDisplayMode's
            // focus guard on purpose - the operator just chose this value).
            if (body && typeof body.mode === "string") displayModeSelect.value = body.mode;
            setStatus("Display mode saved.", "ok");
          })
          .catch(function () {
            setStatus("Display mode change failed", "err");
          });
      });
    }
    if (presentationToggle) {
      presentationToggle.addEventListener("change", function () {
        const desired = !!presentationToggle.checked;
        const prior = !desired;
        postJson("/api/admin/audio/glasses/presentation", { enabled: desired })
          .then(function (body) {
            // Advance the guard floor from the response itself, not the
            // next poll - a refresh() already in flight when this POST
            // lands could otherwise resolve with a lower version and be
            // wrongly treated as authoritative.
            if (body && typeof body.version === "number") {
              presentationVersionApplied = body.version;
            }
            if (body && typeof body.presentation_mode === "boolean") {
              presentationToggle.checked = body.presentation_mode;
            }
            setStatus("Presentation mode saved.", "ok");
          })
          .catch(function () {
            presentationToggle.checked = prior;
            setStatus("Presentation mode change failed", "err");
          });
      });
    }
    if (ttsPauseBtn) {
      ttsPauseBtn.addEventListener("click", function () {
        // Pause = flip the glasses track off through the TTS-track endpoint,
        // which tears the glasses A2DP listener down cleanly (no queued
        // audio while paused). Resume flips it back on.
        const resume = glassesTtsEnabled === false;
        if (ttsPauseStatus) ttsPauseStatus.textContent = resume ? "Resuming..." : "Pausing...";
        postJson("/api/admin/audio/tts/track", { track: "glasses", enabled: resume })
          .then(function () {
            if (ttsPauseStatus) {
              ttsPauseStatus.textContent = resume ? "Glasses audio resumed." : "Glasses audio paused.";
            }
            return refresh();
          })
          .catch(function () {
            if (ttsPauseStatus) ttsPauseStatus.textContent = "Pause change failed.";
          });
      });
    }
    if (allTtsPauseBtn) {
      allTtsPauseBtn.addEventListener("click", function () {
        const resume = masterTtsEnabled === false;
        if (ttsPauseStatus) ttsPauseStatus.textContent = resume ? "Resuming all TTS..." : "Pausing all TTS...";
        postJson("/api/admin/audio/tts/master", { enabled: resume })
          .then(function () {
            if (ttsPauseStatus) {
              ttsPauseStatus.textContent = resume ? "All TTS resumed." : "All TTS paused.";
            }
            return refresh();
          })
          .catch(function () {
            if (ttsPauseStatus) ttsPauseStatus.textContent = "Pause change failed.";
          });
      });
    }

    // Live display-mode sync: the admin audio-WS cascade re-broadcasts the
    // server's lens_display_mode_changed control frame as this window event
    // so the selector updates the instant any client (UI or GO button)
    // changes the mode, without waiting for the next 5s poll.
    window.addEventListener("meeting-scribe:lens-display-mode", function (evt) {
      const detail = evt && evt.detail;
      if (detail && typeof detail.mode === "string") applyDisplayMode(detail.mode);
    });

    function start() {
      populateLanguageOptions().then(refresh);
      pollHandle = setInterval(refresh, POLL_MS);
      // Live lens preview polls on its own, faster cadence, settings mode only
      // (the compact setup toggle has no preview panel).
      if (mode === "settings" && lensVerdict) {
        refreshLens();
        lensHandle = setInterval(refreshLens, LENS_POLL_MS);
      }
    }

    function stop() {
      if (pollHandle != null) {
        clearInterval(pollHandle);
        pollHandle = null;
      }
      if (lensHandle != null) {
        clearInterval(lensHandle);
        lensHandle = null;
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
  }
})();
