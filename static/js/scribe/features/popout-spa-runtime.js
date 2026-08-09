// Meeting Scribe - Pop-out window SPA runtime.
//
// The async runtime body of the pop-out SPA: boots the WebSocket
// lifecycle, slide viewer, layout wiring, terminal panel, and PiP. Split
// from `popout-spa.js` as the body of an exported `runPopoutSpa(ctx)`; its
// free variables are all module-scope (imports + `API` +
// `_updateColumnHeaders`), so `ctx` carries nothing today but stays as the
// closure channel. Invoked WITHOUT `await`, matching the original IIFE.

import { state, store } from "../state.js";
import { esc } from "../lib/escape.js";
import { _enc } from "../lib/meeting-url.js";
import {
  _speakerRegistry,
  refreshTranscriptSpeakerLabels as _refreshTranscriptSpeakerLabels,
  renameSpeaker,
} from "./speaker-registry.js";
import { ingestFromLiveWs } from "./live-session.js";
import { _renderBackgroundFinalizeToast } from "./bg-finalize-toast.js";
import { wsUrl } from "../lib/ws-proto.js";
import { installPopoutSlides } from "./popout-spa-slides.js";
import {
  _alignSlideLanguageToMeeting,
  _applyMeetingMeta,
  _applyMonolingualBody,
  _updatePopoutLangDisplay,
} from "./popout-spa-lang.js";

const API = '';

export async function runPopoutSpa(ctx) {
  const {} = ctx;
    try {
      try {
        const langResp = await fetch(`${API}/api/languages`);
        const langData = await langResp.json();
        (langData.languages || []).forEach(l => { state.languageNames[l.code] = l; });
      } catch {}

      // Check for historical meeting hash. The hash shape minted by
      // the parent admin tab is `#meeting/<id>&tabId=<uuid>` (the
      // `&tabId=…` carries terminal isolation; see popout-window.js).
      // The regex must stop at `&` so the meeting id doesn't grab
      // the `tabId=…` suffix - that produced 404s on every
      // /api/meetings/<bogus> backfill and silently broke the "open
      // popout mid-meeting → see prior transcript" path.
      const hashMatch = location.hash.match(/^#meeting\/([^&]+)/);
      // Shared mutable context threaded into the slides subsystem.
      // `S.mid` is written here (init), in the upload handler, and in
      // the reconnect / meeting_started WS paths - all sections must
      // see the same value, so it lives on `S` (not a bare `let`).
      const S = { mid: hashMatch?.[1], slideViewerEl: null, slideState: { deckId: null, total: 0, current: 0 } };
      // Test hook: lets browser regression tests assert `mid` advances
      // on meeting_started / reconnect without needing a slide nav.
      window._popoutMid = () => S.mid;

      let _bootStatus = null;
      if (!S.mid) {
        // Live mode - find active meeting
        const statusResp = await fetch(`${API}/api/status`);
        _bootStatus = await statusResp.json();
        S.mid = _bootStatus.meeting?.id;
      }
      // Tell the layout renderer whether a meeting is live so the
      // transcript empty-state text reads "Listening for speech…"
      // instead of "Start a meeting…" when audio just hasn't arrived
      // yet (common: popout opened mid-meeting, or ASR is warming up).
      try { window.PopoutLayoutRender?.setMeetingActive(!!S.mid); } catch {}

      // Boot readiness: while no meeting is live, reflect whether the backends
      // are actually warm so the kiosk shows "Warming up…" instead of
      // "Start a meeting" during the post-boot cold-start window. Prefer the
      // warmth-aware `backend_details`, falling back to the `backends` booleans
      // when only those are present (some harnesses omit the details). The
      // refresh is a bounded, self-terminating backoff watch, NOT a standing
      // /api/status poll (see tests/browser/test_popout_drops_status_poll.py):
      // it stops once ASR+translate are ready or a meeting goes live (S.mid is
      // set by the meeting_started WS path), and the WS event stream remains
      // the steady-state signal.
      const _statusReady = (d) => {
        const det = d && d.backend_details;
        if (det) return !!(det.asr && det.asr.ready && det.translate && det.translate.ready);
        const b = d && d.backends;
        return !!(b && b.asr && b.translate);
      };
      const _markSystemReady = (ready) => {
        try { window.PopoutLayoutRender?.setSystemReady(!!ready); } catch {}
      };
      let _readyWatchDone = false;
      const _watchSystemReady = (attempt) => {
        const delays = [3000, 6000, 12000, 24000, 24000];
        if (_readyWatchDone || S.mid || attempt >= delays.length) return;
        setTimeout(async () => {
          if (_readyWatchDone || S.mid) return;
          try {
            const r = await fetch(`${API}/api/status`);
            const d = r.ok ? await r.json() : {};
            if (d.meeting?.id || _statusReady(d)) { _readyWatchDone = true; _markSystemReady(true); return; }
            _markSystemReady(false);
          } catch {}
          _watchSystemReady(attempt + 1);
        }, delays[attempt]);
      };
      if (S.mid) {
        _readyWatchDone = true;
      } else {
        const _readyNow = _statusReady(_bootStatus);
        _markSystemReady(_readyNow);
        if (_readyNow) _readyWatchDone = true;
        else _watchSystemReady(0);
      }

      // Two-step backfill - fetch + apply meta now (the layout
      // renderer below needs language pair / monolingual mode to
      // size the slide pane + transcript columns correctly), but
      // STASH the events array and ingest only AFTER
      // PopoutLayoutRender.install() finishes. Why: ingest fires
      // CompactGridRenderer.update which appends rows to
      // #transcript-grid; if those rows land before install()
      // mounts the grid into its final slot inside <main>, the
      // renderer's `rootEl.textContent = ''` (popout-layout-render.js:521)
      // and the cached-panel reparenting can race the empty-state
      // paint such that the operator sees "Listening for speech…"
      // even though rows ARE in the cached element. Deferring the
      // ingest until the layout is fully wired closes that race.
      let _pendingBackfillEvents = null;
      if (S.mid) {
        try {
          const meetResp = await fetch(`${API}/api/meetings/${_enc(S.mid)}`);
          const meetData = await meetResp.json();
          _applyMeetingMeta(meetData.meta);
          if (Array.isArray(meetData.events)) {
            _pendingBackfillEvents = meetData.events;
          }
        } catch (err) {
          console.warn('[popout] initial meeting backfill fetch failed:', err);
        }
      } else if (document.body.dataset.role === 'kiosk') {
        // Standalone kiosk cold start: seed columns from the configured
        // default profile (e.g. EN/JA); a live meeting_started overrides.
        try {
          const kr = await fetch(`${API}/api/kiosk/settings`);
          const ks = kr.ok ? await kr.json() : {};
          const pair = ks.default_language_pair;
          if (Array.isArray(pair) && pair.length) _applyMeetingMeta({ language_pair: pair });
        } catch {}
      }

      _applyMonolingualBody();

      // Reusable: update the popout language label + toggle button text
      // from `state.currentLanguagePair`. Called on init AND on every refresh
      // poll, so the popout picks up a meeting-language change (e.g.
      // user picked Dutch but the popout was opened pre-meeting and was
      // showing the default ja↔en pair).
      _updatePopoutLangDisplay();

      // Meeting lifecycle + metadata changes flow through dedicated
      // WS events:
      // * meeting_started / meeting_stopped / meeting_cancelled -
      // handled in the WS message switch below.
      // * meeting_meta_changed - emitted by ws/admin.py
      // `_set_language_pair` when the admin tab edits the pair
      // mid-meeting.
      // * WS reconnect - the open handler re-applies meta from
      // /api/meetings/{liveMid} after fetching status once.

      _alignSlideLanguageToMeeting();

      // Persistent meeting PIN in the popout header. QR codes are
      // gone and the SSID is open, so the 4-digit appliance PIN
      // ("1618") is the only join-hint the operator needs and it
      // is shown continuously, in-meeting and idle.
      let _popoutLastPin = null;
      async function refreshPopoutPin(retries = 15, delayMs = 2000) {
        try {
          const resp = await fetch(`${API}/api/public/appliance-info`);
          if (!resp.ok) {
            if (retries > 0) setTimeout(() => refreshPopoutPin(retries - 1, delayMs), delayMs);
            return;
          }
          const data = await resp.json();
          const pin = data.appliance_pin || '';
          if (!pin || pin === _popoutLastPin) return;
          _popoutLastPin = pin;
          const target = document.getElementById('popout-qr');
          if (target) {
            target.classList.add('popout-meeting-pin');
            target.innerHTML = `
              <span class="popout-meeting-pin-label">Meeting ID</span>
              <span class="popout-meeting-pin-value">${esc(pin)}</span>
            `;
          }
        } catch (pinErr) {
          console.warn('Popout PIN load failed:', pinErr);
          if (retries > 0) setTimeout(() => refreshPopoutPin(retries - 1, delayMs), delayMs);
        }
      }
      refreshPopoutPin();
      // Periodic consistency poll: factory_reset rotates the
      // appliance_id, so the PIN can change without a tab reload.
      setInterval(() => refreshPopoutPin(0, 0), 10000);

      // ── Terminal panel ───────────────────────────────────────
      // Lazy-load the ~750KB xterm.js bundle only on first toggle so the
      // popout's initial paint isn't paying for a feature nobody's using yet.
      let _terminalPanel = null;
      let _terminalPanelLoading = null;
      async function _ensureTerminalPanel() {
        if (_terminalPanel) return _terminalPanel;
        if (_terminalPanelLoading) return _terminalPanelLoading;
        _terminalPanelLoading = (async () => {
          if (!window.TerminalPanel) {
            await new Promise((resolve, reject) => {
              const s = document.createElement('script');
              s.src = '/static/js/terminal-panel.js?v=2';
              s.async = false;
              s.onload = resolve;
              s.onerror = () => reject(new Error('terminal-panel.js failed to load'));
              document.head.appendChild(s);
            });
          }
          _terminalPanel = new window.TerminalPanel({
            apiBase: API,
            wsBase: API.replace(/^http/, 'ws'),
          });
          await _terminalPanel.mount();
          window._terminalPanel = _terminalPanel;   // pin for console inspection
          return _terminalPanel;
        })();
        try {
          return await _terminalPanelLoading;
        } finally {
          _terminalPanelLoading = null;
        }
      }

      // ── Popout layout wiring ──────────────────────────────────
      // Replaces the previous Term-button-only flow. The layout picker is
      // now the authoritative control: presets decide which of transcript
      // / slides / terminal are visible. Each panel's cached root element
      // gets re-parented (never rebuilt) as the user swaps presets.
      async function _ensureTerminalPanelRoot() {
        const p = await _ensureTerminalPanel();
        // The panel builds its own `.terminal-panel` root inside mount();
        // we just surface it to the registry. The panel's initial
        // insertBefore in mount() also drops it into the DOM - the
        // layout renderer will take over on first render.
        if (p._root && !p._root.isConnected) {
          // Panel was mounted but detached (e.g., mid-render). Nothing to do.
        }
        p.show();                         // ensures visible state is tracked
        return p._root;
      }

      function _ensureTranscriptRoot() {
        return document.getElementById('transcript-grid');
      }

      function _ensureSlideViewerRoot() {
        S.ensureSlideViewer();
        return S.slideViewerEl;
      }

      if (window.PopoutPanelRegistry && window.PopoutLayoutRender) {
        const PPR = window.PopoutPanelRegistry;
        PPR.register('transcript', {
          ensure: _ensureTranscriptRoot,
          notifyResize: () => { /* CompactGridRenderer reflows via its own ResizeObserver */ },
        });
        PPR.register('slides', {
          ensure: _ensureSlideViewerRoot,
          notifyResize: () => {
            // Let any sizing listener (_autoSizeSlidePane) recompute.
            try { window.dispatchEvent(new Event('resize')); } catch {}
          },
        });
        PPR.register('terminal', {
          ensure: _ensureTerminalPanelRoot,
          notifyResize: () => {
            if (window._terminalPanel && typeof window._terminalPanel._scheduleRefit === 'function') {
              window._terminalPanel._scheduleRefit();
            }
          },
        });

        const main = document.querySelector('main');
        const S = window.PopoutLayoutStorage;
        const P = window.PopoutLayoutPresets;
        let _layoutState = S.load();

        // Sync the picker selectbox with the loaded/current preset.
        const picker = document.getElementById('popout-layout-picker');
        function _syncPicker() {
          if (!picker) return;
          // A user-edited tree needs a 'custom' option present.
          const hasCustom = [...picker.options].some(o => o.value === 'custom');
          if (_layoutState.preset === 'custom' && !hasCustom) {
            const opt = document.createElement('option');
            opt.value = 'custom';
            opt.textContent = 'Custom';
            picker.appendChild(opt);
          }
          picker.value = _layoutState.preset;
        }
        _syncPicker();

        async function _applyPreset(slug, { skipRender = false } = {}) {
          if (!P.PRESET_ORDER.includes(slug)) return;
          _layoutState = S.setPreset(_layoutState, slug);
          _syncPicker();
          if (!skipRender) {
            try {
              await window.PopoutLayoutRender.renderLayout(main, _layoutState);
            } catch (err) {
              console.warn('[popout-layout] render failed', err);
            }
            // Re-size the slide pane to the new layout's geometry -
            // switching from Translate → Presentation otherwise
            // leaves the slide thumbnail at its prior tiny height
            // until the next image-load event fires. Best-effort;
            // the autosize bails if no image has loaded yet.
            try {
              if (typeof S.autoSizeSlidePane === 'function') {
                requestAnimationFrame(() => S.autoSizeSlidePane());
              }
            } catch {}
          }
        }

        if (picker) {
          picker.addEventListener('change', () => _applyPreset(picker.value));
        }

        // Keyboard: Ctrl+Shift+L cycles; Ctrl+Shift+1..6 jumps; Ctrl+Shift+T toggles terminal.
        document.addEventListener('keydown', async (e) => {
          if (!e.ctrlKey || !e.shiftKey) return;
          if (e.key === 'L' || e.key === 'l') {
            e.preventDefault();
            const order = P.PRESET_ORDER;
            const next = order[(order.indexOf(_layoutState.preset) + (e.altKey ? -1 : 1) + order.length) % order.length];
            await _applyPreset(next);
            return;
          }
          if (/^[1-6]$/.test(e.key)) {
            e.preventDefault();
            const slug = P.PRESET_ORDER[parseInt(e.key, 10) - 1];
            if (slug) await _applyPreset(slug);
            return;
          }
          if (e.key === 'T' || e.key === 't') {
            e.preventDefault();
            const hasTerm = P.hasTerminal(_layoutState.preset);
            const next = hasTerm ? _layoutState.lastNoTermPreset : _layoutState.lastTermPreset;
            await _applyPreset(next || (hasTerm ? 'translator' : 'triple'));
          }
        });

        // Live availability: the app flips slide availability based on
        // meeting/deck lifecycle. Seed with current state and update on
        // every slide-state change our broadcast dispatcher already handles.
        const availNow = {
          transcript: true,
          slides:     !!(window._slideState && window._slideState.deckId),
          terminal:   true,
        };
        window.PopoutLayoutRender.install(main, _layoutState, availNow, {
          // Edit-menu + drag-drop commit mutations → renderer calls this
          // so the picker + local state closure stay in sync.
          onStateChange: (next) => {
            _layoutState = next;
            _syncPicker();
          },
        });

        // Re-export current state so we can update ratios on commit.
        window._popoutLayoutState = () => _layoutState;
        // Expose preset switching so the slide-upload handler (outside
        // this closure) can auto-promote the user from a slide-less
        // preset (translate / terminal) into Presentation on upload.
        window._popoutApplyPreset = _applyPreset;
      }

      // Drain any backfill events stashed before install(). The
      // grid is now mounted in its final DOM slot, the layout
      // renderer's MutationObserver is wired, and the empty-state
      // evaluator has run once - so each store.ingest below appends
      // a row that the renderer immediately notices and the
      // "Listening for speech…" placeholder clears.
      if (Array.isArray(_pendingBackfillEvents) && _pendingBackfillEvents.length > 0) {
        const _backfillEvents = _pendingBackfillEvents;
        _pendingBackfillEvents = null;
        const _gridEl = document.getElementById('transcript-grid');
        const _before = _gridEl?.children?.length ?? -1;
        for (const event of _backfillEvents) {
          try { store.ingest(event); } catch {}
        }
        const _after = _gridEl?.children?.length ?? -1;
        try {
          console.log('[popout-backfill]', {
            events_received: _backfillEvents.length,
            grid_children_before: _before,
            grid_children_after: _after,
            grid_parent_id: _gridEl?.parentElement?.id || _gridEl?.parentElement?.className || null,
          });
        } catch {}
        // Belt-and-suspenders #1: synchronous custom-event nudge so
        // any panel that hasn't installed a MutationObserver yet
        // still re-paints the empty state.
        try { window.dispatchEvent(new CustomEvent('popout-layout:resize')); } catch {}
        // Belt-and-suspenders #2: re-ingest after the next paint
        // tick. If the layout renderer's `rootEl.textContent = ''`
        // wipe races our first ingest in a way that leaves the
        // cached grid detached without rows, the re-ingest after
        // rAF guarantees the rows land in the live DOM. SegmentStore
        // is idempotent on (segment_id, revision) so the re-ingest
        // is a no-op if the first one stuck.
        requestAnimationFrame(() => {
          const _gridAfter = document.getElementById('transcript-grid');
          const _liveCount = _gridAfter?.children?.length ?? 0;
          if (_liveCount > 0 || _backfillEvents.length === 0) {
            try { console.log('[popout-backfill] post-rAF live grid OK', { live_children: _liveCount }); } catch {}
            return;
          }
          try {
            console.warn(
              '[popout-backfill] post-rAF grid empty despite ingest - re-ingesting as recovery',
              { events: _backfillEvents.length, store_size: store.count }
            );
          } catch {}
          // The store has the segments but the renderer never
          // appended (or the layout wipe detached them). Wipe the
          // store and re-ingest from scratch.
          try { store.clear(); } catch {}
          for (const event of _backfillEvents) {
            try { store.ingest(event); } catch {}
          }
          try { window.dispatchEvent(new CustomEvent('popout-layout:resize')); } catch {}
        });
      } else {
        try {
          console.log('[popout-install]', {
            grid_children: document.getElementById('transcript-grid')?.children?.length ?? -1,
            had_pending_events: false,
          });
        } catch {}
      }

      // ── Slide upload handler ─────────────────────────────────

      // ── Slide-viewer subsystem ───────────────────────────────
      // The entire slide surface (viewer DOM, nav, rendering, deck
      // switcher, WS handling, upload, restore-on-reload) lives in a
      // sibling module to keep this file under the per-file line
      // budget. It shares `S` (mid + slideViewerEl + slideState) and
      // publishes its cross-boundary callables back onto `S`. This
      // call also runs `_restoreSlideState()` internally - same
      // position the inline slide block held.
      installPopoutSlides(S);

      // The layout renderer emits popout-layout:resize after every
      // successful render (preset switch, breakpoint cross, etc.).
      // Tap that signal to re-size the slide pane - without this the
      // restored deck stays at its 40vh default until the operator
      // navigates or resizes the window.
      window.addEventListener('popout-layout:resize', () => {
        if (typeof S.autoSizeSlidePane === 'function') {
          requestAnimationFrame(() => S.autoSizeSlidePane());
        }
      });

      // The float (Document PiP) launcher + settings now live on the MAIN
      // admin control bar (float-controls.bootstrap.js + pip-float.js); the
      // pop-out no longer hosts them.

      // Connect view WS for live updates. We subscribe when either:
      // - No hash (normal live-mode popout from the active meeting), OR
      // - The hash-pinned meeting IS the currently-recording one
      // (user opened the popout from a review-mode "Live" button on
      // the live meeting - same meeting, just a different entry
      // point). The previous "if (!hashMatch)" guard left that case
      // replay-only, so the popout appeared frozen after the initial
      // fetch. The WS broadcasts events for whichever meeting is
      // currently `current_meeting` server-side, so connecting when
      // mid matches that is always safe.
      let _shouldConnectWs = !hashMatch;
      if (hashMatch) {
        try {
          const s = await fetch(`${API}/api/status`);
          if (s.ok) {
            const sd = await s.json();
            if (sd?.meeting?.id && sd.meeting.id === S.mid) _shouldConnectWs = true;
          }
        } catch {}
      }
      if (_shouldConnectWs) {
        // Track which meeting the popout is currently rendering. When a
        // new meeting starts (the live current_meeting becomes a
        // different id than what we've been ingesting for), wipe the
        // store + grid so we don't show prior meeting's transcript
        // mixed with the new one. This is the popout-side counterpart
        // of the AudioPipeline's cancel handling - popout doesn't have
        // an audio WS so it must do the cleanup itself.
        let _popoutCurrentMeetingId = S.mid || null;
        function _resetPopoutMeetingState(nextMid) {
          try { store.clear(); } catch {}
          try {
            if (window._gridRenderer) window._gridRenderer._clear(true);
          } catch {}
          // Slide deck reference + viewer DOM: a fresh meeting must
          // not inherit the prior meeting's original-side OR
          // translated-side slide images, deck picker, or page
          // counter. Without this, switching to Presentation right
          // after meeting_started shows last meeting's deck instead
          // of the "click to upload" empty hint.
          try { S.slideState = { deckId: null, total: 0, current: 0 }; } catch {}
          try {
            if (S.slideViewerEl) {
              S.slideViewerEl.style.display = 'none';
              const origContainer = S.slideViewerEl.querySelector('#sv-orig-container');
              if (origContainer) origContainer.innerHTML = '';
              const transImg = S.slideViewerEl.querySelector('#sv-trans');
              if (transImg) { transImg.removeAttribute('src'); transImg.style.display = ''; }
              const transStatus = S.slideViewerEl.querySelector('#sv-trans-status');
              if (transStatus) transStatus.style.display = 'none';
              const label = S.slideViewerEl.querySelector('#sv-label');
              if (label) label.textContent = '';
              const progress = S.slideViewerEl.querySelector('#sv-progress');
              if (progress) progress.textContent = '';
              const deckPicker = S.slideViewerEl.querySelector('#sv-deck-picker');
              if (deckPicker) { deckPicker.style.display = 'none'; deckPicker.innerHTML = ''; }
            }
          } catch {}
          // Drop the slides availability flag so when the user later
          // picks Presentation, _isPanelEmpty('slides') returns true
          // and the empty-state upload hint renders instead of a
          // mounted-but-stale slide viewer.
          try {
            window.dispatchEvent(new CustomEvent('popout-availability:change', {
              detail: { slides: false },
            }));
          } catch {}
          _popoutCurrentMeetingId = nextMid || null;
        }

        // Connection-status pill in the popout header so the user can
        // see when the WS drops/reconnects rather than silently going
        // stale. Tinted dot next to the meeting title.
        const _popoutDot = document.querySelector('.popout-dot');
        function _setConnState(state) {
          if (!_popoutDot) return;
          _popoutDot.dataset.connState = state;  // open | connecting | down
          _popoutDot.title = (
            state === 'open' ? 'Live - connected to server' :
            state === 'connecting' ? 'Reconnecting…' :
            'Disconnected - retrying'
          );
        }

        // Auto-reconnect with exponential backoff. Fires after every
        // close/error event. Without this, a server restart left the
        // popout silently stale forever - user had to manually refresh.
        // Backoff caps at 30s; resets to 1s on each successful open.
        let _viewWs = null;
        let _viewKeepAlive = null;
        let _viewReconnectDelay = 1000;
        let _viewReconnectTimer = null;
        let _viewClosed = false;  // user-intentional close (e.g. tab unload)

        // (Stalled-translation watchdog removed 2026-05-27 - the
        // yellow pill it surfaced was too aggressive: it fired on
        // any natural silence in the room and overlapped the
        // layout-mode picker in the popout header. The fundamental
        // signal - "ws connection state" - is already covered by
        // the connection dot in the same header. If we re-add this
        // later, it must dock OUT OF the header strip, default to
        // a much higher threshold, and auto-dismiss on the next
        // segment without operator intervention.)
        let _lastSegmentAt = Date.now();  // still stamped for future use
        async function _stallRefetch() {
          const liveMid = S.mid;
          if (!liveMid) return false;
          try {
            const r = await fetch(`${API}/api/meetings/${_enc(liveMid)}`);
            if (!r.ok) return false;
            const md = await r.json();
            const beforeCount = store.count;
            if (md.events) {
              for (const ev of md.events) {
                try { store.ingest(ev); } catch {}
              }
            }
            return store.count > beforeCount;
          } catch { return false; }
        }

        function _scheduleViewReconnect() {
          if (_viewReconnectTimer || _viewClosed) return;
          const delay = _viewReconnectDelay;
          _viewReconnectDelay = Math.min(_viewReconnectDelay * 2, 30000);
          _setConnState('connecting');
          _viewReconnectTimer = setTimeout(() => {
            _viewReconnectTimer = null;
            _connectViewWs();
          }, delay);
        }

        function _connectViewWs() {
          if (_viewClosed) return;
          if (_viewWs && (
            _viewWs.readyState === WebSocket.OPEN ||
            _viewWs.readyState === WebSocket.CONNECTING
          )) return;

          _setConnState('connecting');
          let ws;
          try {
            ws = new WebSocket(wsUrl("/api/ws/view"));
          } catch (e) {
            console.warn('[popout] WS construct failed, will retry:', e);
            _scheduleViewReconnect();
            return;
          }
          _viewWs = ws;

          ws.addEventListener('open', () => {
            _viewReconnectDelay = 1000;
            _setConnState('open');
            _lastSegmentAt = Date.now();
            // After a reconnect, replay missed segments from the
            // current meeting (if any) so the user doesn't sit
            // looking at a frozen transcript until the next utterance
            // arrives. Best-effort - failure here is non-fatal.
            (async () => {
              try {
                const sresp = await fetch(`${API}/api/status`);
                const sd = await sresp.json();
                const liveMid = sd?.meeting?.id;
                // Update transcript empty-state copy based on whether
                // a meeting is recording at reconnect time.
                try { window.PopoutLayoutRender?.setMeetingActive(!!liveMid); } catch {}
                if (!liveMid) return;
                if (_popoutCurrentMeetingId && _popoutCurrentMeetingId !== liveMid) {
                  _resetPopoutMeetingState(liveMid);
                }
                if (!_popoutCurrentMeetingId) _popoutCurrentMeetingId = liveMid;
                // Advance outer `mid` so post-reconnect slide flows
                // target the right meeting. Same rationale as the
                // meeting_started handler.
                S.mid = liveMid;
                const r = await fetch(`${API}/api/meetings/${_enc(liveMid)}`);
                if (!r.ok) return;
                const md = await r.json();
                // Re-apply meta in case the language pair changed
                // during the disconnect window.
                try { _applyMeetingMeta(md?.meta); } catch {}
                if (md.events) {
                  for (const ev of md.events) {
                    try { store.ingest(ev); } catch {}
                  }
                }
              } catch {}
            })();
          });

          ws.addEventListener('close', () => {
            if (_viewKeepAlive) { clearInterval(_viewKeepAlive); _viewKeepAlive = null; }
            _setConnState('down');
            _scheduleViewReconnect();
          });

          ws.addEventListener('error', () => {
            // Browser will fire close after error - handler above takes
            // care of reconnect scheduling.
          });

          ws.addEventListener('message', (evt) => {
            try {
              const msg = JSON.parse(evt.data);
              // Meeting-lifecycle resets - clear stale transcript/state
              // before any new events flow in.
              if (
                msg.type === 'meeting_stopped' ||
                msg.type === 'meeting_cancelled'
              ) {
                _resetPopoutMeetingState(null);
                // Flip the transcript empty-state copy back to
                // "Start a meeting to begin live transcription…"
                // - the layout renderer keys off this flag in
                // popout-layout-render.js:_emptyTextFor().
                try { window.PopoutLayoutRender?.setMeetingActive(false); } catch {}
                // Drop data-recording / recording so the kiosk idle splash
                // returns (symmetric to the meeting_started block below).
                // Without it the HDMI kiosk stuck on the empty transcript
                // view after the first meeting ended.
                try { document.body.removeAttribute('data-recording'); document.body.classList.remove('recording'); } catch {}
                return;
              }
              // meeting_started fires when the operator hits Start; the
              // popout (and HDMI kiosk mirror) clear any content left
              // over from the previous meeting. Preserve the operator's
              // chosen layout preset (Translate / Presentation /
              // Triple) - forcibly resetting to "translate" was the
              // source of the "translation stopped" perception when
              // someone started a new meeting from within the
              // Presentation preset: the slides slot vanished and they
              // read it as a hang.
              if (msg.type === 'meeting_started') {
                _resetPopoutMeetingState(msg.meeting_id || null);
                _lastSegmentAt = Date.now();
                // Advance the outer `mid` so downstream slide / nav
                // flows that read it directly (slide-fetch URLs,
                // _restoreSlideState) target the live meeting instead
                // of the previous one. Previously the 5s /api/status
                // poll was the only thing updating `mid` mid-session.
                if (msg.meeting_id) S.mid = msg.meeting_id;
                // Apply meta from the WS event so the column headers,
                // popout-lang label, A/B toggle, monolingual body class,
                // and slide-language selector match the new meeting's
                // language pair without needing a follow-up fetch.
                // _applyMeetingMeta also runs the English-only-default
                // reconciler (sets lang-mode to whichever side is EN
                // unless the operator has explicitly clicked Both/A/B).
                try { _applyMeetingMeta(msg); } catch {}
                // Flip the transcript empty-state copy to the
                // "Listening for speech…" form.
                try { window.PopoutLayoutRender?.setMeetingActive(true); } catch {}
                // Kiosk idle splash fade: hide via the body cascade by
                // toggling data-recording. The CSS in _state.css already
                // hides the splash when body[data-role="kiosk"] also has
                // data-recording set.
                try {
                  document.body.setAttribute('data-recording', '');
                  document.body.classList.add('recording');
                } catch {}
                return;
              }
              // Detect meeting_id rollover on any event that carries
              // one (the server stamps most events with meeting_id).
              const evMid = msg.meeting_id || msg.meetingId || null;
              if (evMid && _popoutCurrentMeetingId && evMid !== _popoutCurrentMeetingId) {
                _resetPopoutMeetingState(evMid);
              } else if (evMid && !_popoutCurrentMeetingId) {
                _popoutCurrentMeetingId = evMid;
              }

              // ── Per-type cascade ────────────────────────────────
              // Every server-emitted control type MUST have a named branch
              // here. The catch-all `default` at the bottom funnels into
              // a counter + dev-mode warning so drift surfaces in the JS
              // handler-coverage test (tests/js/ws-event-handler-coverage.test.mjs).
              // Explicit no-ops are encoded as `/* noop */ break;` so the
              // intent is visible to readers.
              switch (msg.type) {
                case 'meeting_meta_changed':
                  // Live mid-meeting metadata edit (today: only
                  // `set_language_pair` via admin WS). Re-apply the
                  // language-derived UI without polling /api/status.
                  try { _applyMeetingMeta(msg); } catch {}
                  break;
                case 'speaker_rename':
                  if (msg.cluster_id != null) {
                    renameSpeaker(msg.cluster_id, msg.display_name);
                    _refreshTranscriptSpeakerLabels();
                  }
                  break;
                case 'speaker_remap':
                  // Server collapsed cluster_ids when diarize centroids
                  // merged. Update the speaker registry so retired ids
                  // don't linger as ghost names in the popout transcript.
                  if (msg.renames && typeof msg.renames === 'object') {
                    for (const [retiredStr, survivor] of Object.entries(msg.renames)) {
                      const retired = parseInt(retiredStr, 10);
                      if (!Number.isFinite(retired)) continue;
                      const survivorEntry = _speakerRegistry.clusters.get(survivor);
                      const retiredEntry = _speakerRegistry.clusters.get(retired);
                      if (retiredEntry && survivorEntry && retiredEntry.displayName && !survivorEntry.displayName) {
                        survivorEntry.displayName = retiredEntry.displayName;
                      }
                      _speakerRegistry.clusters.delete(retired);
                    }
                    _refreshTranscriptSpeakerLabels();
                  }
                  break;
                case 'speaker_pulse':
                  /* noop in popout - no seat strip to pulse */
                  break;
                case 'lens_display_mode_changed':
                  /* noop in popout - the display-only filter changes the
                     physical glasses lens, not this transcript view. Named
                     so the frame never funnels into ingestFromLiveWs. */
                  break;
                case 'glasses_brightness_changed':
                case 'glasses_volume_changed':
                  /* noop in popout - sidecar-consumed glasses control
                     frames (view_client acts on them), not transcript
                     data. Named so they never funnel into ingestFromLiveWs. */
                  break;
                case 'presentation_mode_changed':
                  /* noop in popout - presentation mode drives the on-box
                     glasses display sidecar, not this transcript view.
                     Named so the frame never funnels into ingestFromLiveWs. */
                  break;
                case 'seat_update':
                case 'speaker_assignment':
                case 'speaker_correction':
                case 'room_layout_update':
                case 'summary_regenerated':
                case 'transcript_revision':
                case 'interpretation_status':
                case 'bt_status':
                  /* noop in popout - these surface in the admin view */
                  break;
                case 'meeting_warning':
                case 'meeting_warning_cleared':
                case 'audio_drift':
                case 'finalize_progress':
                  // Intentionally not surfaced in popout UI today (admin
                  // owns these pills); listed so the cascade is exhaustive
                  // and the handler-coverage gate stays green.
                  /* noop */
                  break;
                case 'background_finalize_progress':
                  // Phase B's progress channel - mounts a corner toast
                  // for the meeting whose finalize is running in the
                  // background after Stop. Inert in popout view today;
                  // the admin tab handler below renders the visible toast.
                  _renderBackgroundFinalizeToast(msg);
                  break;
                case 'slide_change':
                case 'slide_deck_changed':
                case 'slide_partial_ready':
                case 'slide_job_progress':
                case 'slide_notes_ready':
                  // slide_notes_ready is a notes-extraction auto-heal
                  // signal - the admin slide-bar handles it through
                  // the scribe-ws-message bus; popout-side it's a noop
                  // inside _handleSlideWsEvent. Routed through the
                  // same dispatcher to satisfy the handler-coverage
                  // contract (every slide_* must hit the slide handler).
                  S.handleSlideWsEvent(msg);
                  break;
                case undefined:
                  // No `type` field → it's a TranscriptEvent (segment carrier).
                  // Stamp the watchdog so we know translation is flowing.
                  if (msg && msg.segment_id) _lastSegmentAt = Date.now();
                  ingestFromLiveWs(msg);
                  break;
                default:
                  // Unknown control type - surface in dev-mode counter
                  // so the JS handler-coverage test detects drift, AND
                  // log so a maintainer notices in the browser console.
                  if (window.__test_msg_log) {
                    window.__test_unhandled_count = (window.__test_unhandled_count || 0) + 1;
                    window.__test_unhandled_types = window.__test_unhandled_types || new Set();
                    window.__test_unhandled_types.add(msg.type);
                  }
                  console.warn('popout WS: unhandled event type', msg.type, msg);
                  // DELIBERATELY do NOT call ingestFromLiveWs(msg) - that
                  // was the bug class: control events being funnelled into
                  // SegmentStore.ingest with segment_id=undefined.
                  break;
              }
            } catch {}
          });

          _viewKeepAlive = setInterval(() => {
            if (ws.readyState === WebSocket.OPEN) {
              try { ws.send('ping'); } catch {}
            } else {
              clearInterval(_viewKeepAlive);
              _viewKeepAlive = null;
            }
          }, 30000);
        }

        // Close cleanly on tab unload so the server doesn't keep a
        // dead client around for the silence-watchdog grace window.
        window.addEventListener('beforeunload', () => {
          _viewClosed = true;
          if (_viewWs && _viewWs.readyState === WebSocket.OPEN) {
            try { _viewWs.close(1000, 'page-unload'); } catch {}
          }
        });

        // A backgrounded popout window throttles the backoff timer, so after
        // the WS drops (server 45s ping-timeout) it can sit "Disconnected -
        // retrying" long after the user returns, looking frozen. On refocus,
        // cancel the throttled backoff and reconnect immediately (the open
        // handler then replays any missed segments).
        function _viewReconnectNow() {
          if (_viewClosed || document.visibilityState !== 'visible') return;
          if (_viewWs && (
            _viewWs.readyState === WebSocket.OPEN ||
            _viewWs.readyState === WebSocket.CONNECTING
          )) return;
          if (_viewReconnectTimer) { clearTimeout(_viewReconnectTimer); _viewReconnectTimer = null; }
          _viewReconnectDelay = 1000;
          _connectViewWs();
        }
        document.addEventListener('visibilitychange', _viewReconnectNow);
        window.addEventListener('focus', _viewReconnectNow);

        _connectViewWs();
      }
    } catch (e) { console.error('Pop-out init error:', e); }
}
