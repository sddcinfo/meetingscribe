// Admin WAN card - render helpers (companion classic script).
//
// CSP-clean external script, vanilla DOM. Loaded IMMEDIATELY BEFORE
// admin-wan-card.js so window.__wanCardRender is defined by the time the
// main IIFE calls it. This split keeps each file under the 1000-line ceiling
// with ZERO behavioral change: the function bodies below are byte-identical
// to their former in-line definitions, and the main script obtains them back
// via destructuring from the factory's return value.
//
// The factory receives a `ctx` object carrying every free variable the moved
// functions close over (DOM hooks + utility/sibling functions) and returns the
// four render helpers. None of these functions mutate an outer `let` - they
// only read DOM hooks and call sibling functions - so passing by value in ctx
// is faithful to the original closure semantics.
window.__wanCardRender = function (ctx) {
  const {
    // DOM hooks
    ssidInput,
    pskInput,
    addStatus,
    warpStatusLine,
    warpTraceLine,
    warpUpBtn,
    warpDownBtn,
    warpGateBanner,
    portalMeta,
    portalStatus,
    portalUserInput,
    portalPassInput,
    // utility + sibling functions
    securityLabel,
    signalBars,
    setBandValue,
    setOpenMode,
    setStatus,
    api,
    refreshProfiles,
  } = ctx;

  function renderScanRow(n, apChannel) {
    const li = document.createElement("li");
    li.className = "wan-scan-row";

    const main = document.createElement("div");
    main.className = "wan-row-main";

    const ssid = document.createElement("div");
    ssid.className = "wan-row-ssid";
    ssid.textContent = n.ssid || "(hidden)";
    main.appendChild(ssid);

    const meta = document.createElement("div");
    meta.className = "wan-row-meta";

    // Security badge
    const sec = document.createElement("span");
    sec.className = "wan-sec-badge";
    sec.dataset.sec = n.security || "unknown";
    sec.textContent = securityLabel(n.security);
    meta.appendChild(sec);

    // Bands (5+2.4 GHz / 5 GHz / 2.4 GHz)
    const bandsHuman = (n.bands || []).map(b => (b === "a" ? "5" : "2.4")).join("+");
    if (bandsHuman) {
      const band = document.createElement("span");
      band.textContent = `${bandsHuman} GHz`;
      meta.appendChild(band);
    }

    // Per-channel pills colored against the AP channel. The server only ever
    // sends non-DFS channels (DFS/6 GHz networks are filtered out server-side),
    // so every channel here is one the AP can actually retune to.
    const channels = Array.isArray(n.channels) ? n.channels : [];
    for (const ch of channels) {
      const chPill = document.createElement("span");
      chPill.className = "wan-ch-pill";
      chPill.textContent = `ch ${ch}`;
      if (apChannel != null) {
        chPill.dataset.match = (ch === apChannel) ? "yes" : "no";
      }
      meta.appendChild(chPill);
    }

    // Signal bar + dBm + AP count
    const sig = document.createElement("span");
    sig.className = "wan-signal";
    sig.dataset.bars = String(signalBars(n.best_signal_dbm));
    for (let i = 0; i < 4; i++) {
      const bar = document.createElement("span");
      bar.className = "wan-signal-bar";
      sig.appendChild(bar);
    }
    meta.appendChild(sig);

    if (typeof n.best_signal_dbm === "number") {
      const dbm = document.createElement("span");
      dbm.textContent = `${Math.round(n.best_signal_dbm)} dBm`;
      meta.appendChild(dbm);
    }
    if (typeof n.ap_count === "number") {
      const apc = document.createElement("span");
      apc.textContent = `${n.ap_count} AP${n.ap_count === 1 ? "" : "s"}`;
      meta.appendChild(apc);
    }
    main.appendChild(meta);

    // Channel-mismatch hint (only when AP channel known + no channels match)
    if (apChannel != null && channels.length && !channels.includes(apChannel)) {
      const hint = document.createElement("p");
      hint.className = "wan-mismatch-hint";
      // Mirror choose_target_bss: prefer 5 GHz over 2.4 GHz (all non-DFS here).
      const candidate = channels.find(c => c >= 36) ?? channels[0];
      hint.textContent = `Channel mismatch - AP would retune from ${apChannel} to ${candidate}`;
      main.appendChild(hint);
    }

    li.appendChild(main);

    const actions = document.createElement("div");
    actions.className = "wan-row-actions";
    const useBtn = document.createElement("button");
    useBtn.type = "button";
    useBtn.className = "btn-ghost";
    useBtn.textContent = "Use";
    const creatable = n.creatable !== false;
    if (!creatable) {
      useBtn.disabled = true;
      useBtn.title = (n.security === "owe" || n.security === "wpa3-sae")
        ? "Cannot save in this release (deferred to next release)"
        : "Not supported in v1";
    }
    useBtn.addEventListener("click", () => {
      if (!creatable) return;
      ssidInput.value = n.ssid || "";
      if ((n.bands || []).length > 1) setBandValue("auto");
      else if (n.best_signal_band === "a") setBandValue("a");
      else if (n.best_signal_band === "bg") setBandValue("bg");
      if (n.security === "open") {
        setOpenMode(true);
        setStatus(addStatus, `Pre-filled OPEN network: ${n.ssid}`, "ok");
      } else {
        setOpenMode(false);
        if (pskInput) pskInput.focus();
        setStatus(addStatus, `Pre-filled from scan: ${n.ssid} (${securityLabel(n.security)})`, "ok");
      }
    });
    actions.appendChild(useBtn);
    li.appendChild(actions);
    return li;
  }
  function renderProfileRow(p, activeId) {
    const li = document.createElement("li");
    li.className = "wan-profile-row";

    const main = document.createElement("div");
    main.className = "wan-row-main";
    const ssid = document.createElement("strong");
    ssid.className = "wan-row-ssid";
    ssid.textContent = p.ssid;
    if (activeId === p.id) {
      const tag = document.createElement("span");
      tag.style.color = "var(--color-success)";
      tag.style.fontSize = "0.7rem";
      tag.style.marginLeft = "8px";
      tag.textContent = "(active)";
      ssid.appendChild(tag);
    }
    main.appendChild(ssid);

    const meta = document.createElement("div");
    meta.className = "wan-row-meta";
    const sec = document.createElement("span");
    sec.className = "wan-sec-badge";
    sec.dataset.sec = p.security || (p.psk_ref ? "wpa2-psk" : "open");
    sec.textContent = securityLabel(sec.dataset.sec);
    meta.appendChild(sec);
    const band = (p.band || "auto").toLowerCase();
    const bandLabel = band === "a" ? "5 GHz" : band === "bg" ? "2.4 GHz" : "Auto";
    const bandSpan = document.createElement("span");
    bandSpan.textContent = bandLabel;
    meta.appendChild(bandSpan);
    if (p.psk_ref) {
      const ref = document.createElement("span");
      ref.style.fontFamily = "var(--font-mono, ui-monospace, monospace)";
      ref.textContent = p.psk_ref;
      meta.appendChild(ref);
    }
    if (p.bssid) {
      const bs = document.createElement("span");
      bs.style.fontFamily = "var(--font-mono, ui-monospace, monospace)";
      bs.textContent = `pinned ${p.bssid}`;
      meta.appendChild(bs);
    }
    // ``channel`` is stamped by the last successful connect - the answer
    // to "which channel is this (pinned) network on?".
    if (p.channel != null) {
      const ch = document.createElement("span");
      ch.className = "wan-ch-pill";
      ch.textContent = `ch ${p.channel}`;
      meta.appendChild(ch);
    }
    if (p.allow_weak_signal) {
      const weak = document.createElement("span");
      weak.textContent = "weak-signal override";
      weak.style.color = "var(--color-warning, orange)";
      meta.appendChild(weak);
    }
    main.appendChild(meta);

    const idLine = document.createElement("div");
    idLine.style.fontSize = "0.68rem";
    idLine.style.color = "var(--color-text-muted)";
    idLine.style.fontFamily = "var(--font-mono, ui-monospace, monospace)";
    idLine.textContent = `id ${p.id}`;  // FULL id, never truncated
    main.appendChild(idLine);

    li.appendChild(main);

    const actions = document.createElement("div");
    actions.className = "wan-row-actions";
    const setActive = document.createElement("button");
    setActive.type = "button";
    setActive.className = "btn-ghost";
    setActive.textContent = "Set active";
    setActive.addEventListener("click", async () => {
      const rr = await api(`/api/admin/wan/profiles/${encodeURIComponent(p.id)}/set-active`, { method: "POST" });
      if (rr && rr.ok) refreshProfiles();
    });
    actions.appendChild(setActive);

    const del = document.createElement("button");
    del.type = "button";
    del.className = "btn-ghost";
    del.textContent = "Delete";
    del.addEventListener("click", async () => {
      const rr = await api(`/api/admin/wan/profiles/${encodeURIComponent(p.id)}`, { method: "DELETE" });
      if (rr && rr.ok) refreshProfiles();
    });
    actions.appendChild(del);

    li.appendChild(actions);
    return li;
  }
  function renderSavedState(stored, ssid) {
    if (portalMeta) {
      portalMeta.textContent = stored ? "✓ saved" : "not set";
      portalMeta.dataset.saved = stored ? "1" : "";
    }
    if (stored) {
      setStatus(portalStatus, `Credentials saved for ${ssid} (hidden; type to replace).`, "ok");
      if (portalUserInput && !portalUserInput.value) portalUserInput.placeholder = "saved (type to replace)";
      if (portalPassInput && !portalPassInput.value) portalPassInput.placeholder = "•••••• saved (type to replace)";
    } else {
      setStatus(portalStatus, "No credentials saved for this profile yet.", null);
      if (portalUserInput) portalUserInput.placeholder = "Portal username";
      if (portalPassInput) portalPassInput.placeholder = "Portal password";
    }
  }
  function renderWarpSection(data) {
    if (!warpStatusLine || !data) return;
    const nm = data.nm || {};
    const wg = data.wg || {};
    const trace = data.trace || {};
    // Cloudflare's ``warp`` field: ``off`` | ``on`` (free) | ``plus`` (paid).
    // Both ``on`` and ``plus`` mean traffic is tunnelled.
    const warpActive = trace.warp === "on" || trace.warp === "plus";
    if (!nm.present) setStatus(warpStatusLine, "Off - no NM connection (clean)", "ok");
    else if (!nm.active) setStatus(warpStatusLine, "Off - connection idle", "ok");
    else if (warpActive) {
      const tier = trace.warp === "plus" ? "WARP+" : "WARP";
      setStatus(warpStatusLine, `${tier} on - edge ${trace.colo || "?"} (${trace.ip || "?"})`, "ok");
    } else {
      setStatus(warpStatusLine, "Active but trace says warp=off (anomaly)", "warn");
    }

    if (warpTraceLine) {
      const parts = [];
      if (trace.warp != null) parts.push(`warp=${trace.warp}`);
      if (trace.ip) parts.push(`ip=${trace.ip}`);
      if (trace.colo) parts.push(`colo=${trace.colo}`);
      if (nm.present && nm.active && wg.latest_handshake) parts.push(`hs ${wg.latest_handshake}`);
      if (nm.present && nm.autoconnect && nm.autoconnect !== "no") parts.push(`autoconnect=${nm.autoconnect} ⚠`);
      warpTraceLine.textContent = parts.join("  ·  ");
    }
    if (warpUpBtn) warpUpBtn.disabled = nm.active === true;
    if (warpDownBtn) warpDownBtn.disabled = !nm.present;
    // Never clear warpGateBanner here: this runs on every 5-30s status
    // poll and was wiping the gate-refusal explanation the warp-up click
    // handler had just written. The up/down handlers own the banner and
    // clear it themselves at the start of each action.
  }

  return { renderScanRow, renderProfileRow, renderSavedState, renderWarpSection };
};
