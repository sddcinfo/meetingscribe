// Meeting Scribe - in-meeting glasses control strip (testable core).
//
// Dependency-injected factory (mirrors static/js/meeting-reconcile.js's
// createReconciler) so the display-mode / TTS-pause / lens-preview logic
// is unit-testable without a real DOM. The bootstrap
// (scribe/features/control-bar-glasses.bootstrap.js) wires real
// document/window/fetch in and owns nothing else - no shared module
// state, per the control-bar-toggles.bootstrap.js convention this
// strip's UI otherwise mirrors.
//
// Endpoints:
//   GET  /api/admin/audio/glasses          -> {enabled, ...}            seed TTS state
//   GET  /api/admin/audio/glasses/status   -> {lens_display_mode, lens_brightness,
//                                              lens_volume, ...}  seed mode + sliders
//   POST /api/admin/audio/glasses/display-mode {mode}  -> {mode}        one-tap mode change
//   POST /api/admin/audio/glasses/brightness {level}   -> {brightness}  slider drag-release
//   POST /api/admin/audio/glasses/volume {level}       -> {volume}      slider drag-release
//   POST /api/admin/audio/tts/track {track:"glasses", enabled} -> {applied, track, enabled}
//   GET  /api/admin/lens/current           -> live frame + health (via lens-preview.js)
//
// Both GET endpoints are fetched before any control is wired active, so
// the segmented control + TTS button reflect reality on load, never a
// hardcoded default.
//
// Live sync: window event "meeting-scribe:lens-display-mode" (re-dispatched
// by the admin audio-WS cascade in features/audio-pipeline.js) updates the
// active segment when ANY surface changes the mode - the GO button, the
// settings card, or this strip's own POST.
//
// Poll gating: the lens preview only polls while body.recording (or the
// popout's body[data-recording] form) AND the tab is visible. The caller
// (bootstrap) is responsible for re-invoking updatePollState() whenever
// body.recording flips - this module has no DOM-mutation observation of
// its own, only a visibilitychange listener, matching the split already
// used between admin-glasses-card.js (owns its own poll) and the pages
// that gate it externally.
//
// Full-size lightbox: clicking the strip thumbnail opens a lightbox (its
// own overlay in the DOM, independent of the generic modal stack in
// modal-system.js - that stack is confirm/alert/prompt-shaped, not a fit
// for something with its own live-refresh lifecycle) showing the SAME
// already-captured frame at native size. It reuses the poll loop above:
// no second interval, no extra /api/admin/lens/current cost beyond the
// strip's existing cadence. updatePollState() also closes the lightbox
// the instant isRecording() goes false, since the strip that opened it
// just vanished under body.recording's display:none cascade in
// css/src/components/_state.css - an open lightbox must never outlive
// the control that owns it.

import { refreshLensPreview, applyLensFrame, applyLensBadge } from "./lens-preview.js";

const DISPLAY_MODE_URL = "/api/admin/audio/glasses/display-mode";
const BRIGHTNESS_URL = "/api/admin/audio/glasses/brightness";
const VOLUME_URL = "/api/admin/audio/glasses/volume";
const GLASSES_URL = "/api/admin/audio/glasses";
const GLASSES_STATUS_URL = "/api/admin/audio/glasses/status";
const TTS_TRACK_URL = "/api/admin/audio/tts/track";
const DEFAULT_POLL_MS = 3000;

const MODE_ACTIVE_CLASS = "active-toggle";

function applySegmentActive(segEls, mode) {
  for (const [m, el] of Object.entries(segEls)) {
    if (!el) continue;
    const active = m === mode;
    el.classList.toggle(MODE_ACTIVE_CLASS, active);
    el.setAttribute("aria-pressed", active ? "true" : "false");
  }
}

function applyTtsButton(btn, enabled) {
  if (!btn) return;
  if (enabled === null) {
    // Pre-seed: no authoritative state yet. Neutral label, not a guess.
    btn.textContent = "Glasses audio";
    btn.classList.remove(MODE_ACTIVE_CLASS);
    btn.setAttribute("aria-pressed", "false");
    return;
  }
  const paused = enabled === false;
  btn.textContent = paused ? "Resume glasses audio" : "Pause glasses audio";
  btn.classList.toggle(MODE_ACTIVE_CLASS, paused);
  btn.setAttribute("aria-pressed", paused ? "true" : "false");
}

/**
 * @param {{segBoth: object, segEn: object, segJa: object, ttsBtn: object,
 *           brightnessSlider: object, volumeSlider: object,
 *           lensImg: object, lensBadge: object, lensThumb: object,
 *           lightboxOverlay: object, lightboxImg: object,
 *           lightboxBadge: object, lightboxClose: object}} els
 * @param {{doc: Document, win: Window, fetchFn: typeof fetch,
 *           pollMs?: number, setIntervalFn?: Function, clearIntervalFn?: Function}} deps
 */
export function createGlassesStrip(els, deps) {
  const {
    doc,
    win,
    fetchFn,
    pollMs = DEFAULT_POLL_MS,
    setIntervalFn = setInterval,
    clearIntervalFn = clearInterval,
  } = deps;

  const segEls = { both: els.segBoth, en: els.segEn, ja: els.segJa };

  let ttsEnabled = null;
  let pollHandle = null;
  let modeInFlight = false;
  let brightnessInFlight = false;
  let volumeInFlight = false;
  let lastLensData = null;
  let lightboxOpen = false;

  function fetchAuthed(path) {
    return fetchFn(path, { credentials: "include" }).then((resp) => {
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      return resp.json();
    });
  }

  function postJson(path, body) {
    return fetchFn(path, {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
    }).then((resp) => {
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      return resp.json();
    });
  }

  function setMode(mode) {
    if (mode !== "both" && mode !== "en" && mode !== "ja") return;
    applySegmentActive(segEls, mode);
  }

  function setBrightness(level) {
    if (els.brightnessSlider && typeof level === "number") els.brightnessSlider.value = String(level);
  }

  function setVolume(level) {
    if (els.volumeSlider && typeof level === "number") els.volumeSlider.value = String(level);
  }

  function applyTtsEnabled(enabled) {
    ttsEnabled = enabled;
    applyTtsButton(els.ttsBtn, ttsEnabled);
  }

  async function seedInitialState() {
    const [glasses, status] = await Promise.allSettled([
      fetchAuthed(GLASSES_URL),
      fetchAuthed(GLASSES_STATUS_URL),
    ]);
    if (glasses.status === "fulfilled" && glasses.value) {
      applyTtsEnabled(glasses.value.enabled === true);
    }
    if (status.status === "fulfilled" && status.value) {
      if (typeof status.value.lens_display_mode === "string") setMode(status.value.lens_display_mode);
      if (typeof status.value.lens_brightness === "number") setBrightness(status.value.lens_brightness);
      if (typeof status.value.lens_volume === "number") setVolume(status.value.lens_volume);
    }
  }

  function onSegmentClick(mode) {
    return () => {
      if (modeInFlight) return;
      modeInFlight = true;
      postJson(DISPLAY_MODE_URL, { mode })
        .then((body) => {
          if (body && typeof body.mode === "string") setMode(body.mode);
        })
        .catch(() => {})
        .finally(() => {
          modeInFlight = false;
        });
    };
  }

  // Fires on the slider's "change" event (drag-release / arrow-key commit),
  // not "input" (continuous drag), so each adjustment costs one POST rather
  // than a flood while the operator is still dragging. The in-flight guard
  // mirrors onSegmentClick: a slow response never queues a second request
  // for a value the operator has already moved past.
  function onBrightnessChange() {
    if (brightnessInFlight || !els.brightnessSlider) return;
    brightnessInFlight = true;
    const level = Number(els.brightnessSlider.value);
    postJson(BRIGHTNESS_URL, { level })
      .then((body) => {
        if (body && typeof body.brightness === "number") setBrightness(body.brightness);
      })
      .catch(() => {})
      .finally(() => {
        brightnessInFlight = false;
      });
  }

  function onVolumeChange() {
    if (volumeInFlight || !els.volumeSlider) return;
    volumeInFlight = true;
    const level = Number(els.volumeSlider.value);
    postJson(VOLUME_URL, { level })
      .then((body) => {
        if (body && typeof body.volume === "number") setVolume(body.volume);
      })
      .catch(() => {})
      .finally(() => {
        volumeInFlight = false;
      });
  }

  function onTtsClick() {
    const resume = ttsEnabled === false;
    postJson(TTS_TRACK_URL, { track: "glasses", enabled: resume })
      .then((body) => {
        applyTtsEnabled(body && typeof body.enabled === "boolean" ? body.enabled : resume);
      })
      .catch(() => {});
  }

  function onLensDisplayModeEvent(evt) {
    const detail = evt && evt.detail;
    if (detail && typeof detail.mode === "string") setMode(detail.mode);
  }

  function isRecording() {
    const body = doc.body;
    if (!body) return false;
    const hasClass = !!(body.classList && body.classList.contains("recording"));
    const hasAttr = typeof body.hasAttribute === "function" && body.hasAttribute("data-recording");
    return hasClass || hasAttr;
  }

  function isVisible() {
    return doc.visibilityState !== "hidden";
  }

  function refreshLensOnce() {
    return refreshLensPreview({
      img: els.lensImg,
      badge: els.lensBadge,
      fetchFn: fetchAuthed,
    })
      .then((data) => {
        lastLensData = data;
        if (lightboxOpen) {
          applyLensFrame(els.lightboxImg, data);
          applyLensBadge(els.lightboxBadge, data ? data.health : null);
        }
      })
      .catch(() => {});
  }

  // Opened by clicking the strip thumbnail. Seeds instantly from the last
  // frame the shared poll loop already fetched (no flash of "no signal"
  // on open), then kicks one immediate refresh so a slightly stale
  // thumbnail heals right away instead of waiting up to pollMs.
  function openLightbox() {
    if (!els.lightboxOverlay) return;
    lightboxOpen = true;
    applyLensFrame(els.lightboxImg, lastLensData);
    applyLensBadge(els.lightboxBadge, lastLensData ? lastLensData.health : null);
    els.lightboxOverlay.style.display = "flex";
    refreshLensOnce();
  }

  function closeLightbox() {
    if (!els.lightboxOverlay) return;
    lightboxOpen = false;
    els.lightboxOverlay.style.display = "none";
  }

  function onLightboxOverlayClick(e) {
    if (e.target === els.lightboxOverlay) closeLightbox();
  }

  function onLightboxKeydown(e) {
    if (lightboxOpen && e.key === "Escape") closeLightbox();
  }

  function updatePollState() {
    const shouldPoll = isRecording() && isVisible();
    if (shouldPoll && pollHandle == null) {
      refreshLensOnce();
      pollHandle = setIntervalFn(refreshLensOnce, pollMs);
    } else if (!shouldPoll && pollHandle != null) {
      clearIntervalFn(pollHandle);
      pollHandle = null;
    }
    if (!isRecording() && lightboxOpen) {
      closeLightbox();
    }
  }

  function init() {
    if (els.segBoth) els.segBoth.addEventListener("click", onSegmentClick("both"));
    if (els.segEn) els.segEn.addEventListener("click", onSegmentClick("en"));
    if (els.segJa) els.segJa.addEventListener("click", onSegmentClick("ja"));
    if (els.ttsBtn) els.ttsBtn.addEventListener("click", onTtsClick);
    if (els.brightnessSlider) els.brightnessSlider.addEventListener("change", onBrightnessChange);
    if (els.volumeSlider) els.volumeSlider.addEventListener("change", onVolumeChange);
    if (els.lensThumb) els.lensThumb.addEventListener("click", openLightbox);
    if (els.lightboxClose) els.lightboxClose.addEventListener("click", closeLightbox);
    if (els.lightboxOverlay) els.lightboxOverlay.addEventListener("click", onLightboxOverlayClick);
    win.addEventListener("meeting-scribe:lens-display-mode", onLensDisplayModeEvent);
    doc.addEventListener("visibilitychange", updatePollState);
    doc.addEventListener("keydown", onLightboxKeydown);
    return seedInitialState().finally(updatePollState);
  }

  return {
    init,
    seedInitialState,
    setMode,
    setBrightness,
    setVolume,
    applyTtsEnabled,
    updatePollState,
    refreshLensOnce,
    isPolling: () => pollHandle != null,
    openLightbox,
    closeLightbox,
    isLightboxOpen: () => lightboxOpen,
  };
}
