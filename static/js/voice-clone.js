/* Meeting Scribe - voice-clone demo (extracted from inline script).
   Pure vanilla JS. No dependencies.

   Visual model:
     1. Record a ~5 s voice reference (live waveform canvas).
     2. Choose a target language (filtered to TTS-capable; the demo
        promises speech in your voice, so text-only targets would
        break that promise - they're not offered here).
     3. Trigger Translate & Speak. Three pipeline pills animate:
        ASR (skipped if text was typed) → Translate → TTS.
     4. Result panel shows original + translated text and auto-plays
        the cloned-voice TTS.
     5. "Also speak in…" tiles let you re-synthesize the same
        utterance in any TTS-capable language without re-recording.

   The lang-toggle uses the same ``meeting-scribe.editorial.lang``
   localStorage key as how-it-works.js so EN / Both / JA carries
   across all four editorial pages. */

(function () {
  'use strict';

  // Tell the CSS that JS is alive (reveal opacity-0 starting state, etc.).
  document.documentElement.classList.add('js-on');

  // ── Language toggle (shared with editorial pages) ───────────────
  const langBtns = document.querySelectorAll('.lang-btn');
  const LANG_STORAGE_KEY = 'meeting-scribe.editorial.lang';

  function _storeLang(lang) {
    try { window.localStorage.setItem(LANG_STORAGE_KEY, lang); } catch (_e) {}
  }
  function _readStoredLang() {
    try {
      const v = window.localStorage.getItem(LANG_STORAGE_KEY);
      return v && ['en', 'ja', 'both'].includes(v) ? v : null;
    } catch (_e) { return null; }
  }
  function setLang(lang) {
    document.body.dataset.lang = lang;
    langBtns.forEach((b) => b.classList.toggle('active', b.dataset.lang === lang));
    history.replaceState(null, '', '#lang=' + lang);
    _storeLang(lang);
  }
  langBtns.forEach((btn) => {
    btn.addEventListener('click', () => setLang(btn.dataset.lang));
  });

  function getInitialLang() {
    const hash = location.hash.replace('#', '');
    const params = new URLSearchParams(hash);
    const urlLang = params.get('lang');
    if (urlLang && ['en', 'ja', 'both'].includes(urlLang)) return urlLang;
    const stored = _readStoredLang();
    if (stored) return stored;
    return window.matchMedia && window.matchMedia('(max-width: 640px)').matches ? 'en' : 'both';
  }
  setLang(getInitialLang());

  // Bilingual string helper - reads body.dataset.lang. In "both" mode
  // it picks EN as the canonical (the page already shows both
  // language columns side-by-side via .bi elements; status bars are
  // single-line so we still need a winner).
  function t(strings) {
    const lang = document.body.dataset.lang || 'both';
    if (lang === 'ja') return strings.ja || strings.en;
    return strings.en;
  }

  // ── Element refs ────────────────────────────────────────────────
  const btnRecord       = document.getElementById('btn-record');
  const recCanvas       = document.getElementById('rec-canvas');
  const recStatus       = document.getElementById('rec-status');
  const inputText       = document.getElementById('input-text');
  const targetLang      = document.getElementById('target-lang');
  const btnTranslate    = document.getElementById('btn-translate');
  const statusEl        = document.getElementById('status');
  const resultCard      = document.getElementById('result-card');
  const resOriginal     = document.getElementById('res-original');
  const resTranslated   = document.getElementById('res-translated');
  const resSrcLang      = document.getElementById('res-src-lang');
  const resTgtLang      = document.getElementById('res-tgt-lang');
  const btnPlayResult   = document.getElementById('btn-play-result');
  const btnPlayOriginal = document.getElementById('btn-play-original');
  const targetTilesGrid = document.getElementById('target-tiles');
  const targetTilesHost = document.getElementById('target-tiles-host');
  const pipelineNodes   = {
    asr: document.querySelector('.pipeline-node[data-stage="asr"]'),
    translation: document.querySelector('.pipeline-node[data-stage="translation"]'),
    tts: document.querySelector('.pipeline-node[data-stage="tts"]'),
  };

  // ── Demo state ──────────────────────────────────────────────────
  let voiceAudioPCM = null;   // Int16Array (16kHz s16le)
  let resultAudioPCM = null;
  let resultSampleRate = 24000;
  let isRecording = false;
  let lastResult = null;      // { audio_b64 (voice ref), original_text, source_language }
  let tileLanguages = [];     // [{code, native_name, name}]
  const tileCache = new Map(); // code → { audio_b64, sample_rate, translated_text }

  // ── Init: fetch language list (filtered to tts_supported) ───────
  async function init() {
    try {
      const langResp = await fetch('/api/languages');
      const langData = await langResp.json();
      const all = langData.languages || [];
      // Primary picker AND tiles both restrict to tts_supported - the
      // demo promises voice synthesis, so text-only targets would
      // silently break the "Speak" path for half the language list.
      tileLanguages = all.filter((l) => l.tts_supported);

      tileLanguages.forEach((l) => {
        const opt = document.createElement('option');
        opt.value = l.code;
        opt.textContent = `${l.native_name || l.name} (${l.code})`;
        targetLang.appendChild(opt);
      });
      targetLang.value = tileLanguages.find((l) => l.code === 'en')
        ? 'en'
        : (tileLanguages[0] && tileLanguages[0].code) || 'en';
    } catch (_e) {
      statusEl.textContent = t({
        en: 'Backend unreachable - try again from the appliance.',
        ja: 'バックエンドに接続できません。アプライアンスから再度お試しください。',
      });
      statusEl.className = 'status-bar error';
    }
  }
  init();

  // ── Recording: AnalyserNode-driven waveform canvas ──────────────
  let recStream = null;
  let recCtx = null;
  let recProc = null;
  let recAnalyser = null;
  let recChunks = [];
  let recStartTime = 0;
  let recRafId = null;
  const MIN_DURATION = 3;
  const TARGET_DURATION = 5;
  const MAX_DURATION = 12;

  function drawWaveform() {
    if (!recAnalyser || !recCanvas) return;
    const ctx2d = recCanvas.getContext('2d');
    if (!ctx2d) return;

    // Handle DPR for crisp lines.
    const dpr = window.devicePixelRatio || 1;
    const cssW = recCanvas.clientWidth;
    const cssH = recCanvas.clientHeight;
    if (recCanvas.width !== Math.floor(cssW * dpr) || recCanvas.height !== Math.floor(cssH * dpr)) {
      recCanvas.width = Math.floor(cssW * dpr);
      recCanvas.height = Math.floor(cssH * dpr);
    }

    const buf = new Uint8Array(recAnalyser.fftSize);
    recAnalyser.getByteTimeDomainData(buf);

    ctx2d.clearRect(0, 0, recCanvas.width, recCanvas.height);
    ctx2d.lineWidth = 1.8 * dpr;
    ctx2d.strokeStyle = getComputedStyle(document.documentElement)
      .getPropertyValue('--color-text-accent').trim() || '#8b6914';
    ctx2d.beginPath();

    const slice = recCanvas.width / buf.length;
    let x = 0;
    for (let i = 0; i < buf.length; i++) {
      const v = buf[i] / 128.0; // 0..2, centered at 1
      const y = (v * recCanvas.height) / 2;
      if (i === 0) ctx2d.moveTo(x, y);
      else ctx2d.lineTo(x, y);
      x += slice;
    }
    ctx2d.stroke();
  }

  function drawIdleBaseline() {
    if (!recCanvas) return;
    const ctx2d = recCanvas.getContext('2d');
    if (!ctx2d) return;
    const dpr = window.devicePixelRatio || 1;
    const cssW = recCanvas.clientWidth;
    const cssH = recCanvas.clientHeight;
    recCanvas.width = Math.floor(cssW * dpr);
    recCanvas.height = Math.floor(cssH * dpr);
    ctx2d.clearRect(0, 0, recCanvas.width, recCanvas.height);
    ctx2d.strokeStyle = getComputedStyle(document.documentElement)
      .getPropertyValue('--color-border').trim() || '#d8d6d0';
    ctx2d.lineWidth = 1 * dpr;
    ctx2d.beginPath();
    ctx2d.moveTo(0, recCanvas.height / 2);
    ctx2d.lineTo(recCanvas.width, recCanvas.height / 2);
    ctx2d.stroke();
  }
  drawIdleBaseline();
  window.addEventListener('resize', () => { if (!isRecording) drawIdleBaseline(); });

  async function startRecording() {
    recChunks = [];
    try {
      recStream = await navigator.mediaDevices.getUserMedia({ audio: true });
    } catch (e) {
      recStatus.textContent = t({
        en: `Mic permission denied: ${e.message || e.name}`,
        ja: `マイクの許可が拒否されました: ${e.message || e.name}`,
      });
      recStatus.className = 'record-status error';
      return;
    }
    recCtx = new AudioContext();
    if (recCtx.state === 'suspended') await recCtx.resume();
    const src = recCtx.createMediaStreamSource(recStream);

    // ScriptProcessor still gathers PCM (browser support remains
    // broad; AudioWorklet is the long-term replacement but needs a
    // separate worklet module). Analyser drives the live waveform.
    recProc = recCtx.createScriptProcessor(4096, 1, 1);
    recAnalyser = recCtx.createAnalyser();
    recAnalyser.fftSize = 1024;

    recStartTime = Date.now();
    isRecording = true;

    recProc.onaudioprocess = (e) => {
      recChunks.push(new Float32Array(e.inputBuffer.getChannelData(0)));
    };
    src.connect(recAnalyser);
    src.connect(recProc);
    recProc.connect(recCtx.destination);

    btnRecord.classList.add('recording');
    recStatus.className = 'record-status active';

    const tick = () => {
      if (!isRecording) return;
      drawWaveform();
      const elapsed = (Date.now() - recStartTime) / 1000;

      if (elapsed < MIN_DURATION) {
        const remaining = Math.max(0, MIN_DURATION - elapsed).toFixed(1);
        recStatus.textContent = t({
          en: `Recording - keep going for ${remaining}s more (minimum)`,
          ja: `録音中 - あと${remaining}秒お話しください（最低）`,
        });
        btnRecord.textContent = t({
          en: `Recording ${elapsed.toFixed(1)}s…`,
          ja: `録音中 ${elapsed.toFixed(1)}秒…`,
        });
        btnRecord.disabled = true;
      } else if (elapsed < MAX_DURATION) {
        recStatus.textContent = t({
          en: `Recording ${elapsed.toFixed(1)}s - tap Stop when you're done (longer is better, up to ~10s)`,
          ja: `録音中 ${elapsed.toFixed(1)}秒 - 終わったら停止をタップ（長めの方が高品質、〜10秒推奨）`,
        });
        btnRecord.textContent = t({ en: 'Stop Recording', ja: '停止' });
        btnRecord.disabled = false;
      } else {
        stopRecording();
        return;
      }
      recRafId = requestAnimationFrame(tick);
    };
    recRafId = requestAnimationFrame(tick);
  }

  async function stopRecording() {
    if (!isRecording) return;
    const elapsed = (Date.now() - recStartTime) / 1000;
    if (elapsed < MIN_DURATION) return;
    isRecording = false;

    if (recRafId != null) { cancelAnimationFrame(recRafId); recRafId = null; }
    recProc?.disconnect();
    recAnalyser?.disconnect();
    recStream?.getTracks().forEach((t) => t.stop());

    const total = recChunks.reduce((s, c) => s + c.length, 0);
    const full = new Float32Array(total);
    let offset = 0;
    for (const c of recChunks) { full.set(c, offset); offset += c.length; }

    const srcRate = recCtx?.sampleRate || 48000;
    const ratio = srcRate / 16000;
    const outLen = Math.floor(total / ratio);
    const resampled = new Float32Array(outLen);
    for (let i = 0; i < outLen; i++) {
      resampled[i] = full[Math.min(Math.floor(i * ratio), total - 1)];
    }
    voiceAudioPCM = new Int16Array(outLen);
    for (let i = 0; i < outLen; i++) {
      const v = Math.max(-1, Math.min(1, resampled[i]));
      voiceAudioPCM[i] = v < 0 ? v * 32768 : v * 32767;
    }

    await recCtx?.close();
    recCtx = null;
    recAnalyser = null;

    const durationSec = outLen / 16000;
    recStatus.textContent = t({
      en: `Recorded ${durationSec.toFixed(1)}s of voice reference`,
      ja: `音声リファレンスを${durationSec.toFixed(1)}秒録音しました`,
    });
    recStatus.className = 'record-status done';
    btnRecord.textContent = t({ en: 'Re-record', ja: '録音し直す' });
    btnRecord.disabled = false;
    btnRecord.classList.remove('recording');
    btnTranslate.disabled = false;

    // Freeze the final waveform on the canvas (last drawWaveform
    // call left it painted; idle baseline would erase it). Re-init
    // requires the user to start again.
  }

  btnRecord.addEventListener('click', (e) => {
    e.preventDefault();
    if (isRecording) stopRecording();
    else startRecording();
  });

  // ── Pipeline-stage animation ────────────────────────────────────
  // Timed estimates - ASR ~1.5 s (when text is empty), translate
  // ~1.5 s, TTS ~3 s - then snap to real completion on response.
  let pipelineTimers = [];
  function clearPipelineTimers() {
    pipelineTimers.forEach(clearTimeout);
    pipelineTimers = [];
  }
  function setNodeState(stage, cls) {
    const node = pipelineNodes[stage];
    if (!node) return;
    node.classList.remove('active', 'done');
    if (cls) node.classList.add(cls);
  }
  function startPipelineAnim(hasText) {
    clearPipelineTimers();
    Object.values(pipelineNodes).forEach((n) => n && n.classList.remove('active', 'done'));

    if (hasText) {
      // Text was typed - ASR is skipped server-side, mark it done immediately.
      setNodeState('asr', 'done');
      setNodeState('translation', 'active');
      pipelineTimers.push(setTimeout(() => {
        setNodeState('translation', 'done');
        setNodeState('tts', 'active');
      }, 1500));
    } else {
      setNodeState('asr', 'active');
      pipelineTimers.push(setTimeout(() => {
        setNodeState('asr', 'done');
        setNodeState('translation', 'active');
      }, 1500));
      pipelineTimers.push(setTimeout(() => {
        setNodeState('translation', 'done');
        setNodeState('tts', 'active');
      }, 3000));
    }
  }
  function settlePipelineAnim() {
    clearPipelineTimers();
    setNodeState('asr', 'done');
    setNodeState('translation', 'done');
    setNodeState('tts', 'done');
  }

  // ── Translate & Speak ────────────────────────────────────────────
  btnTranslate.addEventListener('click', async () => {
    if (!voiceAudioPCM) {
      statusEl.textContent = t({
        en: 'Please record your voice first',
        ja: '先に音声を録音してください',
      });
      statusEl.className = 'status-bar error';
      return;
    }
    btnTranslate.disabled = true;
    statusEl.textContent = t({
      en: 'Processing (ASR · Translate · TTS)…',
      ja: '処理中（音声認識 · 翻訳 · 合成）…',
    });
    statusEl.className = 'status-bar processing';
    resultCard.classList.remove('visible');

    const hasText = inputText.value.trim().length > 0;
    startPipelineAnim(hasText);

    try {
      const audioB64 = pcmToB64(voiceAudioPCM);
      const resp = await fetch('/api/demo/voice-clone', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          audio_b64: audioB64,
          text: inputText.value.trim(),
          target_language: targetLang.value,
        }),
      });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);

      settlePipelineAnim();

      resOriginal.textContent = data.original_text || '-';
      resTranslated.textContent = data.translated_text || '-';
      resSrcLang.textContent = (data.source_language || '').toUpperCase();
      resTgtLang.textContent = (data.target_language || '').toUpperCase();
      resultCard.classList.add('visible');
      resultSampleRate = data.sample_rate || 24000;

      // Stash for tile follow-ups.
      lastResult = {
        audio_b64: audioB64,
        original_text: data.original_text || '',
        source_language: data.source_language || '',
      };
      tileCache.clear();
      tileCache.set(data.target_language, {
        audio_b64: data.audio_b64,
        sample_rate: resultSampleRate,
        translated_text: data.translated_text,
      });

      if (data.audio_b64) {
        resultAudioPCM = b64ToPcm(data.audio_b64);
        btnPlayResult.disabled = false;
        statusEl.textContent = t({
          en: 'Done - playing your voice-cloned translation.',
          ja: '完了 - クローン音声で再生します。',
        });
        statusEl.className = 'status-bar';
        playPCM(resultAudioPCM, resultSampleRate);
      } else {
        resultAudioPCM = null;
        btnPlayResult.disabled = true;
        statusEl.textContent = t({
          en: 'Translation complete (TTS not available for this target).',
          ja: '翻訳完了（このターゲットは音声合成に未対応）。',
        });
        statusEl.className = 'status-bar';
      }
      btnPlayOriginal.disabled = !voiceAudioPCM;

      renderTargetTiles(data.target_language);
    } catch (e) {
      clearPipelineTimers();
      Object.values(pipelineNodes).forEach((n) => n && n.classList.remove('active', 'done'));
      statusEl.textContent = t({
        en: `Error: ${e.message}`,
        ja: `エラー: ${e.message}`,
      });
      statusEl.className = 'status-bar error';
    } finally {
      btnTranslate.disabled = false;
    }
  });

  // ── Multi-target tiles ──────────────────────────────────────────
  function renderTargetTiles(activeCode) {
    if (!targetTilesGrid || !targetTilesHost || !lastResult) return;
    targetTilesHost.hidden = false;
    targetTilesGrid.innerHTML = '';
    tileLanguages.forEach((l) => {
      const tile = document.createElement('button');
      tile.type = 'button';
      tile.className = 'target-tile';
      tile.dataset.code = l.code;
      if (l.code === activeCode) tile.classList.add('active', 'ready');
      const native = document.createElement('span');
      native.className = 'target-tile-native';
      native.textContent = l.native_name || l.name;
      const code = document.createElement('span');
      code.className = 'target-tile-code';
      code.textContent = l.code;
      tile.appendChild(native);
      tile.appendChild(code);
      tile.addEventListener('click', () => onTileClick(l, tile));
      targetTilesGrid.appendChild(tile);
    });
  }

  async function onTileClick(lang, tile) {
    if (!lastResult) return;
    const cached = tileCache.get(lang.code);
    if (cached && cached.audio_b64) {
      tile.classList.remove('error', 'loading');
      tile.classList.add('ready');
      const pcm = b64ToPcm(cached.audio_b64);
      playPCM(pcm, cached.sample_rate || 24000);
      return;
    }
    tile.classList.remove('error', 'ready');
    tile.classList.add('loading');
    try {
      const resp = await fetch('/api/demo/voice-clone', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          audio_b64: lastResult.audio_b64,
          text: lastResult.original_text,
          source_language: lastResult.source_language,
          target_language: lang.code,
        }),
      });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.error || `HTTP ${resp.status}`);

      tileCache.set(lang.code, {
        audio_b64: data.audio_b64,
        sample_rate: data.sample_rate || 24000,
        translated_text: data.translated_text,
      });

      tile.classList.remove('loading');
      if (data.audio_b64) {
        tile.classList.add('ready');
        playPCM(b64ToPcm(data.audio_b64), data.sample_rate || 24000);
      } else {
        tile.classList.add('error');
      }
    } catch (_e) {
      tile.classList.remove('loading', 'ready');
      tile.classList.add('error');
    }
  }

  // ── Audio helpers ───────────────────────────────────────────────
  function pcmToB64(int16) {
    const bytes = new Uint8Array(int16.buffer);
    let binary = '';
    for (let i = 0; i < bytes.length; i++) binary += String.fromCharCode(bytes[i]);
    return btoa(binary);
  }
  function b64ToPcm(b64) {
    const raw = atob(b64);
    const bytes = new Uint8Array(raw.length);
    for (let i = 0; i < raw.length; i++) bytes[i] = raw.charCodeAt(i);
    return new Int16Array(bytes.buffer);
  }
  async function playPCM(pcm, sampleRate) {
    const ctx = new AudioContext();
    if (ctx.state === 'suspended') await ctx.resume();
    const buf = ctx.createBuffer(1, pcm.length, sampleRate);
    const channel = buf.getChannelData(0);
    for (let i = 0; i < pcm.length; i++) channel[i] = pcm[i] / 32768;
    const source = ctx.createBufferSource();
    source.buffer = buf;
    source.connect(ctx.destination);
    source.onended = () => ctx.close();
    source.start();
  }

  btnPlayResult.addEventListener('click', () => {
    if (resultAudioPCM) playPCM(resultAudioPCM, resultSampleRate);
  });
  btnPlayOriginal.addEventListener('click', () => {
    if (voiceAudioPCM) playPCM(voiceAudioPCM, 16000);
  });
})();
