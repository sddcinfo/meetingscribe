// Meeting Scribe - Meetings manager lifecycle methods.
//
// Prototype-mixin split out of meetings-manager.js to keep each module
// under the 1000-line ceiling. These methods are `Object.assign`-ed onto
// `MeetingsManager.prototype`, so `this` and every call site are
// unchanged. Method bodies are byte-identical to their former class-body
// definitions.
//
// Covers: _reopenFinalizationModal (reopen the in-flight finalize modal
// from the meetings list), deleteMeeting (confirm + DELETE), and showSetup
// (return to the new-meeting setup screen).

import { _enc } from "../lib/meeting-url.js";
import { KEYS } from "../lib/storage-keys.js";
import { state, store } from "../state.js";
import {
  closeModal,
  confirmDialog,
  showModal,
} from "./modal-system.js";
import {
  isMeetingsPanelOpen,
  toggleMeetingsPanel,
} from "./meetings-panel.js";
import { setMetricsVisible } from "./metrics-dashboard.js";
import { micWarmup } from "./mic-warmup.js";
import {
  _finalizingMeetings,
} from "./bg-finalize-toast.js";

const API = "";

export const meetingsManagerMethods = {
  _reopenFinalizationModal(meetingId) {
    if (isMeetingsPanelOpen()) toggleMeetingsPanel();

    const tracker = _finalizingMeetings.get(meetingId);
    if (!tracker) return;

    // Must stay in sync with the 6-step flow emitted by /api/meeting/stop
    // (see stopMeeting() above).
    const steps = [
      { label: 'Flushing speech recognition' },
      { label: 'Completing translations' },
      { label: 'Saving speaker data' },
      { label: 'Running full-audio diarization' },
      { label: 'Generating timeline' },
      { label: 'Generating meeting summary' },
    ];

    const card = showModal(`
      <div class="finalize-modal">
        <div class="finalize-header">
          <div class="finalize-header-content">
            <div class="finalize-pulse"></div>
            <div>
              <h3>Finalizing Meeting</h3>
              <p class="finalize-subtitle" id="finalize-subtitle">${tracker.label || 'Processing...'}</p>
            </div>
          </div>
          <button class="finalize-close" id="finalize-close-btn" title="Close">&times;</button>
        </div>
        <div class="finalize-progress-track">
          <div class="finalize-progress-fill" id="finalize-progress-fill" style="width:${Math.min(100, (tracker.step / 6) * 100)}%"></div>
        </div>
        <div class="finalize-steps" id="finalize-steps">
          ${steps.map((s, i) => `
            <div class="finalize-step${(i + 1) < tracker.step ? ' done' : (i + 1) === tracker.step ? ' active' : ''}" data-step="${i + 1}">
              <div class="step-indicator">
                <div class="step-ring">
                  <svg viewBox="0 0 20 20"><circle cx="10" cy="10" r="8" fill="none" stroke-width="1.5"/></svg>
                  <span class="step-check">&#10003;</span>
                </div>
                ${i < steps.length - 1 ? '<div class="step-connector"></div>' : ''}
              </div>
              <span class="step-label">${s.label}</span>
            </div>
          `).join('')}
        </div>
        <div class="finalize-eta" id="finalize-eta"></div>
        <div class="finalize-summary" id="finalize-summary" style="display:none"></div>
      </div>
    `, 'finalize');

    card.querySelector('#finalize-close-btn')?.addEventListener('click', () => closeModal());

    // Listen for updates via the original WS (if still alive)
    const ws = tracker.ws;
    if (ws && ws.readyState === WebSocket.OPEN) {
      const origOnMessage = ws.onmessage;
      ws.onmessage = (evt) => {
        let handled = false;
        try {
          const msg = JSON.parse(evt.data);
          if (msg.type === 'finalize_progress') {
            handled = true;
            // Server sends TWO step=6 messages: the first starts summary
            // generation (no summary field), the second carries the
            // summary and signals completion. Only the second one is
            // terminal - see the matching logic in stopMeeting().
            const isCompletion = msg.step >= 6 && (msg.summary !== undefined || msg.meeting_id);

            const pct = isCompletion ? 100 : Math.min(100, (msg.step / 6) * 100);
            const fill = card.querySelector('#finalize-progress-fill');
            if (fill) fill.style.width = `${pct}%`;

            card.querySelectorAll('.finalize-step').forEach(el => {
              const s = parseInt(el.dataset.step);
              el.classList.toggle('done', isCompletion ? true : s < msg.step);
              el.classList.toggle('active', isCompletion ? false : s === msg.step);
            });

            const subtitle = card.querySelector('#finalize-subtitle');
            if (subtitle && msg.label) subtitle.textContent = msg.label;

            const etaEl = card.querySelector('#finalize-eta');
            if (etaEl && msg.eta_seconds > 0) {
              etaEl.textContent = `Estimated ${msg.eta_seconds}s remaining`;
              etaEl.classList.add('visible');
            } else if (etaEl) {
              etaEl.classList.remove('visible');
            }

            tracker.step = msg.step;
            tracker.label = msg.label || '';

            if (isCompletion) {
              _finalizingMeetings.delete(meetingId);
              const pulse = card.querySelector('.finalize-pulse');
              if (pulse) pulse.classList.add('complete');
              if (subtitle) subtitle.textContent = 'Meeting finalized';
              if (msg.summary) this._deps._renderFinalizationSummary(msg.summary, meetingId);
            }
          }
        } catch {}
        // Keep the live-WS ingest + background-finalize toast handling the
        // original onmessage carried: this reopened-modal handler only
        // consumes finalize_progress, so anything else (transcript ingest,
        // background_finalize_progress) must still reach origOnMessage.
        // finalize_progress is NOT forwarded so the original handler's
        // completion branch can't close the shared WS out from under us.
        if (!handled && typeof origOnMessage === 'function') {
          origOnMessage.call(ws, evt);
        }
      };
    }
  },

  async deleteMeeting(meetingId) {
    const ok = await confirmDialog(
      'Delete Meeting?',
      'This will permanently delete the meeting and all its recordings, transcripts, and translations. This cannot be undone.',
    );
    if (!ok) return;
    try {
      const resp = await fetch(`${API}/api/meetings/${_enc(meetingId)}`, { method: 'DELETE' });
      if (!resp.ok) { const e = await resp.json(); console.warn('Delete failed:', e.error); return; }
      if (this.viewingMeetingId === meetingId) this.showSetup();
      this.refresh();
    } catch (err) { console.warn('Delete error:', err); }
  },

  showSetup() {
    this.viewingMeetingId = null;
    this.refresh();
    // Prime the microphone the moment the setup panel becomes visible so
    // the first chair tap captures audio instantly instead of waiting on
    // getUserMedia + AudioContext init (~500-1500 ms cold). Fire-and-forget;
    // _enrollSeat falls back to a per-call acquisition if priming hasn't
    // resolved yet (or if the user denies the permission prompt).
    micWarmup.prime();
    document.getElementById('landing-mode').style.display = 'none';
    document.getElementById('room-setup').style.display = '';
    document.getElementById('meeting-mode').style.display = 'none';
    document.getElementById('view-mode').style.display = 'none';
    document.getElementById('speaker-timeline').style.display = 'none';
    document.getElementById('meeting-summary-panel').style.display = 'none';
    setMetricsVisible(false);
    document.body.classList.remove('show-only-a', 'show-only-b', 'hide-live', 'hide-table');
    window.audioPlayer?.hide();
    store.clear();
    document.getElementById('status-line').textContent = 'Ready';
    // Reset Start button in case a previous start attempt failed
    const startBtn = document.getElementById('btn-start-meeting');
    if (startBtn) {
      startBtn.disabled = false;
      startBtn.textContent = startBtn.dataset.origText || 'Start Meeting';
    }
    // The setup screen is always bilingual. If the user is returning from
    // a mono meeting (started via the landing page's "Quick start English"
    // button), reset both dropdowns back to the server's configured default
    // pair - it's always possible to get back to a multi-language meeting
    // from here. Single-language is accessible ONLY via the landing page
    // quick-start, which bypasses this screen entirely.
    const selA = document.getElementById('lang-a-select');
    const selB = document.getElementById('lang-b-select');
    const selector = document.getElementById('language-selector');
    if (selA && selB) {
      const [defA, defB] = this._deps._defaultLanguagePair();
      const langCodes = [...selB.options].map(o => o.value).filter(Boolean);
      // Prefer server defaults; degrade to the first two distinct codes
      // the dropdowns know about if those aren't present (e.g. a very
      // restricted /api/languages response).
      const pickA = langCodes.includes(defA) ? defA : (langCodes[0] || defA);
      let pickB = langCodes.includes(defB) && defB !== pickA
        ? defB
        : (langCodes.find(v => v !== pickA) || defB);
      selA.value = pickA;
      selB.value = pickB;
      state.currentLanguagePair = `${pickA},${pickB}`;
      if (selector) selector.classList.remove('mono');
      this._deps._updateColumnHeaders();
    }
  },
};
