// Meeting Scribe - RoomSetup live/enrollment runtime mixin.
//
// Prototype-mixin split out of room-setup.js (which grew past the
// 1000-line module ceiling). These are RoomSetup methods covering the
// seat-enrollment voice-capture flow, layout persistence/load, the
// hint + empty-state overlay, and the meeting-start / table-strip
// rendering paths. They are merged onto RoomSetup.prototype via
// Object.assign in room-setup.js, so `this` and every call site stay
// identical to when these lived in the class body.
//
// Bare references to _openSpeakerRenameModal / showSpeakerModal /
// findSpeakerSegments resolve from global scope exactly as before -
// they were never module imports in the original file.

import { _enc } from "../lib/meeting-url.js";
import { esc } from "../lib/escape.js";
import { formatTime } from "../lib/time-format.js";
import { getSpeakerColor, SPEAKER_COLORS } from "../lib/speaker-palette.js";
import { CompactGridRenderer } from "./compact-grid.js";
import { micWarmup } from "./mic-warmup.js";
import { getAllSpeakers } from "./speaker-registry.js";

const API = "";

export const roomSetupMethods = {
  // ── Seat actions ────────────────────────────────────

  async _seatAction(seat) {
    // Chair tap → always start voice enrollment. The name label handles
    // name-only edits on its own click path. Tapping an already-enrolled
    // chair re-enrolls (overwrites) so a user who mis-captured can retry
    // without finding a separate "re-enroll" button.
    this._enrollSeat(seat);
  },

  async _enrollSeat(seat) {
    // Dynamic-length enrollment: record continuously, probe the server for
    // a self-stated name every ~1.2s, and stop as soon as the name is
    // detected (or the user clicks the seat again, or we hit the safety
    // ceiling). Replaces the old fixed 2s capture.
    const nameLabel = seat.element.querySelector('.seat-name-label');
    const statusLabel = seat.element.querySelector('.seat-status-label');
    const pf = seat.element.querySelector('.progress-fill');
    const circ = 2 * Math.PI * 34;
    // Probe early and often. Detection latency is dominated by ASR round-trip
    // (~300-500 ms on GB10), so a 500 ms probe interval naturally throttles
    // to back-to-back probes without overlap. First probe at 1000 ms gives
    // enough audio for a self-introduction in any language (Japanese names
    // like "私は田中です" need ~1s minimum for ASR to produce usable text;
    // the server's detect-name endpoint requires ≥0.8s / 25600 bytes).
    // MAX_MS is a safety ceiling - a silent mic can't hang the UI.
    const MIN_MS = 1000;
    const MAX_MS = 15000;
    const PROBE_INTERVAL_MS = 500;

    seat.element.classList.remove('enrolled');
    seat.element.classList.add('enrolling');
    nameLabel.textContent = 'Say your name...';
    statusLabel.textContent = 'listening';
    pf.style.strokeDashoffset = circ;

    // Manual-stop: clicking the seat while enrolling finalizes immediately
    // with whatever's been captured so far. Bind once, and clear on exit.
    //
    // The seat is started from a pointerup handler on .seat-avatar. The
    // browser then dispatches a *synthetic click* on the same element right
    // after pointerup. Without a guard, that synthetic click hits the
    // capture-phase stopHandler we register here and sets manualStop=true on
    // the very first 100 ms loop tick, so enrollment ends instantly. Ignore
    // any click that lands within the first 400 ms - that is comfortably
    // longer than the synthetic-click delay but well below the time it would
    // take a user to deliberately tap the seat a second time to abort.
    let manualStop = false;
    const stopArmedAt = performance.now() + 400;
    const stopHandler = (e) => {
      if (performance.now() < stopArmedAt) return;
      e.stopPropagation();
      manualStop = true;
    };
    seat.element.addEventListener('click', stopHandler, { capture: true });

    // Reuse the warmed-up mic when available so the user gets instant capture
    // instead of waiting ~500-1500 ms for getUserMedia + AudioContext boot.
    // Falls back to a one-shot acquisition if priming hasn't completed yet
    // (e.g. very fast click before the warm-up promise resolved).
    let proc = null;
    let usedWarmup = false;
    let localAc = null;
    let localStream = null;
    let localSource = null;
    if (micWarmup.primed) {
      usedWarmup = true;
      if (micWarmup.ac.state === 'suspended') {
        try { await micWarmup.ac.resume(); } catch {}
      }
    }
    const acRef = () => usedWarmup ? micWarmup.ac : localAc;
    const sourceRef = () => usedWarmup ? micWarmup.source : localSource;

    const chunks = [];
    // Build an Int16 PCM buffer from the accumulated Float32 chunks at 16kHz
    const buildPcm16 = () => {
      const totLen = chunks.reduce((s, c) => s + c.length, 0);
      if (!totLen) return new Int16Array(0);
      const full = new Float32Array(totLen);
      let off = 0;
      for (const c of chunks) { full.set(c, off); off += c.length; }
      const ratio = acRef().sampleRate / 16000;
      const outLen = Math.floor(totLen / ratio);
      const a16k = new Float32Array(outLen);
      for (let i = 0; i < outLen; i++) a16k[i] = full[Math.min(Math.floor(i * ratio), totLen - 1)];
      const s16 = new Int16Array(outLen);
      for (let i = 0; i < outLen; i++) {
        const v = Math.max(-1, Math.min(1, a16k[i]));
        s16[i] = v < 0 ? v * 32768 : v * 32767;
      }
      return s16;
    };

    try {
      if (!usedWarmup) {
        localStream = await navigator.mediaDevices.getUserMedia({ audio: true });
        localAc = new AudioContext();
        if (localAc.state === 'suspended') await localAc.resume();
        localSource = localAc.createMediaStreamSource(localStream);
      }
      proc = acRef().createScriptProcessor(4096, 1, 1);
      const startedAt = performance.now();
      proc.onaudioprocess = e => {
        chunks.push(new Float32Array(e.inputBuffer.getChannelData(0)));
        const elMs = performance.now() - startedAt;
        // Ring fill: grows toward MAX_MS, resetting visually when name lands
        pf.style.strokeDashoffset = circ * (1 - Math.min(1, elMs / MAX_MS));
      };
      sourceRef().connect(proc);
      proc.connect(acRef().destination);

      // Probe loop - runs concurrently with capture. As soon as the probe
      // returns a name, we paint the chair with that name *immediately* and
      // wake the loop via a Promise so the user sees instant feedback rather
      // than waiting for the next 100 ms tick.
      let detectedName = null;
      let lastProbeAt = 0;
      let probeInFlight = false;
      let wakeLoop;
      const wakePromise = () => new Promise(r => { wakeLoop = r; });
      let waiter = wakePromise();
      const sleep = (ms) => new Promise(r => setTimeout(r, ms));

      const onNameDetected = (name) => {
        if (detectedName) return;
        detectedName = name;
        // Instant feedback - paint the chair before we even stop the mic so
        // the user knows we heard them. Final classes/state get applied below
        // after the embedding extraction returns.
        nameLabel.textContent = name;
        statusLabel.textContent = 'captured';
        pf.style.strokeDashoffset = 0;
        if (wakeLoop) wakeLoop();
      };

      while (!manualStop && !detectedName) {
        const elMs = performance.now() - startedAt;
        if (elMs >= MAX_MS) break;

        if (elMs >= MIN_MS && !probeInFlight && (elMs - lastProbeAt) >= PROBE_INTERVAL_MS) {
          probeInFlight = true;
          lastProbeAt = elMs;
          const s16 = buildPcm16();
          statusLabel.textContent = `${(elMs / 1000).toFixed(1)}s · listening`;
          (async () => {
            try {
              const resp = await fetch(`${API}/api/room/enroll/detect-name`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/octet-stream' },
                body: s16.buffer,
              });
              if (resp.ok) {
                const j = await resp.json();
                if (j.name) onNameDetected(j.name);
              }
            } catch {}
            probeInFlight = false;
            if (wakeLoop) wakeLoop();
          })();
        } else if (!detectedName) {
          statusLabel.textContent = `${(elMs / 1000).toFixed(1)}s · listening`;
        }
        // Wake on probe completion or after 100 ms, whichever comes first.
        await Promise.race([waiter, sleep(100)]);
        waiter = wakePromise();
      }

      // Stop capture. Detach the ScriptProcessor but leave the warmed-up
      // mic stream + AudioContext alive so the next chair tap is also
      // instant. Local (non-warm-up) resources are torn down in `finally`.
      try { proc.disconnect(); } catch {}
      try { sourceRef()?.disconnect(proc); } catch {}

      const s16final = buildPcm16();
      if (s16final.length < 16000) {
        // <1s captured - abort rather than poison the embedding store
        throw new Error('Too short');
      }

      // If we already painted a detected name, leave it visible during the
      // embedding extraction instead of flashing "Processing..." over it.
      if (!detectedName) {
        nameLabel.textContent = 'Processing...';
        statusLabel.textContent = '';
      } else {
        statusLabel.textContent = 'saving voice…';
      }
      // If we already have a name from the probe, pin it so the final
      // enrollment call doesn't re-run ASR unnecessarily.
      const q = detectedName ? `?name=${encodeURIComponent(detectedName)}` : '';
      const resp = await fetch(`${API}/api/room/enroll${q}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/octet-stream' },
        body: s16final.buffer,
      });
      if (!resp.ok) throw new Error((await resp.json()).error || 'Failed');
      const result = await resp.json();
      seat.enrolled = true;
      seat.enrollmentId = result.enrollment_id;
      seat.name = result.name;
      seat.element.classList.remove('enrolling');
      seat.element.classList.add('enrolled');
      nameLabel.textContent = result.name;
      nameLabel.title = 'Click to edit name';
      nameLabel.style.cursor = 'pointer';
      // The persistent click-to-edit listener was attached in _renderSeat;
      // no need to re-add here.
      statusLabel.textContent = 'Enrolled';
      pf.style.strokeDashoffset = 0;
    } catch (err) {
      nameLabel.textContent = 'Tap to retry';
      statusLabel.textContent = err.message || 'Error';
      seat.element.classList.remove('enrolling');
      pf.style.strokeDashoffset = circ;
      // Error paths must release any lingering media resources
      try { proc?.disconnect(); } catch {}
      try { sourceRef()?.disconnect(); } catch {}
    } finally {
      seat.element.removeEventListener('click', stopHandler, { capture: true });
      // Tear down the local fallback resources only - leave the warm-up
      // singleton alive so the next chair tap is also instant.
      if (!usedWarmup) {
        try { localSource?.disconnect(); } catch {}
        if (localStream) localStream.getTracks().forEach(t => t.stop());
        if (localAc && localAc.state !== 'closed') {
          try { await localAc.close(); } catch {}
        }
      }
    }
    this._updateHint();
    this._persistLayout();
  },

  _editName(seat) {
    const lbl = seat.element.querySelector('.seat-name-label');
    const cur = seat.name || '';
    const inp = document.createElement('input');
    inp.className = 'seat-name-input';
    inp.value = cur;
    inp.placeholder = 'Enter name';
    inp.maxLength = 20;
    lbl.replaceWith(inp);
    inp.focus();
    if (cur) inp.select();
    let cancelled = false;
    const fin = () => {
      const nm = cancelled ? cur : (inp.value.trim() || cur);
      seat.name = nm;
      // Promote the seat to "set up" when a name is entered on a previously
      // blank chair - matches the old modal's "Just enter a name" path.
      if (nm && !seat.enrolled) {
        seat.enrolled = true;
        seat.element.classList.add('enrolled');
        const status = seat.element.querySelector('.seat-status-label');
        if (status) status.textContent = 'Named';
      }
      const l = document.createElement('span');
      l.className = 'seat-name-label';
      l.textContent = nm || 'Click chair to enroll';
      l.title = nm ? 'Click to edit name' : 'Click chair to enroll voice';
      l.style.cursor = 'pointer';
      l.addEventListener('click', (e) => {
        e.stopPropagation();
        this._editName(seat);
      });
      inp.replaceWith(l);
      if (seat.enrollmentId && nm && nm !== cur) {
        fetch(`${API}/api/room/enroll/rename?id=${seat.enrollmentId}&name=${encodeURIComponent(nm)}`, { method: 'POST' }).catch(() => {});
      }
      this._updateHint();
      this._persistLayout();
    };
    inp.addEventListener('blur', fin);
    inp.addEventListener('keydown', e => {
      if (e.key === 'Enter') inp.blur();
      if (e.key === 'Escape') { cancelled = true; inp.blur(); }
    });
  },

  // ── Persist / Load ─────────────────────────────────

  _persistLayout() {
    clearTimeout(this._persistTimer);
    this._persistTimer = setTimeout(() => {
      const body = {
        preset: this.preset,
        tables: this.tables.map(t => ({
          table_id: t.tableId, x: +t.x.toFixed(1), y: +t.y.toFixed(1),
          width: +t.width.toFixed(1), height: +t.height.toFixed(1),
          border_radius: +t.borderRadius.toFixed(1), label: t.label || '',
        })),
        seats: this.seats.map(s => ({
          seat_id: s.seatId, x: +s.x.toFixed(1), y: +s.y.toFixed(1),
          enrollment_id: s.enrollmentId || null, speaker_name: s.name || '',
        })),
      };
      // In live/review mode, persist to the meeting's room.json.
      // In setup mode, persist to the session draft.
      const url = (this.mode === 'live' || this.mode === 'review') && this.meetingId
        ? `${API}/api/meetings/${_enc(this.meetingId)}/room/layout`
        : `${API}/api/room/layout`;
      fetch(url, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }).catch(() => {});
    }, 300);
  },

  async _loadLayout() {
    try {
      const resp = await fetch(`${API}/api/room/layout`);
      const data = await resp.json();
      if (data.tables?.length > 0 || data.seats?.length > 0) {
        this.preset = data.preset || 'boardroom';
        document.querySelectorAll('.preset-btn').forEach(b => b.classList.toggle('active', b.dataset.preset === this.preset));
        (data.tables || []).forEach(t => {
          const table = { tableId: t.table_id, x: t.x, y: t.y, width: t.width, height: t.height, borderRadius: t.border_radius, label: t.label || '', element: null };
          this.tables.push(table); this._renderTable(table); this._applyTable(table);
        });
        (data.seats || []).forEach(s => {
          const seat = { seatId: s.seat_id, x: s.x, y: s.y, name: s.speaker_name || '', enrolled: !!s.enrollment_id, enrollmentId: s.enrollment_id || null, element: null };
          this.seats.push(seat); this._renderSeat(seat); this._applySeat(seat);
        });
      } else {
        // Empty canvas by default - user adds a table/preset or starts directly
        this.preset = '';
        document.querySelectorAll('.preset-btn').forEach(b => b.classList.remove('active'));
      }
    } catch {
      this.preset = '';
      document.querySelectorAll('.preset-btn').forEach(b => b.classList.remove('active'));
    }
    this._updateHint();
  },

  _updateHint() {
    const en = this.seats.filter(s => s.enrolled).length, tot = this.seats.length;
    this.btnStart.disabled = false; // Always allow starting
    if (tot === 0 && this.tables.length === 0) {
      this.hintEl.textContent = 'Click Start Meeting, or pick a layout / add seats first';
    }
    else if (tot === 0) { this.hintEl.textContent = 'Add seats or start directly'; }
    else if (en === tot) { this.hintEl.textContent = 'All enrolled - ready to start'; }
    else if (en > 0) { this.hintEl.textContent = `${en}/${tot} enrolled - click seats to set up, or start now`; }
    else { this.hintEl.textContent = 'Click seats to enroll, or start meeting now'; }
    this._updateEmptyOverlay();
  },

  _updateEmptyOverlay() {
    if (!this.canvas) return;
    const isEmpty = this.tables.length === 0 && this.seats.length === 0;
    let overlay = this.canvas.querySelector('.canvas-empty-overlay');

    if (!isEmpty) {
      overlay?.remove();
      return;
    }
    if (overlay) return; // Already present

    overlay = document.createElement('div');
    overlay.className = 'canvas-empty-overlay';
    overlay.innerHTML = `
      <div class="empty-title">Start with a layout</div>
      <div class="empty-sub">Pick a preset, add a table, or start an empty meeting</div>
      <div class="empty-actions">
        <button class="empty-btn" data-action="rectangle" title="Conference table">
          <svg width="26" height="18" viewBox="0 0 18 12" fill="none" stroke="currentColor" stroke-width="1.2"><rect x="1" y="1" width="16" height="10" rx="1.5"/></svg>
          <span>Conference</span>
        </button>
        <button class="empty-btn" data-action="round" title="Round table">
          <svg width="22" height="22" viewBox="0 0 14 14" fill="none" stroke="currentColor" stroke-width="1.2"><circle cx="7" cy="7" r="6"/></svg>
          <span>Round</span>
        </button>
        <button class="empty-btn" data-action="boardroom" title="Oval boardroom">
          <svg width="26" height="18" viewBox="0 0 18 12" fill="none" stroke="currentColor" stroke-width="1.2"><ellipse cx="9" cy="6" rx="8" ry="5"/></svg>
          <span>Boardroom</span>
        </button>
        <button class="empty-btn" data-action="add-table" title="Add a single table">
          <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"><rect x="3" y="6" width="18" height="12" rx="3"/><path d="M12 10v4M10 12h4"/></svg>
          <span>+ Table</span>
        </button>
        <button class="empty-btn" data-action="add-seat" title="Add a single seat">
          <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6"><circle cx="12" cy="8" r="4"/><path d="M4 21v-1a8 8 0 0 1 16 0v1"/></svg>
          <span>+ Seat</span>
        </button>
        <button class="empty-btn empty-btn-primary" data-action="start-empty" title="Start without a layout">
          <svg width="20" height="20" viewBox="0 0 24 24" fill="currentColor"><polygon points="5,3 19,12 5,21"/></svg>
          <span>Start Empty</span>
        </button>
      </div>
    `;
    overlay.querySelectorAll('.empty-btn').forEach(btn => {
      btn.addEventListener('click', (e) => {
        e.stopPropagation();
        const action = btn.dataset.action;
        if (action === 'add-table') {
          // Use the bulk add so the shared seat-count input applies
          // regardless of whether the user clicked here or in the footer.
          const input = document.getElementById('seat-count-input');
          let n = parseInt(input?.value, 10);
          if (!Number.isFinite(n) || n < 0) n = 0;
          if (n > 20) n = 20;
          this.addTableWithSeats(n);
        } else if (action === 'add-seat') {
          this.addSeatAtCenter();
        } else if (action === 'start-empty') {
          // Hard-reset the room layout: even though startMeeting()
          // adds the body.hide-table class, any tables/seats the
          // user laid down before opening the empty-state overlay
          // are still in this.tables / this.seats and would render
          // into the meeting-table-strip the moment the user toggles
          // the Table button on. "Start Empty" should mean what it
          // says - there is no room to remember. Clearing here is
          // the explicit, defensive form of "no virtual table".
          this.tables = [];
          this.seats = [];
          this.startMeeting();
        } else {
          this.applyPreset(action);
        }
      });
    });
    this.canvas.appendChild(overlay);
  },

  async startMeeting() {
    // Mark the fresh-start window BEFORE the async start POST. The
    // reconciler's shared transport predicate reads
    // _startInitiatedByThisTab (set via claimOwnership after the POST
    // returns) but `body.starting` is the sibling signal that keeps
    // navigation guards / reconcile's rehydration branch inert until
    // body.recording is set.
    document.body.classList.add('starting');

    // Transition to meeting mode. #landing-mode is hidden unconditionally
    // here (in addition to room-setup / view-mode) so a mid-start click
    // on Home never leaves landing visible on top of a running meeting.
    document.getElementById('landing-mode').style.display = 'none';
    document.getElementById('room-setup').style.display = 'none';
    document.getElementById('view-mode').style.display = 'none';
    document.getElementById('meeting-mode').style.display = '';
    document.getElementById('control-bar').style.display = '';
    document.body.classList.add('meeting-active');

    // NOTE: ``hide-table`` is intentionally NOT applied here - the
    // fresh-meeting cleanup inside ``startRecording`` (search "Wipe
    // layout overlays from the previous meeting") explicitly removes
    // hide-table along with the rest of the layout body classes to
    // prevent inheritance from a previous session. Adding it here
    // would be wiped milliseconds later. We apply it AFTER
    // startRecording returns instead - see the post-await block
    // below. The 2026-05-07 "virtual table is still there when
    // starting an empty meeting" report was this exact race.

    document.getElementById('speaker-timeline').style.display = 'none';
    document.getElementById('player-bar').style.display = 'none';
    window.audioPlayer?.hide();

    // Render miniature table strip (hidden by default via hide-table class,
    // but rendered so it's instantly ready when the user toggles it on)
    this._renderTableStrip();

    // Initialize transcript column renderers (global subscription handles delivery)
    window._gridRenderer = new CompactGridRenderer(document.getElementById("transcript-grid"), null, formatTime);

    try {
      await this._deps.startRecording(false);
      // Success signal: startRecording adds body.recording on success
      // and swallows its own errors via its catch block. Only claim
      // ownership when we can observe that class - that's the one
      // reliable indicator a real recorder pipeline is now up on this
      // tab. (window.current_meeting_id may be stale from a previous
      // start if the current attempt failed without clearing it.)
      if (document.body.classList.contains('recording')
       && window.current_meeting_id
       && this._deps.getReconciler()) {
        this._deps.getReconciler().claimOwnership(window.current_meeting_id);
      }
      // Apply hide-table AFTER the fresh-meeting cleanup inside
      // startRecording has run (it removes hide-table along with the
      // other layout overlays to prevent inheritance from a previous
      // meeting). Virtual table stays hidden by default on new meetings.
      if (document.body.classList.contains('recording')) {
        document.body.classList.add('hide-table');
      }
    } finally {
      // Bulletproof button restore: even if startRecording threw after
      // advancing past the sync try/catch in the outer click handler,
      // this block always clears .starting. If the start succeeded we
      // are now in body.recording; if it failed, startRecording's own
      // catch block has rolled the meeting-mode UI back to room-setup.
      document.body.classList.remove('starting');
      if (this.btnStart) {
        this.btnStart.disabled = false;
        this.btnStart.textContent = this.btnStart.dataset.origText || 'Start Meeting';
      }
    }
  },

  _renderTableStrip() {
    const strip = document.getElementById('meeting-table-strip');
    strip.innerHTML = '';

    // Create an inner container that matches the setup canvas aspect ratio,
    // then scale it to fit the strip. This keeps proportions identical.
    const inner = document.createElement('div');
    inner.className = 'strip-inner';
    strip.appendChild(inner);

    for (const t of this.tables) {
      const el = document.createElement('div');
      el.className = 'strip-table';
      el.style.left = `${t.x}%`;
      el.style.top = `${t.y}%`;
      el.style.width = `${t.width}%`;
      el.style.height = `${t.height}%`;
      el.style.borderRadius = `${t.borderRadius}%`;
      inner.appendChild(el);
    }

    // SEAT RENDERING - two modes:
    //
    // 1. Active meeting: overlay detected speakers (from _speakerRegistry)
    // onto the layout seats in first-seen order. Falls back to design-time
    // placeholder names if no speakers are detected yet.
    //
    // 2. Design-time (setup mode): use the layout's own seat data as-is.
    const inMeeting = document.body.classList.contains('recording')
                   || document.body.classList.contains('meeting-active');
    const detected = inMeeting ? getAllSpeakers() : [];

    // Make sure we have enough seat SLOTS for every detected speaker -
    // if detection finds 6 speakers but the layout only has 4, we still
    // show all 6 by overflowing into synthesized positions.
    const layoutSeats = this.seats;
    const totalSlots = Math.max(layoutSeats.length, detected.length);

    for (let i = 0; i < totalSlots; i++) {
      const layoutSeat = layoutSeats[i];
      const detectedSpeaker = detected[i];

      // Position: prefer layout seat coords; overflow speakers get
      // auto-positioned along the bottom edge.
      let x, y;
      if (layoutSeat) {
        x = layoutSeat.x;
        y = layoutSeat.y;
      } else {
        const overflow = i - layoutSeats.length;
        x = 10 + (overflow * 18) % 80;
        y = 88;
      }

      // Seat content: detected speaker (if active meeting) else layout name
      const clusterId = detectedSpeaker?.clusterId ?? null;
      const seqIndex = detectedSpeaker?.seqIndex ?? (i + 1);
      const nameFromSpeaker = detectedSpeaker?.displayName;
      const nameFromLayout = layoutSeat?.name;
      const displayName = nameFromSpeaker || nameFromLayout || '';
      // A seat is considered "enrolled" (has a real human name) when the
      // display name isn't the fallback "Speaker N" pattern. Layout
      // enrollment is older design-time state; we also honor it.
      const hasRealName = displayName && !/^Speaker\s+\d+$/i.test(displayName.trim());
      const isEnrolled = layoutSeat?.enrolled || hasRealName;
      // design-time: no cluster_id yet - fall back to seat index colour
      const color = clusterId != null ? getSpeakerColor(clusterId) : SPEAKER_COLORS[i % SPEAKER_COLORS.length];

      const el = document.createElement('div');
      el.className = `strip-seat${isEnrolled ? ' enrolled' : ''}${detectedSpeaker ? ' detected' : ''}`;
      el.dataset.speakerId = String(i);
      if (clusterId != null) el.dataset.clusterId = String(clusterId);
      el.style.left = `${x}%`;
      el.style.top = `${y}%`;
      el.style.setProperty('--seat-color', color);

      const hoverHint = detectedSpeaker
        ? (isEnrolled
            ? `Click to rename ${displayName}`
            : `Click to name Speaker ${seqIndex}`)
        : 'Click to edit seat';
      el.title = hoverHint;

      // Use the seq index as the avatar number so the seat matches the
      // "Speaker 1 / 2 / 3" naming in the transcript. Name label is
      // always rendered: the CSS adds a "tap to name" hint when empty.
      el.innerHTML = `<span class="strip-seat-num">${seqIndex}</span>` +
        `<span class="strip-seat-name">${hasRealName ? esc(displayName) : ''}</span>`;

      el.addEventListener('click', () => {
        if (detectedSpeaker) {
          // Active-meeting path: open rename modal tied to cluster_id
          _openSpeakerRenameModal(clusterId, displayName, color);
        } else {
          // Design-time or historical fallback
          const seatName = layoutSeat?.name || `Speaker ${i+1}`;
          showSpeakerModal(seatName, color,
            findSpeakerSegments(seatName), window._gridRenderer?._meetingId);
        }
      });
      inner.appendChild(el);
    }
  }
};
