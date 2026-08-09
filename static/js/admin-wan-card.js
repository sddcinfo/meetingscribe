// Admin WAN card - CSP-clean external script, vanilla DOM.
//
// Drives the unified WAN management surface inside #wan-card:
// * glanceable status pills (connectivity + channel match + route + WARP)
// * captive-portal banner (auto-shows when STA in portal/limited)
// * per-iface compact status (wired + STA + AP)
// * scan with security badges + channel pills (match/mismatch)
// * profile add + saved list
// * WARP section (gated on connectivity=full server-side)
//
// All status fields are server-derived - no client-side state fork.
// REST surface:
// GET /api/admin/wan/status - composite wired+sta+ap
// GET /api/admin/wan/scan - networks + ap_channel
// GET /api/admin/wan/profiles - list + active_id
// POST /api/admin/wan/profiles - create
// POST /api/admin/wan/up - bring up active profile
// POST /api/admin/wan/down - tear down
// GET /api/admin/warp/status + POST up/down - WARP overlay

(function () {
  const root = document.getElementById("wan-card");
  if (!root) return;

  // ── DOM hooks ─────────────────────────────────────────────────
  const headline = root.querySelector(".wan-headline");
  const pillConn = root.querySelector(".wan-pill-conn");
  const pillAp = root.querySelector(".wan-pill-ap");
  const pillWarp = root.querySelector(".wan-pill-warp");

  const portalBanner = root.querySelector(".wan-portal-banner");
  const portalLinkBtn = root.querySelector(".wan-portal-link-btn");
  const portalUrlCode = root.querySelector(".wan-portal-url");

  const primaryBlock = root.querySelector(".wan-primary");
  const primaryBtn = root.querySelector(".wan-primary-btn");
  const primaryStatus = primaryBlock ? primaryBlock.querySelector(".wan-action-status") : null;

  const wiredLine = root.querySelector(".wan-wired-line");
  const wifiLine = root.querySelector(".wan-wifi-line");
  const apLine = root.querySelector(".wan-ap-line");

  const discScan = root.querySelector(".wan-disclosure-scan");
  const discProfiles = root.querySelector(".wan-disclosure-profiles");
  const discAdd = root.querySelector(".wan-disclosure-add");
  const discAdvanced = root.querySelector(".wan-disclosure-advanced");
  const profilesMetaEl = root.querySelector(".wan-profiles-meta");
  const advancedMetaEl = root.querySelector(".wan-advanced-meta");

  // Prefer-Wi-Fi-over-LAN toggle (Advanced section). Present on the
  // :4443 net-daemon shell; null on the main :443 SPA - handlers guard.
  const preferStaToggle = root.querySelector(".wan-prefer-sta-toggle");
  const preferStaStatus = root.querySelector(".wan-prefer-status");

  const scanBtn = root.querySelector(".wan-scan-btn");
  const scanStatus = root.querySelector(".wan-scan-status");
  const scanResults = root.querySelector(".wan-scan-results");

  const ssidInput = root.querySelector(".wan-ssid-input");
  const pskInput = root.querySelector(".wan-psk-input");
  const bandRadios = root.querySelectorAll('input[name="wan-band"]');
  const addBtn = root.querySelector(".wan-add-btn");
  const addAndConnectBtn = root.querySelector(".wan-add-and-connect-btn");
  const addStatus = root.querySelector(".wan-add-status");

  const profilesList = root.querySelector(".wan-profiles-list");
  const upBtn = root.querySelector(".wan-up-btn");
  const downBtn = root.querySelector(".wan-down-btn");
  const actionStatus = root.querySelector(".wan-action-status");

  // Captive-portal sign-in (present only on the :4443 net-daemon shell;
  // null on the main :443 SPA - every handler below guards on it).
  const discPortal = root.querySelector(".wan-disclosure-portal");
  const portalMeta = root.querySelector(".wan-portal-meta");
  const portalEmpty = root.querySelector(".wan-portal-empty");
  const portalForm = root.querySelector(".wan-portal-form");
  const portalTargetLine = portalForm ? portalForm.querySelector(".wan-portal-target") : null;
  const portalTypeSel = root.querySelector(".wan-portal-type");
  const portalOriginRow = root.querySelector(".wan-portal-origin-row");
  const portalOriginInput = root.querySelector(".wan-portal-origin-input");
  const portalUserInput = root.querySelector(".wan-portal-user-input");
  const portalPassInput = root.querySelector(".wan-portal-pass-input");
  const portalSaveBtn = root.querySelector(".wan-portal-save-btn");
  const portalLoginBtn = root.querySelector(".wan-portal-login-btn");
  const portalDeleteBtn = root.querySelector(".wan-portal-delete-btn");
  const portalStatus = root.querySelector(".wan-portal-status");
  let portalTargetId = null;
  let portalTargetSsid = null;

  // Last-known state for the state-aware primary CTA.
  let lastStatus = null;
  let lastActiveId = null;

  // ── Tiny DOM utilities ────────────────────────────────────────
  function clearChildren(el) { while (el && el.firstChild) el.removeChild(el.firstChild); }
  function setStatus(el, text, kind) {
    if (!el) return;
    el.textContent = text;
    el.classList.toggle("ok", kind === "ok");
    el.classList.toggle("err", kind === "err");
    el.classList.toggle("warn", kind === "warn");
  }
  function setPill(el, text, state, hidden) {
    if (!el) return;
    el.textContent = text;
    if (state != null) el.dataset.state = state;
    if (hidden) el.setAttribute("hidden", "");
    else el.removeAttribute("hidden");
  }
  async function api(path, opts) {
    try {
      const r = await fetch(path, Object.assign({ credentials: "same-origin" }, opts || {}));
      // Session expired / cookie rotated (e.g. after a service restart):
      // bounce to the sign-in page instead of letting every card fail
      // silently with a generic "Backend error".
      // The output-only HDMI kiosk (data-role="kiosk", no keyboard) must
      // never leave the popout for /auth, so suppress the bounce there.
      if ((r.status === 401 || r.status === 403) && location.pathname !== "/auth"
          && document.body.dataset.role !== "kiosk") {
        location.replace("/auth");
        return null;
      }
      return r;
    } catch (_e) {
      return null;
    }
  }

  // ── Static maps shared with the server-side enum ─────────────
  const SECURITY_LABELS = {
    "open": "Open",
    "owe": "OWE",
    "wpa2-psk": "WPA2/3 Personal",
    "wpa3-sae": "WPA3-SAE",
    "wpa-eap": "WPA-Enterprise",
    "unknown": "Unknown",
  };
  function securityLabel(sec) { return SECURITY_LABELS[sec] || sec || "?"; }

  // 4-bar signal scale from dBm. Same thresholds nmcli's --bars uses.
  function signalBars(dbm) {
    if (typeof dbm !== "number") return 0;
    if (dbm >= -55) return 4;
    if (dbm >= -65) return 3;
    if (dbm >= -75) return 2;
    return 1;
  }

  // ── Header pills + headline + state-aware primary CTA ───────
  function renderHeader(status, warpStatus) {
    const wifi = status?.wifi || {};
    const ap = status?.ap || {};

    // Connectivity pill - primary truth source.
    const connMap = {
      "full": "Online",
      "portal": "Portal pending",
      "limited": "Limited",
      "none": "Offline",
    };
    if (!status) {
      setPill(pillConn, "Loading…", "loading");
    } else if (wifi.up) {
      setPill(pillConn, connMap[wifi.connectivity] || wifi.connectivity || "?", wifi.connectivity || "unknown");
    } else if (status.wired?.up) {
      setPill(pillConn, "Wired uplink", "full");
    } else {
      setPill(pillConn, "Offline", "none");
    }

    // AP pill - only meaningful when AP info is present. Shows
    // channel + client count compactly. Hidden when AP is down.
    if (ap.channel != null) {
      const clients = ap.station_count != null ? `${ap.station_count}c` : "";
      setPill(pillAp, `AP ch ${ap.channel}${clients ? "  " + clients : ""}`, "full");
    } else {
      setPill(pillAp, "AP down", "down", true);
    }

    // WARP pill - concise on/off. Cloudflare's ``warp`` field is
    // tri-state: ``off`` (not tunnelled), ``on`` (free tier), ``plus``
    // (paid WARP+ tier). Both ``on`` and ``plus`` mean traffic IS
    // routed through Cloudflare - treat them identically.
    const warpActive = warpStatus?.trace?.warp === "on" || warpStatus?.trace?.warp === "plus";
    if (!warpStatus) {
      setPill(pillWarp, "WARP …", "loading");
    } else if (warpStatus.nm?.active && warpActive) {
      const tier = warpStatus.trace?.warp === "plus" ? "WARP+" : "WARP";
      setPill(pillWarp, `${tier} · ${warpStatus.trace?.colo || ""}`, "on");
    } else if (warpStatus.nm?.active) {
      setPill(pillWarp, "WARP up (warp=off?)", "mismatch");
    } else {
      setPill(pillWarp, "WARP off", "off");
    }

    // Headline text - one-line human readable summary that sits
    // just under the title.
    if (headline) {
      if (!status) {
        headline.textContent = "Loading…";
      } else if (wifi.up && wifi.ssid) {
        const sig = (typeof wifi.signal_dbm === "number") ? ` · ${wifi.signal_dbm} dBm` : "";
        headline.textContent = `${wifi.ssid}${sig}  →  ${status.active_default || "?"}`;
      } else if (status.wired?.up) {
        headline.textContent = `Wired  →  ${status.wired.lease || "no lease"}`;
      } else {
        headline.textContent = "No active uplink";
      }
    }
  }

  // ── State-aware primary CTA ──────────────────────────────────
  async function renderPrimary(status, profiles) {
    if (!primaryBlock || !primaryBtn) return;
    const wifi = status?.wifi || {};
    const activeId = profiles?.active_id;
    lastActiveId = activeId;

    // Hide the block by default; enable per state below.
    primaryBlock.setAttribute("hidden", "");
    primaryBtn.onclick = null;

    // 1. STA in portal - primary action mirrors the banner ("Open portal")
    if (wifi.connectivity === "portal" && wifi.portal_url) {
      primaryBlock.removeAttribute("hidden");
      primaryBtn.textContent = "Open portal";
      primaryBtn.onclick = () => window.open(wifi.portal_url, "_blank", "noopener,noreferrer");
      return;
    }
    // 2. STA online - offer Disconnect (low-visibility ghost)
    if (wifi.up && wifi.connectivity === "full") {
      primaryBlock.removeAttribute("hidden");
      primaryBtn.textContent = `Disconnect from ${wifi.ssid || "WAN"}`;
      primaryBtn.className = "btn-ghost wan-primary-btn";
      primaryBtn.onclick = async () => {
        setStatus(primaryStatus, "Disconnecting…", "warn");
        const r = await api("/api/admin/wan/down", { method: "POST" });
        if (r && r.ok) { setStatus(primaryStatus, "Disconnected.", "ok"); refreshStatus(); }
        else setStatus(primaryStatus, "Tear-down failed", "err");
      };
      return;
    }
    // 3. Active profile exists, but currently down - "Bring up <ssid>"
    if (activeId) {
      const prof = (profiles?.profiles || []).find(p => p.id === activeId);
      const label = prof ? prof.ssid : "active profile";
      primaryBlock.removeAttribute("hidden");
      primaryBtn.textContent = `Connect to ${label}`;
      primaryBtn.className = "btn-primary wan-primary-btn";
      primaryBtn.onclick = async () => {
        setStatus(primaryStatus, `Bringing up ${label}…`, "warn");
        await postWanUp(activeId, primaryStatus);
        refreshStatus();
      };
      return;
    }
    // 4. No active profile + no uplink - encourage Scan
    if (!activeId && !wifi.up && !(status?.wired?.up)) {
      primaryBlock.removeAttribute("hidden");
      primaryBtn.textContent = "Scan for networks";
      primaryBtn.className = "btn-primary wan-primary-btn";
      primaryBtn.onclick = () => {
        if (discScan) discScan.setAttribute("open", "");
        if (scanBtn) scanBtn.click();
      };
      return;
    }
  }

  // The single wan-up path for every surface (primary CTA, Add & Connect,
  // Advanced "Bring up"). Returns true on success. On a weak-signal
  // rejection it offers the same override the CLI has
  // (--allow-weak-signal) via a confirm dialog and retries once.
  async function postWanUp(id, statusEl, allowWeak) {
    const r = await api("/api/admin/wan/up", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(allowWeak ? { id, allow_weak_signal: true } : { id }),
    });
    if (!r) { setStatus(statusEl, "Network error", "err"); return false; }
    if (r.ok) {
      const body = await r.json().catch(() => ({}));
      const ret = body.retune;
      let msg = `Up · ${body.associated_bss || ""}`;
      if (ret && ret.applied) {
        msg += `  ·  AP retuned to ch ${ret.target_channel}`;
        if (ret.clients > 0) msg += ` (${ret.clients} client${ret.clients === 1 ? "" : "s"} bounced)`;
      }
      setStatus(statusEl, msg.trim(), "ok");
      return true;
    }
    const body = await r.json().catch(() => ({}));
    if (body.error_code === "uplink_too_weak" && !allowWeak) {
      const best = typeof body.best_dbm === "number" ? `${Math.round(body.best_dbm)} dBm` : "unknown";
      const floor = typeof body.floor_dbm === "number" ? `${Math.round(body.floor_dbm)} dBm` : "the floor";
      const q = `Strongest signal is ${best} (usable floor ${floor}). `
        + "A weak uplink can drop out and destabilize the hotspot. Connect anyway?";
      // Both surfaces stamp window.confirmDialog (the SPA via
      // modal-system.bootstrap, the :4443 console via modal.js); no
      // native-popup fallback (ui-style rule 1). Missing dialog =
      // decline, the weak-signal status line below explains why.
      const go = window.confirmDialog
        ? await window.confirmDialog("Weak Wi-Fi signal", q, "Connect anyway", false)
        : false;
      if (go) return postWanUp(id, statusEl, true);
      setStatus(statusEl, `Not connected - signal too weak (best ${best}).`, "err");
      return false;
    }
    const human = {
      "ssid_not_visible": "Network not visible in scan - move closer or rescan.",
      "guests_connected": "Guests are connected to the hotspot - retuning would drop them.",
      "psk_resolve_failed": "The stored Wi-Fi password could not be read - re-enter it.",
      "bss_drift": "Joined a different access point than expected - try again.",
    }[body.error_code];
    const detail = human || body.error || body.error_code || `HTTP ${r.status}`;
    setStatus(statusEl, `${r.status === 422 ? "Rejected" : "Failed"}: ${detail}`, "err");
    return false;
  }

  // ── Portal banner ────────────────────────────────────────────
  function renderPortalBanner(status) {
    if (!portalBanner) return;
    const wifi = status?.wifi || {};
    const conn = wifi.connectivity;
    const url = wifi.portal_url;
    const show = (conn === "portal" || conn === "limited") && !!url;
    if (!show) {
      portalBanner.setAttribute("hidden", "");
      return;
    }
    portalBanner.removeAttribute("hidden");
    if (portalLinkBtn) portalLinkBtn.href = url;
    if (portalUrlCode) portalUrlCode.textContent = url;
  }

  // ── Per-iface compact status ─────────────────────────────────
  function describeWired(w) {
    if (!w) return "-";
    const parts = [w.up ? "UP" : "DOWN"];
    if (w.lease) parts.push(`lease ${w.lease}`);
    if (w.route_metric != null) parts.push(`metric ${w.route_metric}`);
    if (w.default_route) parts.push("default");
    return parts.join("  ·  ");
  }
  function describeSta(w) {
    if (!w) return "-";
    const parts = [w.up ? "UP" : "DOWN"];
    if (w.ssid) parts.push(w.ssid);
    if (w.bssid) parts.push(w.bssid);
    if (typeof w.signal_dbm === "number") parts.push(`${w.signal_dbm} dBm`);
    if (w.lease) parts.push(`lease ${w.lease}`);
    if (w.connectivity) parts.push(`conn ${w.connectivity}`);
    return parts.join("  ·  ");
  }
  function describeAp(ap) {
    if (!ap) return "-";
    const parts = [];
    if (ap.channel != null) parts.push(`ch ${ap.channel}`);
    if (ap.station_count != null) {
      parts.push(`${ap.station_count} client${ap.station_count === 1 ? "" : "s"}`);
    }
    return parts.length ? parts.join("  ·  ") : "(idle)";
  }

  // ── Status / poll cadence ────────────────────────────────────
  let pollHandle = null;
  let lastConnectivity = null;

  async function refreshStatus() {
    const [statusResp, warpResp, profilesResp] = await Promise.all([
      api("/api/admin/wan/status"),
      api("/api/admin/warp/status"),
      api("/api/admin/wan/profiles"),
    ]);
    let status = null;
    let warpStatus = null;
    let profiles = null;
    if (statusResp && statusResp.ok) status = await statusResp.json();
    if (warpResp && warpResp.ok) warpStatus = await warpResp.json();
    if (profilesResp && profilesResp.ok) profiles = await profilesResp.json();
    if (!status) {
      setPill(pillConn, "Backend error", "error");
      return;
    }
    lastStatus = status;

    renderHeader(status, warpStatus);
    renderPortalBanner(status);
    await renderPrimary(status, profiles);
    await renderPortal(profiles);

    if (wiredLine) wiredLine.textContent = describeWired(status.wired);
    if (wifiLine) wifiLine.textContent = describeSta(status.wifi);
    if (apLine) apLine.textContent = describeAp(status.ap);

    // Disclosure meta - small unobtrusive counts on the summaries.
    if (profilesMetaEl && profiles) {
      const n = (profiles.profiles || []).length;
      profilesMetaEl.textContent = n === 0 ? "" : `${n} saved`;
      // Auto-open if at least one profile and the operator hasn't
      // touched the disclosure yet.
      if (n > 0 && discProfiles && !discProfiles.hasAttribute("data-touched")) {
        discProfiles.setAttribute("open", "");
      }
    }
    if (advancedMetaEl) {
      const conn = status?.wifi?.connectivity || "?";
      advancedMetaEl.textContent = `connectivity ${conn}`;
    }

    // Reflect the live prefer-STA posture - but never clobber the toggle
    // while the operator's own change request is in flight (data-busy).
    if (preferStaToggle && typeof status.prefer_sta === "boolean" && !preferStaToggle.dataset.busy) {
      preferStaToggle.checked = status.prefer_sta;
    }

    // Drive WARP-section internal state.
    renderWarpSection(warpStatus);

    // Adaptive poll cadence: fast (5s) while connectivity is non-full,
    // slow (30s) once full. Mirrors the server-side _poll_captive_state.
    const conn = status?.wifi?.connectivity;
    if (conn !== lastConnectivity) {
      lastConnectivity = conn;
      schedulePoll();
    }
  }

  // Mark disclosures as touched so the auto-open heuristic stops
  // overriding the operator's intent after they collapse a section.
  for (const d of [discScan, discProfiles, discAdd, discPortal, discAdvanced]) {
    if (d) d.addEventListener("toggle", () => d.setAttribute("data-touched", "1"));
  }

  // Prefer-Wi-Fi-over-LAN toggle → POST /api/admin/wan/prefer-sta.
  if (preferStaToggle) {
    preferStaToggle.addEventListener("change", async () => {
      const enable = preferStaToggle.checked;
      preferStaToggle.dataset.busy = "1";
      preferStaToggle.disabled = true;
      setStatus(preferStaStatus, enable ? "Switching to Wi-Fi preferred…" : "Switching to wired preferred…", null);
      const r = await api("/api/admin/wan/prefer-sta", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enable }),
      });
      delete preferStaToggle.dataset.busy;
      preferStaToggle.disabled = false;
      if (r && r.ok) {
        const d = await r.json().catch(() => ({}));
        const route = d && d.default_route ? ` (default route: ${d.default_route})` : "";
        setStatus(
          preferStaStatus,
          enable
            ? `Wi-Fi preferred - wins over wired LAN${route}.`
            : `Wired LAN preferred - Wi-Fi is hot standby${route}.`,
          "ok",
        );
        refreshStatus();
      } else {
        // Revert the visual state and surface the error.
        preferStaToggle.checked = !enable;
        let detail = "";
        if (r) { const e = await r.json().catch(() => ({})); if (e && e.detail) detail = ` (${e.detail})`; }
        setStatus(preferStaStatus, `Couldn't change uplink preference${detail}.`, "err");
      }
    });
  }

  function schedulePoll() {
    if (pollHandle) window.clearInterval(pollHandle);
    const interval = (lastConnectivity === "full" || lastConnectivity == null) ? 30000 : 5000;
    pollHandle = window.setInterval(refreshStatus, interval);
  }

  // ── Scan rendering with security badges + channel pills ─────
  function getBandValue() {
    for (const r of bandRadios) if (r.checked) return r.value;
    return "auto";
  }
  function setBandValue(v) {
    for (const r of bandRadios) r.checked = (r.value === v);
  }
  function isOpenMode() { return root.dataset.openMode === "1"; }
  function setOpenMode(on) {
    root.dataset.openMode = on ? "1" : "";
    if (!pskInput) return;
    pskInput.disabled = !!on;
    pskInput.placeholder = on
      ? "(open network - no password)"
      : "Wi-Fi password (8-63 chars)";
    if (on) pskInput.value = "";
  }

  async function refreshScan() {
    setStatus(scanStatus, "Scanning…", "warn");
    const r = await api("/api/admin/wan/scan");
    clearChildren(scanResults);
    if (!r || !r.ok) return setStatus(scanStatus, "Scan failed", "err");
    const data = await r.json();
    const networks = data.networks || [];
    const apChannel = data.ap_channel;
    setStatus(scanStatus, `Found ${networks.length} networks`, "ok");
    for (const n of networks) {
      scanResults.appendChild(renderScanRow(n, apChannel));
    }
  }

  if (scanBtn) scanBtn.addEventListener("click", refreshScan);

  // ── Profile add ──────────────────────────────────────────────
  if (ssidInput) {
    ssidInput.addEventListener("input", () => {
      if (isOpenMode()) setOpenMode(false);
    });
  }

  async function addProfile() {
    const ssid = (ssidInput.value || "").trim();
    const psk = pskInput.value || "";
    const openMode = isOpenMode();
    if (!ssid) {
      setStatus(addStatus, "SSID is required", "err");
      return null;
    }
    if (!openMode && (psk.length < 8 || psk.length > 63)) {
      setStatus(addStatus, "Wi-Fi password must be 8-63 characters (or click Use on an OPEN network)", "err");
      return null;
    }
    const band = getBandValue();
    const body = openMode
      ? { ssid, security: "open", band }
      : { ssid, security: "wpa2-psk", psk, band };
    const r = await api("/api/admin/wan/profiles", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!r) { setStatus(addStatus, "Network error", "err"); return null; }
    if (r.status === 422) {
      const errBody = await r.json().catch(() => ({}));
      setStatus(addStatus, `Rejected: ${errBody.error || r.status}`, "err");
      return null;
    }
    if (!r.ok) { setStatus(addStatus, `Failed (${r.status})`, "err"); return null; }
    // 201 = fresh create; 200 {existing: true} = the same (ssid,
    // security) was already saved and got updated in place.
    return await r.json();
  }

  if (addBtn) addBtn.addEventListener("click", async () => {
    const created = await addProfile();
    if (!created || !created.profile) return;
    const verb = created.existing ? "Updated saved profile" : "Added";
    setStatus(addStatus, `${verb} (id ${created.profile.id}).`, "ok");
    ssidInput.value = ""; pskInput.value = ""; setOpenMode(false);
    refreshProfiles();
  });

  if (addAndConnectBtn) addAndConnectBtn.addEventListener("click", async () => {
    const created = await addProfile();
    if (!created || !created.profile) return;
    const prof = created.profile;
    setStatus(
      addStatus,
      created.existing ? "Updated saved profile; connecting…" : "Added; connecting…",
      "warn",
    );
    const sa = await api(
      `/api/admin/wan/profiles/${encodeURIComponent(prof.id)}/set-active`,
      { method: "POST" }
    );
    if (!sa || !sa.ok) { setStatus(addStatus, "set-active failed", "err"); refreshProfiles(); return; }
    const ok = await postWanUp(prof.id, addStatus);
    if (ok) { ssidInput.value = ""; pskInput.value = ""; setOpenMode(false); }
    refreshProfiles();
    refreshStatus();
  });

  // ── Saved profiles ───────────────────────────────────────────
  async function refreshProfiles() {
    const r = await api("/api/admin/wan/profiles");
    if (!r || !r.ok) return;
    const data = await r.json();
    clearChildren(profilesList);
    for (const p of data.profiles || []) {
      profilesList.appendChild(renderProfileRow(p, data.active_id));
    }
  }

  // ── Captive portal sign-in (net-daemon :4443 surface only) ───
  function syncPortalOriginVisibility() {
    if (!portalOriginRow || !portalTypeSel) return;
    if (portalTypeSel.value === "generic_form") portalOriginRow.removeAttribute("hidden");
    else portalOriginRow.setAttribute("hidden", "");
  }
  if (portalTypeSel) portalTypeSel.addEventListener("change", syncPortalOriginVisibility);

  async function renderPortal(profiles) {
    if (!discPortal) return; // not present on the main :443 SPA
    const activeId = profiles && profiles.active_id;
    const prof = activeId && (profiles.profiles || []).find((p) => p.id === activeId);
    if (!prof) {
      portalTargetId = null;
      portalTargetSsid = null;
      if (portalEmpty) portalEmpty.removeAttribute("hidden");
      if (portalForm) portalForm.setAttribute("hidden", "");
      if (portalMeta) portalMeta.textContent = "";
      return;
    }
    portalTargetId = prof.id;
    portalTargetSsid = prof.ssid;
    if (portalEmpty) portalEmpty.setAttribute("hidden", "");
    if (portalForm) portalForm.removeAttribute("hidden");
    if (portalTargetLine) portalTargetLine.textContent = `Active profile: ${prof.ssid}`;
    // Presence + strategy only - the stored secret is NEVER returned.
    const r = await api(`/api/admin/wan/portal-creds?id=${encodeURIComponent(prof.id)}`);
    if (r && r.ok) {
      const d = await r.json();
      if (portalTypeSel && d.portal_type) portalTypeSel.value = d.portal_type;
      if (portalOriginInput) portalOriginInput.value = d.portal_origin || "";
      syncPortalOriginVisibility();
      renderSavedState(d.stored, prof.ssid);
    }
  }

  // Clear, persistent "is a credential saved?" indicator. Runs on every load
  // (not just right after Save) so the collapsed summary + the form both make
  // the saved state obvious. The secret itself is never shown.
  // (renderSavedState lives in admin-wan-card-render.js - see factory below.)

  if (portalSaveBtn)
    portalSaveBtn.addEventListener("click", async () => {
      if (!portalTargetId) return setStatus(portalStatus, "No active profile", "err");
      const username = ((portalUserInput && portalUserInput.value) || "").trim();
      const password = (portalPassInput && portalPassInput.value) || "";
      if (!username || !password) {
        return setStatus(portalStatus, "Username and password are required", "err");
      }
      const body = {
        id: portalTargetId,
        username,
        password,
        portal_type: portalTypeSel ? portalTypeSel.value : "cisco_ise",
      };
      if (portalOriginInput && portalOriginInput.value.trim()) {
        body.portal_origin = portalOriginInput.value.trim();
      }
      setStatus(portalStatus, "Saving…", "warn");
      const r = await api("/api/admin/wan/portal-creds", {
        method: "PUT",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(body),
      });
      if (!r) return setStatus(portalStatus, "Network error", "err");
      if (r.ok) {
        const n = password.length;
        // Never display the secret; clear the inputs after a successful write.
        if (portalUserInput) portalUserInput.value = "";
        if (portalPassInput) portalPassInput.value = "";
        renderSavedState(true, portalTargetSsid);
        setStatus(portalStatus, `Stored (${n}-char password). Not shown again.`, "ok");
      } else {
        const d = await r.json().catch(() => ({}));
        setStatus(portalStatus, `Save failed: ${d.error || r.status}`, "err");
      }
    });

  if (portalLoginBtn)
    portalLoginBtn.addEventListener("click", async () => {
      if (!portalTargetId) return setStatus(portalStatus, "No active profile", "err");
      setStatus(portalStatus, "Signing in…", "warn");
      const r = await api("/api/admin/wan/portal-login", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ id: portalTargetId }),
      });
      if (!r) return setStatus(portalStatus, "Network error", "err");
      const d = await r.json().catch(() => ({}));
      if (r.ok && d.ok) {
        setStatus(portalStatus, d.message || "Signed in.", "ok");
        refreshStatus();
      } else {
        setStatus(portalStatus, d.message || `Sign-in failed (${r.status})`, "err");
      }
    });

  if (portalDeleteBtn)
    portalDeleteBtn.addEventListener("click", async () => {
      if (!portalTargetId) return;
      if (window.confirmDialog) {
        const ok = await window.confirmDialog(
          "Delete portal credentials?",
          `Remove stored sign-in credentials for ${portalTargetSsid || "this profile"}?`,
          "Delete",
          true,
        );
        if (!ok) return;
      }
      setStatus(portalStatus, "Deleting…", "warn");
      const r = await api(
        `/api/admin/wan/portal-creds?id=${encodeURIComponent(portalTargetId)}`,
        { method: "DELETE" },
      );
      if (r && r.ok) {
        renderSavedState(false, portalTargetSsid);
        setStatus(portalStatus, "Credentials deleted.", "ok");
      } else {
        setStatus(portalStatus, "Delete failed", "err");
      }
    });

  if (upBtn) upBtn.addEventListener("click", async () => {
    setStatus(actionStatus, "Bringing up active WAN…", "warn");
    const pres = await api("/api/admin/wan/profiles");
    if (!pres || !pres.ok) return setStatus(actionStatus, "No profile list", "err");
    const pdata = await pres.json();
    if (!pdata.active_id) return setStatus(actionStatus, "No active profile - use Set active", "err");
    if (await postWanUp(pdata.active_id, actionStatus)) refreshStatus();
  });

  if (downBtn) downBtn.addEventListener("click", async () => {
    setStatus(actionStatus, "Tearing down…", "warn");
    const r = await api("/api/admin/wan/down", { method: "POST" });
    if (r && r.ok) { setStatus(actionStatus, "WAN down.", "ok"); refreshStatus(); }
    else setStatus(actionStatus, "Tear-down failed", "err");
  });

  // Egress posture is fixed (admin-authenticated → WAN); there is no
  // mode selector. The advanced section shows connectivity status only.

  // ── WARP section ─────────────────────────────────────────────
  const warpStatusLine = root.querySelector(".warp-status-line");
  const warpTraceLine = root.querySelector(".warp-trace-line");
  const warpGateBanner = root.querySelector(".warp-gate-banner");
  const warpUpBtn = root.querySelector(".warp-up-btn");
  const warpDownBtn = root.querySelector(".warp-down-btn");
  const warpActionStatus = root.querySelector(".warp-action-status");
  const warpLicenseInput = root.querySelector(".warp-license-input");
  const warpLicenseBtn = root.querySelector(".warp-license-btn");
  const warpLicenseStatus = root.querySelector(".warp-license-status");

  // ── Render helpers - sourced from the companion classic script ──
  // window.__wanCardRender is defined by admin-wan-card-render.js, which is
  // loaded immediately before this file. The four functions below were split
  // out verbatim to keep both files under the 1000-line ceiling; they close
  // over exactly the DOM hooks + utility/sibling functions passed in ctx.
  // This factory call sits AFTER every hook + sibling function it needs is
  // defined (all DOM hooks above, plus securityLabel / signalBars /
  // setBandValue / setOpenMode / setStatus / api / refreshProfiles) and
  // BEFORE the first call to any of them (all callers are functions invoked at
  // runtime, the earliest at the refreshStatus() init below).
  // Hard dependency: every HTML mount point of this card (:443 SPA pages AND
  // static/net-daemon-shell.html on :4443) must load admin-wan-card-render.js
  // first. Fail loudly instead of throwing a silent TypeError that kills the
  // whole card with no operator-visible symptom.
  if (typeof window.__wanCardRender !== "function") {
    setPill(pillConn, "UI wiring error", "error");
    console.error(
      "admin-wan-card: admin-wan-card-render.js was not loaded before "
      + "admin-wan-card.js - add its <script> tag to this page."
    );
    return;
  }
  const { renderScanRow, renderProfileRow, renderSavedState, renderWarpSection } =
    window.__wanCardRender({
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
      securityLabel,
      signalBars,
      setBandValue,
      setOpenMode,
      setStatus,
      api,
      refreshProfiles,
    });

  function _renderGateRefusal(detail) {
    if (!warpGateBanner) return;
    clearChildren(warpGateBanner);
    const label = document.createElement("strong");
    label.textContent = "WARP gate refused: ";
    warpGateBanner.appendChild(label);
    const text = document.createElement("span");
    const line = (detail || "").replace(/\x1b\[[0-9;]*m/g, "").split(/\r?\n/).find(l => l.trim()) || "(no detail)";
    text.textContent = line;
    warpGateBanner.appendChild(text);
    warpGateBanner.classList.remove("ok");
    warpGateBanner.classList.add("err");
    const m = (detail || "").match(/Portal URL:\s*(\S+)/);
    if (m) {
      warpGateBanner.appendChild(document.createElement("br"));
      const link = document.createElement("a");
      link.href = m[1]; link.target = "_blank"; link.rel = "noopener noreferrer";
      link.textContent = m[1];
      warpGateBanner.appendChild(link);
    }
  }

  if (warpUpBtn) warpUpBtn.addEventListener("click", async () => {
    setStatus(warpActionStatus, "Bringing WARP up…", "warn");
    if (warpGateBanner) warpGateBanner.textContent = "";
    const r = await api("/api/admin/warp/up", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({}),
    });
    if (!r) return setStatus(warpActionStatus, "Network error", "err");
    if (r.ok) { setStatus(warpActionStatus, "WARP is up.", "ok"); refreshStatus(); return; }
    if (r.status === 422) {
      const body = await r.json().catch(() => ({}));
      _renderGateRefusal(body.detail || "");
      setStatus(warpActionStatus, "Gate refused - see banner above.", "err");
      refreshStatus();
      return;
    }
    setStatus(warpActionStatus, `Failed (${r.status})`, "err");
  });

  if (warpDownBtn) warpDownBtn.addEventListener("click", async () => {
    setStatus(warpActionStatus, "Tearing WARP down…", "warn");
    if (warpGateBanner) warpGateBanner.textContent = "";
    const r = await api("/api/admin/warp/down", { method: "POST" });
    if (!r) return setStatus(warpActionStatus, "Network error", "err");
    if (r.ok) setStatus(warpActionStatus, "WARP off (NM connection deleted).", "ok");
    else {
      const body = await r.json().catch(() => ({}));
      setStatus(warpActionStatus, `Tear-down failed: ${body.detail || r.status}`, "err");
    }
    refreshStatus();
  });

  // WARP+ license: paste a key to upgrade free -> WARP+. The server applies it
  // account-side and preserves the current tunnel state (a license never turns
  // WARP on). The key is secret: POST it once, never echo it back; the server
  // redacts it from any error detail.
  if (warpLicenseBtn) warpLicenseBtn.addEventListener("click", async () => {
    const key = (warpLicenseInput && warpLicenseInput.value || "").trim();
    if (!key) { setStatus(warpLicenseStatus, "Enter a license key", "warn"); return; }
    warpLicenseBtn.disabled = true;
    setStatus(warpLicenseStatus, "Applying WARP+ license…", "warn");
    try {
      const r = await api("/api/admin/warp/license", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ license_key: key }),
      });
      if (!r) return setStatus(warpLicenseStatus, "Network error", "err");
      if (r.ok) {
        if (warpLicenseInput) warpLicenseInput.value = "";
        setStatus(warpLicenseStatus, "WARP+ license applied.", "ok");
        refreshStatus();
        return;
      }
      const body = await r.json().catch(() => ({}));
      if (r.status === 400 && body.error === "invalid_license_format") {
        setStatus(warpLicenseStatus, "That does not look like a license key.", "err");
        return;
      }
      setStatus(warpLicenseStatus, `Failed: ${body.detail || body.error || r.status}`, "err");
    } finally {
      warpLicenseBtn.disabled = false;
    }
  });

  // ── Init + pause on hidden tab ───────────────────────────────
  refreshStatus();
  refreshProfiles();
  schedulePoll();

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      if (pollHandle) { window.clearInterval(pollHandle); pollHandle = null; }
    } else {
      if (!pollHandle) schedulePoll();
      refreshStatus();
    }
  });
  window.addEventListener("beforeunload", () => {
    if (pollHandle) window.clearInterval(pollHandle);
  });
})();
