// Meeting Scribe - Settings → Audio → "Speaker diarization (optional)".
//
// Drives the optional, EULA-gated pyannote diarization add-on:
// * enable/disable toggle - authoritative + hot-reloaded. Flipping it kicks
// off an async ~1-2 min helm deploy (enable) / teardown (disable) of the
// pyannote pod, returns 202, and we poll /enable/status for live progress.
// No restart; disabling frees GPU memory.
// * HuggingFace token capture (write-only - never rendered back) + validate
// * "Add diarization models" with a 202 + poll progress loop
//
// REST surface (routes/admin_models.py), same-origin + cookie:
// GET /api/admin/diarization
// POST /api/admin/diarization/token { token, force? }
// POST /api/admin/diarization/enable { enabled } (202)
// GET /api/admin/diarization/enable/status
// POST /api/admin/diarization/add-models (202)
// GET /api/admin/diarization/add-models/status

const API = "";

export function bootDiarizationCard() {
  const card = document.getElementById("diarization-card");
  if (!card) return;

  const statusLine = card.querySelector(".diar-status-line");
  const enableToggle = card.querySelector(".diar-enable-toggle");
  const enableProgress = card.querySelector(".diar-enable-progress");
  const enableStatus = card.querySelector(".diar-enable-status");
  const tokenInput = card.querySelector(".diar-token-input");
  const validateBtn = card.querySelector(".diar-validate-btn");
  const tokenStatus = card.querySelector(".diar-token-status");
  const eulaList = card.querySelector(".diar-eula-list");
  const addBtn = card.querySelector(".diar-add-btn");
  const addStatus = card.querySelector(".diar-add-status");

  let pollTimer = null;
  let enablePollTimer = null;

  const setText = (el, text, kind) => {
    if (!el) return;
    el.textContent = text || "";
    el.classList.toggle("ok", kind === "ok");
    el.classList.toggle("warn", kind === "warn");
    el.classList.toggle("err", kind === "err");
  };

  async function api(path, opts) {
    try {
      return await fetch(`${API}${path}`, Object.assign({ credentials: "same-origin" }, opts || {}));
    } catch {
      return null;
    }
  }

  function renderEula(results) {
    if (!eulaList) return;
    eulaList.replaceChildren();
    for (const r of results || []) {
      if (r.status === "OK") continue;
      const li = document.createElement("li");
      li.className = "diar-eula-item";
      const needsEula = r.status === "GATED_NOT_ACCEPTED";
      const label = document.createElement("span");
      label.textContent = `${r.id}: ${r.status}`;
      li.appendChild(label);
      if (needsEula) {
        const a = document.createElement("a");
        a.href = r.url;
        a.target = "_blank";
        a.rel = "noopener noreferrer";
        a.textContent = "accept EULA";
        li.append(" ", a);
      }
      eulaList.appendChild(li);
    }
  }

  function applyStatus(d) {
    if (!d) {
      setText(statusLine, "Status unavailable", "err");
      return;
    }
    const parts = [`mode: ${d.deployment_mode}`];
    parts.push(d.token_set ? "token: set" : "token: not set");
    parts.push(d.models_present ? "models: present" : "models: missing");
    setText(statusLine, parts.join("  ·  "), null);

    if (enableToggle) enableToggle.checked = !!d.enabled;
    if (addBtn) addBtn.disabled = !d.token_set;
    renderAddState(d.add_models);
    // A page reload can land mid-op; resume the deploy/teardown progress.
    renderEnableState(d.enable);
  }

  const ENABLE_STATE_CLASS = {
    running: "is-running",
    done: "is-done",
    deferred: "is-deferred",
    error: "is-error",
  };

  // Render the live enable/disable (helm deploy/teardown) progress affordance.
  // ``deferred`` is a terminal "done" whose message flags a postponed teardown.
  function renderEnableState(task) {
    if (!task || !enableProgress) return;
    const isDeferred = task.state === "done" && /deferred/i.test(task.message || "");
    const visualState = isDeferred ? "deferred" : task.state;
    if (task.state === "idle") {
      enableProgress.hidden = true;
      return;
    }
    enableProgress.hidden = false;
    for (const cls of Object.values(ENABLE_STATE_CLASS)) enableProgress.classList.remove(cls);
    enableProgress.classList.add(ENABLE_STATE_CLASS[visualState] || "is-running");

    const kind = { done: "ok", deferred: "warn", error: "err" }[visualState] || "warn";
    setText(enableStatus, task.message || "Working…", kind);

    if (task.state === "running") {
      if (enableToggle) enableToggle.disabled = true;
      startEnablePolling();
    } else {
      if (enableToggle) enableToggle.disabled = false;
    }
  }

  function startEnablePolling() {
    if (enablePollTimer) return;
    enablePollTimer = window.setInterval(async () => {
      const r = await api("/api/admin/diarization/enable/status");
      if (!r || !r.ok) return;
      const task = await r.json();
      renderEnableState(task);
      if (task.state === "done" || task.state === "error") {
        window.clearInterval(enablePollTimer);
        enablePollTimer = null;
        refresh();
      }
    }, 3000);
  }

  function renderAddState(task) {
    if (!task || !addStatus) return;
    if (task.state === "running") {
      setText(addStatus, task.message || "downloading…", "warn");
      if (addBtn) addBtn.disabled = true;
      startPolling();
    } else if (task.state === "done") {
      setText(addStatus, task.message || "models ready", "ok");
    } else if (task.state === "error") {
      setText(addStatus, task.message || "failed", "err");
    }
  }

  async function refresh() {
    const r = await api("/api/admin/diarization");
    if (r && r.ok) applyStatus(await r.json());
    else setText(statusLine, "Status unavailable", "err");
  }

  function startPolling() {
    if (pollTimer) return;
    pollTimer = window.setInterval(async () => {
      const r = await api("/api/admin/diarization/add-models/status");
      if (!r || !r.ok) return;
      const task = await r.json();
      renderAddState(task);
      if (task.state === "done" || task.state === "error") {
        window.clearInterval(pollTimer);
        pollTimer = null;
        refresh();
      }
    }, 3000);
  }

  if (enableToggle)
    enableToggle.addEventListener("change", async () => {
      const enabled = enableToggle.checked;
      // Optimistic running state - the toggle is locked until the helm op ends.
      renderEnableState({
        state: "running",
        message: enabled
          ? "Deploying diarization model (~1-2 min)…"
          : "Stopping diarization + freeing GPU memory…",
      });
      const r = await api("/api/admin/diarization/enable", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ enabled }),
      });
      if (!r || r.status !== 202) {
        const d = r ? await r.json().catch(() => ({})) : {};
        renderEnableState({ state: "error", message: d.error || "Failed to start" });
        enableToggle.checked = !enabled;
        enableToggle.disabled = false;
        return;
      }
      // 202 accepted - follow the deploy/teardown via the status poll.
      startEnablePolling();
    });

  if (validateBtn)
    validateBtn.addEventListener("click", async () => {
      const token = (tokenInput && tokenInput.value) || "";
      if (!token.trim()) {
        setText(tokenStatus, "Enter a token first", "err");
        return;
      }
      setText(tokenStatus, "Validating…", "warn");
      if (eulaList) eulaList.replaceChildren();
      const r = await api("/api/admin/diarization/token", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ token }),
      });
      if (!r) {
        setText(tokenStatus, "Network error", "err");
        return;
      }
      const d = await r.json().catch(() => ({}));
      renderEula(d.results);
      if (r.ok) {
        // Never keep the secret around in the field once stored.
        if (tokenInput) tokenInput.value = "";
        setText(
          tokenStatus,
          d.warning ? d.warning : `Verified for ${d.account || "account"} and saved.`,
          d.warning ? "warn" : "ok",
        );
        refresh();
      } else {
        setText(tokenStatus, d.message || `Validation failed (${r.status})`, "err");
      }
    });

  if (addBtn)
    addBtn.addEventListener("click", async () => {
      setText(addStatus, "Starting…", "warn");
      addBtn.disabled = true;
      const r = await api("/api/admin/diarization/add-models", { method: "POST" });
      if (!r) {
        setText(addStatus, "Network error", "err");
        addBtn.disabled = false;
        return;
      }
      if (r.status === 202) {
        setText(addStatus, "Downloading models…", "warn");
        startPolling();
      } else {
        const d = await r.json().catch(() => ({}));
        setText(addStatus, d.error || `Failed (${r.status})`, "err");
        addBtn.disabled = false;
      }
    });

  // Hydrate when the Audio settings tab is shown (and once on boot).
  refresh();
  const tabBtn = document.getElementById("settings-tab-audio");
  if (tabBtn) tabBtn.addEventListener("click", refresh);
}
