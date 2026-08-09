// Admin Provision card - CSP-clean external script, vanilla DOM.
//
// Drives the GB10 PXE-provisioning surface inside #provision-card on the
// net-daemon admin shell (https://10.42.0.1:4443/). The CLI is the source
// of truth - this card only shells through the REST router:
// GET /api/admin/provision/status - server + ISO + helm state
// GET /api/admin/provision/clients - in-flight per-MAC progress
// POST /api/admin/provision/up - start the server (streamed)
// POST /api/admin/provision/down - tear down (streamed)
// POST /api/admin/provision/build-images - build images (streamed)
// GET /api/admin/provision/events (SSE) - live dnsmasq + heartbeats
//
// All status fields are server-derived - no client-side state fork. 403
// handling is global (status-poll.js redirects to /auth), so there is no
// per-card auth shim here.

(function () {
  const root = document.getElementById("provision-card");
  if (!root) return;

  // ── DOM hooks ─────────────────────────────────────────────────
  const headline = root.querySelector(".provision-headline");
  const pillServer = root.querySelector(".provision-pill-server");
  const pillIso = root.querySelector(".provision-pill-iso");
  const pillClients = root.querySelector(".provision-pill-clients");

  const primaryBlock = root.querySelector(".provision-primary");
  const primaryBtn = root.querySelector(".provision-primary-btn");
  const primaryStatus = root.querySelector(".provision-action-status");

  const discClients = root.querySelector(".provision-disclosure-clients");
  const clientsMeta = root.querySelector(".provision-clients-meta");
  const clientsList = root.querySelector(".provision-clients-list");

  const discEvents = root.querySelector(".provision-disclosure-events");
  const eventsLog = root.querySelector(".provision-events-log");

  // Last-known state for the state-aware primary CTA + Down confirm.
  let lastStatus = null;
  let lastClients = [];
  let busy = false; // a streamed up/down/build is in progress
  let evtSource = null;

  // Canonical onboard stage order (mirrors the server-side OnboardStage
  // enum used by provision-api heartbeats). Used to render the progress
  // chips in order; unknown stages are appended verbatim.
  const STAGE_ORDER = [
    "dhcp_offer",
    "autoinstall_start",
    "bootstrap",
    "venv_setup",
    "clone",
    "models",
    "deploy",
    "validate",
  ];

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
      // Session expired / cookie rotated: bounce to sign-in rather than
      // failing silently. Shared behavior with the WAN + System cards.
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

  // ── Header pills + headline ──────────────────────────────────
  function renderHeader(status, clients) {
    const up = !!(status && status.up);
    const iso = (status && status.staged_artifacts && status.staged_artifacts.iso) || null;
    const lanIface = (status && status.lan_iface) || null;
    const nClients = clients.length;

    // Server pill - up/down truth source.
    if (!status) {
      setPill(pillServer, "Server…", "loading");
    } else if (up) {
      setPill(pillServer, lanIface ? `Server up · ${lanIface}` : "Server up", "up");
    } else {
      setPill(pillServer, "Server down", "down");
    }

    // ISO pill - whether the boot artifacts are staged.
    if (!status) {
      setPill(pillIso, "ISO…", "loading");
    } else if (iso) {
      const codename = iso.ubuntu_codename ? ` · ${iso.ubuntu_codename}` : "";
      setPill(pillIso, `ISO staged${codename}`, "up");
    } else {
      setPill(pillIso, "ISO not staged", "idle");
    }

    // Clients pill - only when at least one host is in-flight.
    if (nClients > 0) {
      setPill(pillClients, `${nClients} client${nClients === 1 ? "" : "s"}`, "booting", false);
    } else {
      setPill(pillClients, "0 clients", "idle", true);
    }

    // Headline - one-line human summary.
    if (headline) {
      if (!status) {
        headline.textContent = "Loading…";
      } else if (busy) {
        headline.textContent = "Working…";
      } else if (!up) {
        headline.textContent = "Server down - press Start to begin provisioning";
      } else if (nClients > 0) {
        const first = clients[0];
        const stage = first && first.current_stage ? ` - stage: ${first.current_stage}` : "";
        headline.textContent = `${nClients} client${nClients === 1 ? "" : "s"} booting${stage}`;
      } else {
        headline.textContent = "Server up - waiting for a fresh GB10 on the LAN";
      }
    }
  }

  // ── State-aware primary CTA ──────────────────────────────────
  function renderPrimary(status, clients) {
    if (!primaryBlock || !primaryBtn) return;
    const up = !!(status && status.up);

    primaryBlock.removeAttribute("hidden");
    primaryBtn.onclick = null;
    primaryBtn.disabled = busy;

    if (busy) {
      primaryBtn.textContent = "Working…";
      primaryBtn.className = "btn-primary provision-primary-btn";
      return;
    }

    if (!up) {
      // Server down → Start (which stages artifacts + Helm-installs).
      primaryBtn.textContent = "Start provisioning server";
      primaryBtn.className = "btn-primary provision-primary-btn";
      primaryBtn.onclick = () => runStream("/api/admin/provision/up", {}, "Starting provisioning server…");
      return;
    }

    // Server up → Stop. Confirm when clients are mid-install (a reimage
    // in flight wipes the target disk; tearing down mid-flight could
    // leave the fresh GB10 in a half-installed state). The confirmation
    // is an inline two-step on the button itself - no native popup
    // (banned, see docs/styling.md) and no modal dependency (the modal
    // system isn't loaded on the net-daemon shell).
    const inFlight = clients.filter(isClientInFlight).length;
    if (stopArmed && inFlight > 0) {
      primaryBtn.textContent = `Confirm stop - ${inFlight} mid-install`;
      primaryBtn.className = "btn-ghost provision-primary-btn";
      primaryBtn.onclick = () => { disarmStop(); doStop(); };
      return;
    }
    primaryBtn.textContent = "Stop provisioning server";
    primaryBtn.className = "btn-ghost provision-primary-btn";
    primaryBtn.onclick = () => {
      if (inFlight > 0) {
        armStop(inFlight);
        return;
      }
      doStop();
    };
  }

  // Two-step inline confirm for a destructive Stop while clients are
  // mid-install. First click arms (re-labels the button + warns); a
  // second click within the window proceeds. Auto-disarms after 6 s so
  // the danger state can't linger stale.
  let stopArmed = false;
  let stopArmTimer = null;
  function armStop(inFlight) {
    stopArmed = true;
    if (stopArmTimer) window.clearTimeout(stopArmTimer);
    stopArmTimer = window.setTimeout(() => { disarmStop(); renderPrimary(lastStatus, lastClients); }, 6000);
    setStatus(
      primaryStatus,
      `${inFlight} GB10${inFlight === 1 ? " is" : "s are"} mid-install - ` +
      "stopping now can leave a target half-imaged (its disk is being " +
      "rewritten). Click again to stop anyway.",
      "warn"
    );
    renderPrimary(lastStatus, lastClients);
  }
  function disarmStop() {
    stopArmed = false;
    if (stopArmTimer) { window.clearTimeout(stopArmTimer); stopArmTimer = null; }
  }
  function doStop() {
    disarmStop();
    runStream("/api/admin/provision/down", {}, "Stopping provisioning server…");
  }

  function isClientInFlight(c) {
    const stage = c && c.current_stage;
    // A client is "in-flight" until it reaches a terminal stage.
    return !!stage && stage !== "validate" && stage !== "done" && stage !== "failed";
  }

  // ── Streamed lifecycle (up / down / build-images) ────────────
  async function runStream(path, body, startMsg) {
    if (busy) return;
    busy = true;
    setStatus(primaryStatus, startMsg, "warn");
    renderPrimary(lastStatus, lastClients);
    // Reuse the events log as the live transcript sink so the operator
    // watches CLI progress without a second surface. Open the section.
    if (discEvents) discEvents.setAttribute("open", "");
    appendEvent(`\n$ ${startMsg}`);

    let finalRc = null;
    try {
      const resp = await fetch(path, {
        method: "POST",
        credentials: "same-origin",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(body || {}),
      });
      if (!resp || !resp.body) {
        setStatus(primaryStatus, "Stream unavailable", "err");
      } else {
        const reader = resp.body.getReader();
        const decoder = new TextDecoder();
        let buf = "";
        for (;;) {
          const { value, done } = await reader.read();
          if (done) break;
          buf += decoder.decode(value, { stream: true });
          let nl;
          while ((nl = buf.indexOf("\n")) >= 0) {
            const line = buf.slice(0, nl);
            buf = buf.slice(nl + 1);
            const m = line.match(/^__SDDC_EXIT__\s+(-?\d+)/);
            if (m) { finalRc = parseInt(m[1], 10); continue; }
            appendEvent(line);
          }
        }
        if (buf) appendEvent(buf);
      }
    } catch (_e) {
      setStatus(primaryStatus, "Network error during stream", "err");
    }

    if (finalRc === 0) setStatus(primaryStatus, "Done.", "ok");
    else if (finalRc != null) setStatus(primaryStatus, `Failed (exit ${finalRc})`, "err");

    busy = false;
    await refresh();
  }

  // ── Clients list rendering ───────────────────────────────────
  function renderStageSteps(c) {
    const wrap = document.createElement("div");
    wrap.className = "provision-stage-steps";
    // Build a {stage: ok} map from the per-stage history when present.
    const stageState = {};
    for (const s of (c.stages || [])) {
      if (s && s.stage) stageState[s.stage] = s.ok === false ? "fail" : "ok";
    }
    const current = c.current_stage;
    const ordered = STAGE_ORDER.slice();
    // Append any stages the server reported that we don't know about.
    for (const k of Object.keys(stageState)) {
      if (!ordered.includes(k)) ordered.push(k);
    }
    for (const stage of ordered) {
      if (!(stage in stageState) && stage !== current) continue;
      const chip = document.createElement("span");
      chip.className = "provision-stage-step";
      chip.textContent = stage;
      if (stageState[stage] === "fail") chip.dataset.state = "fail";
      else if (stage === current) chip.dataset.state = "active";
      else if (stageState[stage] === "ok") chip.dataset.state = "ok";
      wrap.appendChild(chip);
    }
    return wrap;
  }

  function renderClientRow(c) {
    const li = document.createElement("li");
    li.className = "provision-client-row";

    const head = document.createElement("div");
    head.className = "provision-client-head";
    const host = document.createElement("span");
    host.className = "provision-client-host";
    host.textContent = c.hostname || "(unnamed GB10)";
    head.appendChild(host);

    // Full MAC + IP - identifiers are never truncated.
    const id = document.createElement("span");
    id.className = "provision-client-id";
    const parts = [];
    if (c.mac) parts.push(c.mac);
    if (c.ip) parts.push(c.ip);
    id.textContent = parts.join("  ·  ");
    head.appendChild(id);
    li.appendChild(head);

    const stage = document.createElement("div");
    stage.className = "provision-client-stage";
    const bits = [];
    if (c.current_stage) bits.push(`stage: ${c.current_stage}`);
    if (c.last_heartbeat) bits.push(`last heartbeat ${c.last_heartbeat}`);
    stage.textContent = bits.join("  ·  ");
    li.appendChild(stage);

    li.appendChild(renderStageSteps(c));
    return li;
  }

  function renderClients(clients) {
    if (!clientsList) return;
    clearChildren(clientsList);
    if (!clients.length) {
      if (discClients) discClients.setAttribute("hidden", "");
      return;
    }
    if (discClients) discClients.removeAttribute("hidden");
    if (clientsMeta) {
      clientsMeta.textContent = `${clients.length} host${clients.length === 1 ? "" : "s"}`;
    }
    for (const c of clients) clientsList.appendChild(renderClientRow(c));
  }

  // ── Live events (SSE) ────────────────────────────────────────
  function appendEvent(line) {
    if (!eventsLog) return;
    const atBottom =
      eventsLog.scrollTop + eventsLog.clientHeight >= eventsLog.scrollHeight - 4;
    eventsLog.textContent += (eventsLog.textContent ? "\n" : "") + line;
    // Cap the buffer so a long session doesn't grow unbounded.
    if (eventsLog.textContent.length > 60000) {
      eventsLog.textContent = eventsLog.textContent.slice(-40000);
    }
    if (atBottom) eventsLog.scrollTop = eventsLog.scrollHeight;
  }

  function openEventStream() {
    if (evtSource) return;
    try {
      evtSource = new EventSource("/api/admin/provision/events", { withCredentials: true });
    } catch (_e) {
      return;
    }
    evtSource.onmessage = (e) => { if (e && e.data) appendEvent(e.data); };
    evtSource.addEventListener("error", (e) => {
      // EventSource auto-reconnects; surface the named error frames only.
      if (e && e.data) appendEvent(`! ${e.data}`);
    });
  }
  function closeEventStream() {
    if (evtSource) { evtSource.close(); evtSource = null; }
  }

  if (discEvents) {
    discEvents.addEventListener("toggle", () => {
      if (discEvents.open) openEventStream();
      else if (!busy) closeEventStream();
    });
  }

  // ── Status / poll cadence ────────────────────────────────────
  let pollHandle = null;

  async function refresh() {
    const [statusResp, clientsResp] = await Promise.all([
      api("/api/admin/provision/status"),
      api("/api/admin/provision/clients"),
    ]);
    let status = null;
    let clients = [];
    if (statusResp && statusResp.ok) status = await statusResp.json().catch(() => null);
    if (clientsResp && clientsResp.ok) {
      const data = await clientsResp.json().catch(() => ({}));
      clients = Array.isArray(data.clients) ? data.clients : [];
    }
    if (!status) {
      setPill(pillServer, "Backend error", "error");
    }
    lastStatus = status;
    lastClients = clients;

    renderHeader(status, clients);
    renderPrimary(status, clients);
    renderClients(clients);
  }

  function schedulePoll() {
    if (pollHandle) window.clearInterval(pollHandle);
    pollHandle = window.setInterval(refresh, 5000);
  }

  // ── Init + pause on hidden tab ───────────────────────────────
  refresh();
  schedulePoll();

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      if (pollHandle) { window.clearInterval(pollHandle); pollHandle = null; }
    } else {
      if (!pollHandle) schedulePoll();
      refresh();
    }
  });
  window.addEventListener("beforeunload", () => {
    if (pollHandle) window.clearInterval(pollHandle);
    closeEventStream();
  });
})();
