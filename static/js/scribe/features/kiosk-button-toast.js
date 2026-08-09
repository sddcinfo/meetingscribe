// Meeting Scribe - HDMI kiosk button-press toast + privacy badge.
//
// Replaces the removed spoken (TTS) button feedback. On the kiosk screen
// we poll the narrow ``/api/kiosk/speakerphone-state`` projection and,
// when a NEW button press lands, flash a transient on-screen confirmation
// derived from the press OUTCOME (ok / rejected / failed) plus the
// resolved post-action state - so a failed start never shows a false
// "Recording started". Also drives the persistent "ephemeral / not saved"
// privacy badge from the ``privacy_mode`` flag.
//
// Pure module: no top-level side effects. The bootstrap counterpart wires
// the poll loop (gated on ``body[data-role="kiosk"]``).

const API = "";
const TOAST_VISIBLE_MS = 2200;

let _lastPressAt = null; // epoch seconds of the press we last rendered
let _primed = false; // skip the press that already existed on first poll
let _hideTimer = null;

function _label(lang) {
  if (!lang || lang === "all") return "Both languages";
  return String(lang).toUpperCase();
}

// Map an outcome-aware press record + current state to toast copy.
// Returns ``{ kind: "ok"|"error", text }`` or ``null`` to show nothing.
export function messageForPress(lastPress, interp, meeting, opts = {}) {
  if (!lastPress) return null;
  const { action, status, reason } = lastPress;
  if (status === "failed") {
    return { kind: "error", text: reason ? `Couldn't apply - ${reason}` : "Action failed" };
  }
  if (status === "rejected") {
    return { kind: "error", text: reason || "Change rejected" };
  }
  switch (action) {
    case "tts_on":
      // Warn instead of a false "TTS on" when it cannot actually play: no
      // audio sink configured (nothing comes out), or no meeting language
      // pair (nothing to translate into).
      if (opts.ttsNoSink) {
        return { kind: "error", text: "TTS on, but no audio output set" };
      }
      if (opts.languagesDegraded) {
        return { kind: "error", text: "TTS on, but no meeting languages set" };
      }
      return { kind: "ok", text: "TTS on" };
    case "tts_off":
      return { kind: "ok", text: "TTS off" };
    case "tts_cycle":
      return { kind: "ok", text: `Output: ${_label(interp.room_tts_language)}` };
    case "interpretation_toggle":
      return {
        kind: "ok",
        text: interp.enabled ? "Interpretation on" : "Interpretation off",
      };
    case "meeting_record_toggle":
      return {
        kind: "ok",
        text: meeting.recording ? "Recording started" : "Recording stopped",
      };
    case "mic_mute_toggle":
      return {
        kind: "ok",
        text: interp.mic_muted ? "Microphone muted" : "Microphone on",
      };
    default:
      // noop or unknown action - nothing to confirm.
      return null;
  }
}

function _showToast(msg) {
  const el = document.getElementById("kiosk-button-toast");
  if (!el || !msg) return;
  el.textContent = msg.text;
  el.classList.toggle("is-error", msg.kind === "error");
  el.classList.add("is-visible");
  if (_hideTimer) clearTimeout(_hideTimer);
  _hideTimer = setTimeout(() => el.classList.remove("is-visible"), TOAST_VISIBLE_MS);
}

function _updatePrivacyBadge(privacyMode) {
  const badge = document.getElementById("kiosk-privacy-badge");
  if (!badge) return;
  badge.hidden = !privacyMode;
}

export async function pollKioskButtonState() {
  let state;
  try {
    const r = await fetch(`${API}/api/kiosk/speakerphone-state`);
    if (!r.ok) return;
    state = await r.json();
  } catch {
    return; // transient / no kiosk auth yet - retry next tick
  }

  _updatePrivacyBadge(Boolean(state.privacy_mode));

  const lp = state.last_press;
  const at = lp && typeof lp.at === "number" ? lp.at : null;
  // First successful poll: adopt the current press time without showing
  // a toast, so a press from before the screen loaded doesn't flash.
  if (!_primed) {
    _primed = true;
    _lastPressAt = at;
    return;
  }
  if (at == null || at === _lastPressAt) return;
  _lastPressAt = at;
  _showToast(
    messageForPress(lp, state.interpretation || {}, state.meeting || {}, {
      languagesDegraded: Boolean(state.languages_degraded),
      ttsNoSink: Boolean(state.tts_no_sink),
    }),
  );
}
