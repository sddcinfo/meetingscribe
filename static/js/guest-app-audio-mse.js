// guest-app-audio-mse.js - companion classic script for guest-app.js
//
// Plain classic script (NO import/export): shares one global scope with
// guest-app.js. Loaded by static/guest.html via a classic <script src=...>
// tag IMMEDIATELY BEFORE guest-app.js so these top-level function
// declarations exist in global scope before guest-app.js runs its
// top-level execution (event listeners, poll()).
//
// Contains ONLY pure declarations (the guest audio-out WebSocket connect
// path, the MSE/SourceBuffer lifecycle, and the visibility-resume health
// check). No top-level side effects. The globals these functions read
// (_guestAudioWs, _guestUseMse, _diag, WS_PROTO, etc.) and the functions
// that call back into guest-app.js (_playGuestAudio, _scheduleGuestReconnect
// lives here, _guestConnect, etc.) all resolve at call time, after both
// scripts have loaded.

function _guestConnect() {
  if (_guestIntentionalStop) return;
  try {
    _guestAudioWs = new WebSocket(`${WS_PROTO}//${WS_HOST}/api/ws/audio-out`);
  } catch (e) {
    _diag.lastErr = `ws ctor: ${e.message}`;
    _scheduleGuestReconnect();
    return;
  }
  _guestAudioWs.binaryType = 'arraybuffer';
  _guestAudioWs.onopen = () => {
    _guestReconnectAttempts = 0;
    // Explicitly negotiate wav-pcm so we skip the server's grace
    // window default (legacy cached clients still work because the
    // server defaults to wav-pcm after the grace anyway).
    _guestAudioWs.send(JSON.stringify({ type: 'set_format', format: 'wav-pcm' }));
    _guestAudioWs.send(JSON.stringify({ type: 'set_language', language: _guestActiveLang }));
    _guestAudioWs.send(JSON.stringify({ type: 'set_mode', mode: _guestActiveMode }));
  };
  _guestAudioWs.onmessage = (evt) => {
    if (typeof evt.data === 'string') {
      // Consume the format_ack so it doesn't show up as "unknown msg
      // type" in diag. Legacy clients don't need to act on it.
      try {
        const msg = JSON.parse(evt.data);
        if (msg && msg.type === 'format_ack') {
          _guestFormatAcked = true;
          _diag.formatAcked = true;
        }
      } catch (e) { /* ignore */ }
      return;
    }
    if (evt.data instanceof ArrayBuffer) {
      _diag.bytesIn += evt.data.byteLength;
      _diag.blobsIn++;
      _guestAudioQueue.push(evt.data);
      if (!_guestAudioPlaying) _playGuestAudio();
    } else if (evt.data instanceof Blob) {
      _diag.lastErr = 'binaryType arrived as Blob - converting';
      evt.data.arrayBuffer().then((ab) => {
        _diag.bytesIn += ab.byteLength;
        _diag.blobsIn++;
        _guestAudioQueue.push(ab);
        if (!_guestAudioPlaying) _playGuestAudio();
      });
    } else {
      _diag.lastErr = `unknown msg type: ${typeof evt.data}`;
    }
    _diagRender();
  };
  _guestAudioWs.onerror = () => { _diag.lastErr = 'ws error'; _diagRender(); };
  _guestAudioWs.onclose = (e) => {
    _diag.lastErr = `ws close ${e?.code || ''}`;
    _diagRender();
    _scheduleGuestReconnect();
  };
}

// ── MSE: MediaSource + SourceBuffer lifecycle ─────────────────────────

function _buildMediaSource(audioEl) {
  // Creates a fresh MediaSource and attaches it to the <audio> element.
  // MUST run inside the tap gesture (on first tap) OR during a reconnect
  // initiated from a still-primed audio session - the silent keeper
  // keeps the page's audio session alive so the reconnect path doesn't
  // need a new user gesture.
  const MseCtor = window.ManagedMediaSource || window.MediaSource;
  _guestMediaSource = new MseCtor();
  audioEl.src = URL.createObjectURL(_guestMediaSource);
  _guestMseInitAppended = false;
  _guestAppendQueue = [];
  _guestSbBusy = false;
  _guestFormatAcked = false;
  _guestMediaSource.addEventListener('sourceopen', () => {
    try {
      _guestSourceBuffer = _guestMediaSource.addSourceBuffer(
        'audio/mp4; codecs="mp4a.40.2"'
      );
      _guestSourceBuffer.mode = 'sequence';
      _guestSourceBuffer.addEventListener('updateend', _onSourceBufferUpdateEnd);
      _guestSourceBuffer.addEventListener('error', (ev) => {
        _diag.lastErr = 'source_buffer error';
      });
      _mseDrainQueue();
    } catch (e) {
      _diag.lastErr = `addSourceBuffer: ${e.message}`;
    }
  }, { once: true });
}

function _teardownMediaSource() {
  if (_guestSourceBuffer) {
    try { _guestSourceBuffer.abort(); } catch (e) {}
    _guestSourceBuffer = null;
  }
  if (_guestMediaSource) {
    try {
      if (_guestMediaSource.readyState === 'open') _guestMediaSource.endOfStream();
    } catch (e) {}
    _guestMediaSource = null;
  }
  try {
    const audioEl = document.getElementById('guest-audio-el');
    if (audioEl && audioEl.src) {
      URL.revokeObjectURL(audioEl.src);
      audioEl.removeAttribute('src');
      audioEl.load();
    }
  } catch (e) {}
  _guestAppendQueue = [];
  _guestMseInitAppended = false;
  _guestSbBusy = false;
  _guestFormatAcked = false;
}

function _guestConnectMse() {
  // WS lifecycle for the MSE path. Rebuilds the MediaSource on
  // reconnect (the silent keeper stays alive so no new tap is needed).
  if (_guestIntentionalStop) return;
  const audioEl = document.getElementById('guest-audio-el');

  // If a reconnect fired while the old MediaSource is still around,
  // tear it down first - the server will send a fresh init segment
  // from a fresh encoder, which is incompatible with the existing
  // SourceBuffer timeline.
  if (_guestMediaSource) {
    _teardownMediaSource();
  }
  _buildMediaSource(audioEl);

  try {
    _guestAudioWs = new WebSocket(`${WS_PROTO}//${WS_HOST}/api/ws/audio-out`);
  } catch (e) {
    _diag.lastErr = `ws ctor: ${e.message}`;
    _scheduleGuestReconnect();
    return;
  }
  _guestAudioWs.binaryType = 'arraybuffer';
  _guestAudioWs.onopen = () => {
    _guestReconnectAttempts = 0;
    try {
      _guestAudioWs.send(JSON.stringify({ type: 'set_format', format: 'mse-fmp4-aac' }));
      _guestAudioWs.send(JSON.stringify({ type: 'set_language', language: _guestActiveLang }));
      _guestAudioWs.send(JSON.stringify({ type: 'set_mode', mode: _guestActiveMode }));
    } catch (e) {
      _diag.lastErr = `ws send handshake: ${e.message}`;
    }
  };
  _guestAudioWs.onmessage = _mseOnMessage;
  _guestAudioWs.onerror = () => { _diag.lastErr = 'ws error'; _diagRender(); };
  _guestAudioWs.onclose = _mseOnClose;
  // Reconnect path: ensure the <audio> element is still playing.
  // On the first tap it was already started; on reconnect we need
  // another play() call because .src changed.
  try {
    const p = audioEl.play();
    if (p && typeof p.catch === 'function') {
      p.catch((e) => { _diag.lastErr = `audio.play on reconnect: ${e.message}`; });
    }
  } catch (e) { /* ignore */ }
}

function _mseOnMessage(evt) {
  if (typeof evt.data === 'string') {
    try {
      const msg = JSON.parse(evt.data);
      if (msg && msg.type === 'format_ack' && msg.format === 'mse-fmp4-aac') {
        _guestFormatAcked = true;
        _diag.formatAcked = true;
      }
    } catch (e) { /* ignore malformed text */ }
    return;
  }
  if (!(evt.data instanceof ArrayBuffer)) {
    // Some browsers arrive with Blob even after binaryType='arraybuffer'.
    if (evt.data instanceof Blob) {
      evt.data.arrayBuffer().then((ab) => _mseOnMessage({ data: ab }));
    }
    return;
  }
  if (!_guestFormatAcked) {
    _diag.lastErr = 'binary frame before format_ack - server bug, dropped';
    return;
  }
  const view = new Uint8Array(evt.data);
  if (view.length < 2) {
    _diag.lastErr = `runt frame (${view.length}B)`;
    return;
  }
  const frameType = view[0];
  const payload = view.subarray(1);
  _diag.bytesIn += payload.length;
  _diag.blobsIn++;
  if (frameType === 0x49) {
    // Init segment ('I'). A fresh init on a SourceBuffer that already
    // has one means a new generation after reconnect - _mseOnClose
    // should have cleared _guestMseInitAppended first. Defensive drop
    // if it didn't.
    if (_guestMseInitAppended) {
      _diag.lastErr = 'duplicate init frame, dropped';
      return;
    }
    _guestMseInitAppended = true;
    _guestAppendQueue.unshift(payload);     // init goes to the FRONT
  } else if (frameType === 0x46) {
    _guestAppendQueue.push(payload);
  } else {
    _diag.lastErr = `unknown frame type 0x${frameType.toString(16)}`;
    return;
  }
  _mseDrainQueue();
}

function _onSourceBufferUpdateEnd() {
  // Sole owner of _guestSbBusy = false + re-entry into the drain loop.
  // Do NOT wire any other listener to updateend - the state machine
  // is defined in exactly one place.
  _guestSbBusy = false;
  _mseDrainQueue();
}

function _resolveLiveTarget(sb, ct) {
  // Returns { kind, start, end } for the buffered range relative to
  // currentTime. Handles all four states: live, forward (gap with a
  // range after ct), behind (all ranges before ct), none. Used by
  // _mseDrainQueue to make the right trim/seek decisions regardless
  // of whether playback is inside or between buffered regions.
  if (!sb.buffered || sb.buffered.length === 0) {
    return { kind: 'none', start: 0, end: 0 };
  }
  let forward = null, behind = null;
  for (let i = 0; i < sb.buffered.length; i++) {
    const s = sb.buffered.start(i);
    const e = sb.buffered.end(i);
    if (ct >= s && ct <= e) return { kind: 'live', start: s, end: e };
    if (s > ct && (forward === null || s < forward.start)) forward = { start: s, end: e };
    if (e < ct && (behind === null || e > behind.end))    behind  = { start: s, end: e };
  }
  if (forward) return { kind: 'forward', start: forward.start, end: forward.end };
  if (behind)  return { kind: 'behind',  start: behind.start,  end: behind.end };
  return { kind: 'none', start: 0, end: 0 };
}

function _mseDrainQueue() {
  if (!_guestSourceBuffer || _guestSourceBuffer.updating || _guestSbBusy) return;

  const audioEl = document.getElementById('guest-audio-el');
  if (!audioEl) return;
  const ct = audioEl.currentTime;
  const target = _resolveLiveTarget(_guestSourceBuffer, ct);

  // IMPORTANT: live-target resolution + gap-seek MUST run on every
  // updateend, even when the queue is empty. Otherwise the single-
  // fragment-resume case stays stalled: a long gap, one resumed
  // append lands, updateend fires, queue is empty - early return
  // would strand playback in the gap until another fragment arrives.
  // Resolving the target BEFORE the queue-empty guard means the seek
  // into the forward range happens as soon as it's visible.

  // STEP 1: trim ranges FULLY behind the rolling window (works for
  // every target kind - we only touch ranges uncontroversially old).
  for (let i = _guestSourceBuffer.buffered.length - 1; i >= 0; i--) {
    const s = _guestSourceBuffer.buffered.start(i);
    const e = _guestSourceBuffer.buffered.end(i);
    if (e < ct - _MSE_MAX_BUFFERED_S - 0.5) {
      try {
        _guestSbBusy = true;
        _guestSourceBuffer.remove(s, e);
        return;                              // updateend → re-enter
      } catch (err) { _guestSbBusy = false; }
    }
  }

  // STEP 2: target-state branches.
  if (target.kind === 'live') {
    if (target.start < ct - _MSE_MAX_BUFFERED_S - 0.5) {
      try {
        _guestSbBusy = true;
        _guestSourceBuffer.remove(target.start, ct - _MSE_MAX_BUFFERED_S);
        return;
      } catch (err) { _guestSbBusy = false; }
    }
    if (target.end - ct > _MSE_RE_ANCHOR_S) {
      audioEl.currentTime = target.end - 1.0;
    }
  } else if (target.kind === 'forward') {
    // currentTime is in a gap. The nearest forward range is where
    // live audio is sitting; jump into it so playback resumes.
    audioEl.currentTime = target.start + 0.05;
  } else if (target.kind === 'behind') {
    if (ct - target.end > 2.0) {
      _diag.lastErr = `behind-only drift=${(ct - target.end).toFixed(1)}s`;
    }
  }
  // target.kind === 'none' - first append hasn't happened yet; fall through.

  // STEP 3: only now check the queue. Trim/seek decisions above already
  // fired and will persist even if there's nothing to append.
  if (_guestAppendQueue.length === 0) return;
  const chunk = _guestAppendQueue.shift();
  _guestSbBusy = true;
  try {
    _guestSourceBuffer.appendBuffer(chunk);
  } catch (err) {
    _guestSbBusy = false;
    if (err.name === 'QuotaExceededError') {
      try {
        _guestSourceBuffer.remove(0, Math.max(0, ct - 2.0));
      } catch (e2) { /* ignore */ }
      _guestAppendQueue.unshift(chunk);
    } else {
      _diag.lastErr = `appendBuffer ${err.name}: ${err.message}`;
    }
  }
}

function _mseOnClose(evt) {
  _diag.lastErr = `ws close ${evt?.code || ''}`;
  _guestConnGeneration += 1;
  _diag.connGeneration = _guestConnGeneration;
  _diagRender();
  _teardownMediaSource();        // drop buffered media, rebuild on reconnect
  _scheduleGuestReconnect();
}

function _teardownMseAndSwitchToFallback() {
  // MSE play() rejected or the pipeline hit an unrecoverable error.
  // The silent keeper and Web Audio context are already primed from
  // the tap handler - just tear MSE down and let the legacy path
  // take over using the existing _guestConnect handshake.
  _diag.path = 'web-audio-forced';
  if (_guestAudioWs) {
    try { _guestAudioWs.close(); } catch (e) {}
    _guestAudioWs = null;
  }
  _teardownMediaSource();
  // The legacy WS negotiates wav-pcm via the grace default; start it.
  _guestConnect();
}

function _scheduleGuestReconnect() {
  if (_guestIntentionalStop) return;
  if (_guestReconnectTimer) return;
  // Exponential backoff capped at 5 s. The first retry fires at ~500 ms
  // so a server hiccup heals before the user notices.
  const delay = Math.min(5000, 500 * Math.pow(2, _guestReconnectAttempts));
  _guestReconnectAttempts++;
  _guestReconnectTimer = setTimeout(() => {
    _guestReconnectTimer = null;
    if (_guestUseMse && _diag.path === 'mse') {
      _guestConnectMse();
    } else {
      _guestConnect();
    }
  }, delay);
}

// When the tab/page comes back to the foreground on iOS, Safari has
// usually suspended every setTimeout for the duration it was backgrounded.
// If our WS died while suspended, the scheduled reconnect may be stale
// or may never have fired. Force an immediate health-check and resume
// when visibility returns. Also triggers on page-focus (desktop) and on
// network-up (tab resumed from tethered sleep).
function _guestResumeIfDead() {
  if (_guestIntentionalStop) return;
  const btn = document.getElementById('btn-listen-guest');
  if (!btn || !btn.classList.contains('active')) return; // Listen not on

  // CRITICAL: without a live AudioContext we cannot play anything via
  // the Web Audio fallback path, and without the <audio> element's
  // gesture-authorized state the MSE path can't play either. Both
  // are authorized during the Listen tap. If either is gone, the
  // reconnect from here cannot recover them - un-stick the button and
  // prompt the user for a fresh tap.
  if (!_guestAudioCtx || _guestAudioCtx.state === 'closed') {
    btn.classList.remove('active');
    const status = document.getElementById('status');
    if (status) status.textContent = 'Tap Listen again to resume audio';
    if (_guestAudioWs) {
      try { _guestAudioWs.close(); } catch (e) {}
      _guestAudioWs = null;
    }
    _teardownMediaSource();
    return;
  }

  // MSE path: check the <audio> element's health. A closed MediaSource
  // plus a dead WS triggers a full rebuild via _guestConnectMse (the
  // silent keeper keeps the audio session alive so no re-tap needed).
  if (_guestUseMse && _diag.path === 'mse') {
    const audioEl = document.getElementById('guest-audio-el');
    if (audioEl && audioEl.error) {
      _diag.lastErr = `audio.error code=${audioEl.error.code}`;
      _teardownMediaSource();
      if (_guestAudioWs) {
        try { _guestAudioWs.close(); } catch (e) {}
        _guestAudioWs = null;
      }
      _scheduleGuestReconnect();
      return;
    }
    if (audioEl && audioEl.paused) {
      // Element was paused by iOS on backgrounding. Try to resume.
      try { audioEl.play().catch(() => {}); } catch (e) {}
    }
  }

  const ws = _guestAudioWs;
  const dead = !ws || ws.readyState === WebSocket.CLOSED || ws.readyState === WebSocket.CLOSING;
  if (dead) {
    if (_guestReconnectTimer) { clearTimeout(_guestReconnectTimer); _guestReconnectTimer = null; }
    _guestReconnectAttempts = 0;
    if (_guestUseMse && _diag.path === 'mse') {
      _guestConnectMse();
    } else {
      _guestConnect();
    }
  }
  // Also un-suspend the AudioContext if Safari parked it while the tab
  // was hidden - otherwise newly-arrived buffers decode fine but never
  // reach the speaker.
  if (_guestAudioCtx && _guestAudioCtx.state === 'suspended') {
    _guestAudioCtx.resume().catch(() => {});
  }
}
