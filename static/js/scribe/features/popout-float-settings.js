// Meeting Scribe - Pop-out Float settings panel.
//
// Split out of `popout-spa-runtime.js` to keep every file under the
// per-file line budget. Owns the "Float" settings button and the panel
// it opens: a two-column modal with grouped controls (Text, Legibility,
// Background, Window) on the left and a LIVE PREVIEW over a swappable
// backdrop on the right, so contrast can be judged before applying.
//
// IMPORTANT: the pop-out view hides the shared `.modal-overlay` with
// `display:none !important` (see _popout.css "Hide everything not
// needed"), so this panel renders its OWN overlay element with a
// pop-out-safe class instead of going through modal-system.
//
// The config is server-side (`/api/float/config`), not localStorage,
// because the operator tunes it here while the float itself runs as a
// Chrome Document Picture-in-Picture window (possibly on another machine).
// On a successful save we broadcast the new config on a BroadcastChannel
// so the PiP float restyles live, without a reload.

const API = '';
const FLOAT_CHANNEL = 'scribe-float-config';

const _PANES = [
  ['both', 'Both languages'],
  ['original', 'Original only'],
  ['translation', 'Translation only'],
];
// key -> real font stack, kept in lockstep with the `.float-font-*` rules
// in _reader.css so the preview matches the actual float exactly.
const _FONTS = {
  system: 'var(--font-ui, system-ui, sans-serif)',
  sans: 'var(--font-ui, system-ui, sans-serif)',
  serif: 'Georgia, "Times New Roman", serif',
  mono: 'ui-monospace, "Cascadia Code", monospace',
  rounded: '"SF Pro Rounded", "Hiragino Maru Gothic ProN", system-ui, sans-serif',
};
const _FONT_OPTS = [
  ['system', 'System'], ['serif', 'Serif'], ['mono', 'Mono'], ['rounded', 'Rounded'],
];
// Japanese typeface options + their preview stacks. Kept in lockstep with
// `_VALID_JA_FONT` in float_config.py and the `--font-ja` / `--font-ja-mincho`
// tokens (the float swaps --font-ja via the `float-ja-mincho` body class; the
// preview panel has no such class so it sets the stack explicitly).
const _JA_FONTS = [['gothic', 'Gothic'], ['mincho', 'Mincho (serif)']];
const _JA_FONT_STACKS = {
  gothic: 'var(--font-ja, sans-serif)',
  mincho: "'Noto Serif JP', 'Hiragino Mincho ProN', 'Yu Mincho', 'Noto Serif CJK JP', serif",
};
const _WEIGHTS = [['400', 'Regular'], ['500', 'Medium'], ['600', 'Semibold'], ['700', 'Bold'], ['800', 'Heavy']];
const _ALIGNS = [['left', 'Left'], ['center', 'Center'], ['right', 'Right']];
// Text flow direction. Vertical (Japanese tategaki) only takes effect for a
// monolingual Japanese meeting; the reader resolves that at runtime. Kept in
// lockstep with `_VALID_WRITING_MODE` in float_config.py.
const _DIRECTIONS = [
  ['auto', 'Auto (vertical for Japanese)'],
  ['horizontal', 'Horizontal'],
  ['vertical', 'Vertical (Japanese)'],
];
const _BG_MODES = [
  ['none', 'None (transparent)'],
  ['per_line', 'Per-line pill'],
  ['panel', 'Panel backdrop'],
];
// Preview backdrops: a flat color, a busy photo, and a bright "slide" so
// the operator can see legibility against each before applying.
const _BACKDROPS = [
  ['dark', 'Dark', 'background:#15171c;'],
  ['busy', 'Busy photo',
    'background:repeating-linear-gradient(45deg,#3a6,#3a6 14px,#e94 14px,#e94 28px,#36c 28px,#36c 42px);'],
  ['slide', 'Bright slide', 'background:#f4f4f0;'],
];

function _num(v, fallback) {
  const n = Number(v);
  return Number.isFinite(n) ? n : fallback;
}

function _hexToRgba(hex, alpha) {
  let h = String(hex || '#000000').replace('#', '');
  if (h.length === 3) h = h.split('').map((ch) => ch + ch).join('');
  if (h.length === 8) h = h.slice(0, 6);
  const n = parseInt(h, 16) || 0;
  const a = Math.max(0, Math.min(1, typeof alpha === 'number' ? alpha : 1));
  return `rgba(${(n >> 16) & 255}, ${(n >> 8) & 255}, ${n & 255}, ${a})`;
}

function _opt(list, sel) {
  return list.map(([v, label]) =>
    `<option value="${v}"${String(sel) === String(v) ? ' selected' : ''}>${label}</option>`).join('');
}

function _formHtml(c) {
  const chk = (b) => (b ? ' checked' : '');
  const bdOpts = _BACKDROPS
    .map(([v, label], i) => `<button type="button" class="fcfg-bd${i === 0 ? ' on' : ''}" data-bd="${v}">${label}</button>`)
    .join('');
  return `
    <h3 class="float-cfg-title">Float settings</h3>
    <p class="float-cfg-note">Live captions float over your other apps in a Picture-in-Picture window. Tune the look here; the preview shows it over different backgrounds. Vertical text direction is for Japanese-only meetings.</p>

    <div class="float-cfg-cols">
      <div class="float-cfg-controls">
        <fieldset class="fcfg-section">
          <legend>Text</legend>
          <label class="float-cfg-row"><span>Color</span><input type="color" id="fcfg-color" value="${c.float_text_color || '#ffffff'}"></label>
          <label class="float-cfg-row"><span>Japanese font</span><select id="fcfg-ja-font">${_opt(_JA_FONTS, c.float_ja_font || 'gothic')}</select></label>
          <label class="float-cfg-row"><span>Latin font</span><select id="fcfg-font-family">${_opt(_FONT_OPTS, c.float_font_family || 'system')}</select></label>
          <label class="float-cfg-row"><span>Weight</span><select id="fcfg-weight">${_opt(_WEIGHTS, c.float_font_weight || 600)}</select></label>
          <label class="float-cfg-row"><span>Align</span><select id="fcfg-align">${_opt(_ALIGNS, c.float_text_align || 'left')}</select></label>
          <label class="float-cfg-row"><span>Text direction</span><select id="fcfg-direction">${_opt(_DIRECTIONS, c.float_writing_mode || 'auto')}</select></label>
          <label class="float-cfg-row"><span>Font scale</span><input type="range" id="fcfg-font" min="0.5" max="2.5" step="0.05" value="${_num(c.float_font_scale, 1)}"><output id="fcfg-font-out">${_num(c.float_font_scale, 1).toFixed(2)}</output></label>
          <label class="float-cfg-row"><span>Line height</span><input type="range" id="fcfg-lh" min="0.8" max="3" step="0.1" value="${_num(c.float_line_height, 1.3)}"><output id="fcfg-lh-out">${_num(c.float_line_height, 1.3).toFixed(1)}</output></label>
        </fieldset>

        <fieldset class="fcfg-section">
          <legend>Legibility</legend>
          <label class="float-cfg-row"><span>Shadow</span><input type="range" id="fcfg-shadow" min="0" max="3" step="0.1" value="${_num(c.float_shadow_strength, 1)}"><output id="fcfg-shadow-out">${_num(c.float_shadow_strength, 1).toFixed(1)}</output></label>
          <label class="float-cfg-check"><input type="checkbox" id="fcfg-outline"${chk(!!c.float_outline)}> Text outline</label>
          <label class="float-cfg-row"><span>Outline color</span><input type="color" id="fcfg-outline-color" value="${c.float_outline_color || '#000000'}"></label>
          <label class="float-cfg-row"><span>Outline width</span><input type="range" id="fcfg-outline-w" min="0" max="6" step="0.5" value="${_num(c.float_outline_width, 2)}"><output id="fcfg-outline-w-out">${_num(c.float_outline_width, 2).toFixed(1)}</output></label>
        </fieldset>

        <fieldset class="fcfg-section">
          <legend>Background</legend>
          <label class="float-cfg-row"><span>Mode</span><select id="fcfg-bg-mode">${_opt(_BG_MODES, c.float_bg_mode || 'none')}</select></label>
          <label class="float-cfg-row"><span>Color</span><input type="color" id="fcfg-bg-color" value="${c.float_bg_color || '#000000'}"></label>
          <label class="float-cfg-row"><span>Opacity</span><input type="range" id="fcfg-bg-op" min="0" max="1" step="0.05" value="${_num(c.float_bg_opacity, 0.55)}"><output id="fcfg-bg-op-out">${_num(c.float_bg_opacity, 0.55).toFixed(2)}</output></label>
          <label class="float-cfg-row"><span>Backdrop blur</span><input type="range" id="fcfg-blur" min="0" max="40" step="1" value="${_num(c.float_backdrop_blur, 0)}"><output id="fcfg-blur-out">${_num(c.float_backdrop_blur, 0)}</output></label>
        </fieldset>

        <fieldset class="fcfg-section">
          <legend>Window</legend>
          <label class="float-cfg-row"><span>Panes</span><select id="fcfg-panes">${_opt(_PANES, c.float_panes || 'both')}</select></label>
          <label class="float-cfg-row"><span>Opacity</span><input type="range" id="fcfg-opacity" min="0.1" max="1" step="0.02" value="${_num(c.float_opacity, 0.92)}"><output id="fcfg-opacity-out">${_num(c.float_opacity, 0.92).toFixed(2)}</output></label>
          <label class="float-cfg-row"><span>Padding</span><input type="range" id="fcfg-pad" min="0" max="80" step="2" value="${_num(c.float_padding, 16)}"><output id="fcfg-pad-out">${_num(c.float_padding, 16)}</output></label>
          <label class="float-cfg-row"><span>Width</span><input type="number" id="fcfg-width" min="200" max="3840" value="${_num(c.float_width, 360)}"></label>
          <label class="float-cfg-row"><span>Height</span><input type="number" id="fcfg-height" min="80" max="2160" value="${_num(c.float_height, 680)}"></label>
          <label class="float-cfg-check"><input type="checkbox" id="fcfg-chrome"${chk(!!c.float_show_chrome)}> Show header bar</label>
        </fieldset>
      </div>

      <div class="float-cfg-side">
        <div class="fcfg-preview-wrap" data-bd="dark" style="${_BACKDROPS[0][2]}">
          <div class="fcfg-preview" id="fcfg-preview">
            <div class="fcfg-pv-line" id="fcfg-pv-en">Welcome to the meeting. Can everyone hear me?</div>
            <div class="fcfg-pv-line ja" id="fcfg-pv-ja">会議へようこそ。皆さん聞こえますか。</div>
          </div>
        </div>
        <div class="fcfg-backdrops">Preview over: ${bdOpts}</div>
      </div>
    </div>

    <div class="float-cfg-actions">
      <button type="button" class="popout-btn" id="fcfg-cancel">Cancel</button>
      <button type="button" class="popout-btn float-cfg-save" id="fcfg-save">Save</button>
    </div>
    <div class="float-cfg-status" id="fcfg-status"></div>
  `;
}

function _collect(card) {
  const q = (id) => card.querySelector(id);
  return {
    float_opacity: _num(q('#fcfg-opacity').value, 0.92),
    float_panes: q('#fcfg-panes').value,
    float_font_scale: _num(q('#fcfg-font').value, 1),
    float_width: Math.round(_num(q('#fcfg-width').value, 360)),
    float_height: Math.round(_num(q('#fcfg-height').value, 680)),
    float_show_chrome: q('#fcfg-chrome').checked,
    // Shadow strength replaces the old on/off scrim: any strength > 0 keeps
    // the scrim class on, 0 turns it off.
    float_text_scrim: _num(q('#fcfg-shadow').value, 1) > 0,
    float_shadow_strength: _num(q('#fcfg-shadow').value, 1),
    float_text_color: q('#fcfg-color').value,
    float_font_family: q('#fcfg-font-family').value,
    float_ja_font: q('#fcfg-ja-font').value,
    float_font_weight: Math.round(_num(q('#fcfg-weight').value, 600)),
    float_line_height: _num(q('#fcfg-lh').value, 1.3),
    float_text_align: q('#fcfg-align').value,
    float_writing_mode: q('#fcfg-direction').value,
    float_padding: Math.round(_num(q('#fcfg-pad').value, 16)),
    float_outline: q('#fcfg-outline').checked,
    float_outline_color: q('#fcfg-outline-color').value,
    float_outline_width: _num(q('#fcfg-outline-w').value, 2),
    float_bg_mode: q('#fcfg-bg-mode').value,
    float_bg_color: q('#fcfg-bg-color').value,
    float_bg_opacity: _num(q('#fcfg-bg-op').value, 0.55),
    float_backdrop_blur: Math.round(_num(q('#fcfg-blur').value, 0)),
  };
}

// Style the preview from the live form values, mirroring the _reader.css
// float rules so what the operator sees here is what the float renders.
function _applyPreview(card) {
  const c = _collect(card);
  const wrap = card.querySelector('.fcfg-preview-wrap');
  const box = card.querySelector('#fcfg-preview');
  const lines = card.querySelectorAll('.fcfg-pv-line');
  const bg = _hexToRgba(c.float_bg_color, c.float_bg_opacity);
  const shadow = `0 1px 2px rgba(0,0,0,${0.85 * c.float_shadow_strength}), 0 0 6px rgba(0,0,0,${0.55 * c.float_shadow_strength})`;
  const stroke = c.float_outline ? `${c.float_outline_width}px ${c.float_outline_color}` : '';
  box.style.opacity = c.float_opacity;
  box.style.textAlign = c.float_text_align;
  box.style.padding = c.float_padding + 'px';
  // Panel backdrop sits on the whole box; per-line pill on each run.
  box.style.background = c.float_bg_mode === 'panel' ? bg : 'transparent';
  box.style.backdropFilter = c.float_bg_mode === 'panel' && c.float_backdrop_blur
    ? `blur(${c.float_backdrop_blur}px)` : '';
  box.style.borderRadius = c.float_bg_mode === 'panel' ? '8px' : '';
  lines.forEach((el) => {
    const isJa = el.classList.contains('ja');
    el.style.color = c.float_text_color;
    el.style.fontFamily = isJa
      ? (_JA_FONT_STACKS[c.float_ja_font] || _JA_FONT_STACKS.gothic)
      : _FONTS[c.float_font_family] || _FONTS.system;
    el.style.fontWeight = c.float_font_weight;
    el.style.lineHeight = c.float_line_height;
    el.style.fontSize = (isJa ? 1.5 : 1.6) * c.float_font_scale + 'rem';
    el.style.textShadow = c.float_shadow_strength > 0 ? shadow : 'none';
    el.style.webkitTextStroke = stroke;
    el.style.paintOrder = stroke ? 'stroke fill' : '';
    if (c.float_bg_mode === 'per_line') {
      el.style.display = 'inline';
      el.style.background = bg;
      el.style.padding = '0.08em 0.34em';
      el.style.borderRadius = '0.28em';
      el.style.boxDecorationBreak = 'clone';
      el.style.webkitBoxDecorationBreak = 'clone';
    } else {
      el.style.display = '';
      el.style.background = '';
      el.style.padding = '';
    }
  });
  // Pane selection in the preview.
  const en = card.querySelector('#fcfg-pv-en');
  const ja = card.querySelector('#fcfg-pv-ja');
  en.style.visibility = c.float_panes === 'translation' ? 'hidden' : '';
  ja.style.visibility = c.float_panes === 'original' ? 'hidden' : '';
  // Vertical (tategaki) preview: only an explicit "Vertical (Japanese)" choice
  // flips the box to vertical-rl and shows just the Japanese sample. `auto`
  // and `horizontal` preview the normal two-line horizontal layout, because
  // `auto` only goes vertical for a monolingual Japanese meeting at runtime,
  // and the operator hasn't told us this meeting is one.
  const vertical = c.float_writing_mode === 'vertical';
  box.style.writingMode = vertical ? 'vertical-rl' : '';
  box.style.textOrientation = vertical ? 'mixed' : '';
  en.style.display = vertical ? 'none' : '';
  return wrap;
}

function _close() {
  document.getElementById('float-cfg-overlay')?.remove();
}

async function _openPanel() {
  let cfg = {};
  try {
    const r = await fetch(`${API}/api/float/config`);
    if (r.ok) cfg = await r.json();
  } catch { /* fall back to defaults rendered by _formHtml */ }

  _close();
  const ov = document.createElement('div');
  ov.id = 'float-cfg-overlay';
  ov.className = 'float-cfg-overlay';
  ov.innerHTML = `<div class="float-cfg-card">${_formHtml(cfg)}</div>`;
  document.body.appendChild(ov);
  const card = ov.querySelector('.float-cfg-card');

  ov.addEventListener('click', (e) => { if (e.target === ov) _close(); });

  // Live preview: any control change re-renders the preview + its output.
  const outs = [
    ['#fcfg-opacity', '#fcfg-opacity-out', 2], ['#fcfg-font', '#fcfg-font-out', 2],
    ['#fcfg-lh', '#fcfg-lh-out', 1], ['#fcfg-shadow', '#fcfg-shadow-out', 1],
    ['#fcfg-outline-w', '#fcfg-outline-w-out', 1], ['#fcfg-bg-op', '#fcfg-bg-op-out', 2],
    ['#fcfg-blur', '#fcfg-blur-out', 0], ['#fcfg-pad', '#fcfg-pad-out', 0],
  ];
  // Live-broadcast the working config to the float as the operator edits, so
  // the actual PiP float restyles in real time (not just on Save). Debounced
  // so a slider drag doesn't spam the channel. These are unsaved; Save still
  // persists. The float's poll backs off briefly after a live message so it
  // doesn't yank the float back to the persisted config mid-edit.
  let _liveChan = null;
  try { _liveChan = new BroadcastChannel(FLOAT_CHANNEL); } catch { _liveChan = null; }
  let _liveTimer = null;
  const _broadcastLive = () => {
    if (!_liveChan) return;
    clearTimeout(_liveTimer);
    _liveTimer = setTimeout(() => {
      try { _liveChan.postMessage(_collect(card)); } catch { /* channel closed */ }
    }, 120);
  };
  const sync = () => {
    outs.forEach(([inSel, outSel, d]) => {
      const o = card.querySelector(outSel);
      if (o) o.textContent = Number(card.querySelector(inSel).value).toFixed(d);
    });
    _applyPreview(card);
    _broadcastLive();
  };
  card.querySelectorAll('input, select').forEach((el) => {
    el.addEventListener('input', sync);
    el.addEventListener('change', sync);
  });
  // Backdrop switcher for the preview.
  card.querySelectorAll('.fcfg-bd').forEach((b) => b.addEventListener('click', () => {
    card.querySelectorAll('.fcfg-bd').forEach((x) => x.classList.remove('on'));
    b.classList.add('on');
    const def = _BACKDROPS.find(([v]) => v === b.dataset.bd);
    const wrap = card.querySelector('.fcfg-preview-wrap');
    wrap.dataset.bd = b.dataset.bd;
    wrap.setAttribute('style', def ? def[2] : '');
  }));
  sync();

  card.querySelector('#fcfg-cancel')?.addEventListener('click', _close);

  card.querySelector('#fcfg-save')?.addEventListener('click', async () => {
    const status = card.querySelector('#fcfg-status');
    const saveBtn = card.querySelector('#fcfg-save');
    saveBtn.disabled = true;
    status.textContent = 'Saving…';
    try {
      const payload = _collect(card);
      const resp = await fetch(`${API}/api/admin/float/config`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
        credentials: 'same-origin',
      });
      if (!resp.ok) {
        let msg = `HTTP ${resp.status}`;
        try { msg = (await resp.json()).error || msg; } catch {}
        throw new Error(msg);
      }
      const saved = await resp.json().catch(() => payload);
      // Live-restyle any in-browser PiP float in this browser, no reload.
      try { new BroadcastChannel(FLOAT_CHANNEL).postMessage(saved); } catch {}
      status.textContent = 'Saved';
      setTimeout(_close, 600);
    } catch (e) {
      saveBtn.disabled = false;
      status.textContent = `Could not save: ${e.message || e}`;
    }
  });
}

export function installFloatSettings(btnId = 'float-settings-btn') {
  const btn = document.getElementById(btnId);
  if (!btn) return;
  btn.style.display = '';
  btn.addEventListener('click', _openPanel);
}
