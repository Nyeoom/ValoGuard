const DEFAULT_SETTINGS = {
  auto_requeue: false,
  auto_lock_agent: true,
  auto_surrender: false,
  preferred_agent_id: null,
};
const BOOL_SETTING_KEYS = ["auto_requeue", "auto_lock_agent", "auto_surrender"];
const TOGGLE_IDS = {
  auto_requeue: "toggle-requeue",
  auto_lock_agent: "toggle-agent",
  auto_surrender: "toggle-surrender",
};
const STATE_IDS = {
  auto_requeue: "state-requeue",
  auto_lock_agent: "state-agent",
  auto_surrender: "state-surrender",
};

let startTime = null;
let actionCount = 0;
let timerHandle = null;

let botRunning = false;
let botActivity = null;

let settings = { ...DEFAULT_SETTINGS };
let availableAgents = [];
let agentNameById = {};
let settingsOpen = false;
let savingSettings = false;
let bridgeReady = false;
let bridgeAttempts = 0;

function pad(n) {
  return String(n).padStart(2, "0");
}

function tickTimer() {
  if (startTime === null) return;
  const e = Math.max(0, Math.floor((Date.now() - startTime) / 1000));
  document.getElementById("session-time").textContent =
    `${pad(Math.floor(e / 3600))}:${pad(Math.floor((e % 3600) / 60))}:${pad(e % 60)}`;
}

function getBridge() {
  return window.pywebview && window.pywebview.api ? window.pywebview.api : null;
}

async function callApi(method, ...args) {
  const bridge = getBridge();
  if (!bridge || typeof bridge[method] !== "function") {
    throw new Error("Desktop bridge unavailable.");
  }
  return await bridge[method](...args);
}

function getSelectedAgentName() {
  if (!settings.preferred_agent_id) return null;
  const key = String(settings.preferred_agent_id).toLowerCase();
  return agentNameById[key] || null;
}

// ── Bot status / activity line ───────────────────────────────────────────────
function settingsSummary() {
  const requeue = settings.auto_requeue ? "ON" : "OFF";
  const surrender = settings.auto_surrender ? "ON" : "OFF";
  const suffix = `SURRENDER ${surrender}`;
  if (!settings.auto_lock_agent) {
    return `AUTO-REQUEUE ${requeue} · AGENT LOCK OFF · ${suffix}`;
  }
  const agentName = getSelectedAgentName();
  const target = agentName
    ? agentName.toUpperCase()
    : settings.preferred_agent_id
      ? "CUSTOM"
      : "RANDOM";
  return `AUTO-REQUEUE ${requeue} · AGENT LOCK: ${target} · ${suffix}`;
}

function renderActivity() {
  const el = document.getElementById("activity");
  if (!el) return;
  let text;
  if (botRunning) {
    text = botActivity
      ? `${botActivity.label} · ${botActivity.detail}`
      : "CONNECTING · LOCATING RIOT CLIENT";
  } else {
    text = settingsSummary();
  }
  el.textContent = text;
  el.title = text;
}

function setRunningUi(running) {
  const wasRunning = botRunning;
  botRunning = !!running;

  const dot = document.getElementById("status-dot");
  const status = document.getElementById("status");
  const startBtn = document.getElementById("start-btn");
  const stopBtn = document.getElementById("stop-btn");

  if (botRunning) {
    if (!wasRunning) botActivity = null;
    dot.style.cssText =
      "background:#FF4655; animation: glow 1.4s ease-in-out infinite;";
    status.textContent = "ACTIVE";
    status.style.color = "#FF4655";
    startBtn.disabled = true;
    stopBtn.style.cssText =
      "border: 1px solid rgba(255,70,85,0.6); color: rgba(255,70,85,0.85)";
    stopBtn.disabled = false;
    startTime = Date.now();
    actionCount = 0;
    document.getElementById("action-count").textContent = "0";
    document.getElementById("session-time").textContent = "00:00:00";
    clearInterval(timerHandle);
    timerHandle = setInterval(tickTimer, 1000);
  } else {
    if (startTime !== null) tickTimer();
    clearInterval(timerHandle);
    timerHandle = null;
    startTime = null;
    botActivity = null;
    dot.style.cssText = "background: rgba(255,255,255,0.1); animation: none;";
    status.textContent = "STANDBY";
    status.style.color = "rgba(255,255,255,0.25)";
    startBtn.disabled = false;
    stopBtn.style.cssText =
      "border: 1px solid rgba(255,70,85,0.25); color: rgba(255,70,85,0.35)";
    stopBtn.disabled = true;
  }
  renderActivity();
}

async function startBot() {
  let ok = false;
  try {
    ok = await callApi("start_bot");
  } catch (err) {
    return;
  }
  if (ok) setRunningUi(true);
}

async function stopBot() {
  setRunningUi(false);
  try {
    await callApi("stop_bot");
  } catch (err) {
    // The UI is already back in standby; the backend stop is best-effort.
  }
}

function on_action() {
  actionCount++;
  document.getElementById("action-count").textContent = actionCount;
}

// Called from Python via evaluate_js.
function on_bot_activity(label, detail) {
  botActivity = {
    label: String(label || "").toUpperCase(),
    detail: String(detail || "").toUpperCase(),
  };
  renderActivity();
}

// Kept for compatibility with older Python callers.
function update_status(running) {
  if (running) startBot();
  else stopBot();
}

// ── Settings overlay ─────────────────────────────────────────────────────────
function normalizeSettings(raw) {
  const next = { ...DEFAULT_SETTINGS };
  if (raw && typeof raw === "object") {
    for (const key of BOOL_SETTING_KEYS) {
      if (typeof raw[key] === "boolean") next[key] = raw[key];
    }
    if (typeof raw.preferred_agent_id === "string") {
      const cleaned = raw.preferred_agent_id.trim().toLowerCase();
      next.preferred_agent_id = cleaned || null;
    } else if (raw.preferred_agent_id === null) {
      next.preferred_agent_id = null;
    }
  }
  return next;
}

function setSettingsStatus(text, tone) {
  const el = document.getElementById("settings-status");
  if (!el) return;
  el.textContent = text;
  el.title = text;
  if (tone === "error") el.style.color = "#ff6b76";
  else if (tone === "ok") el.style.color = "rgba(255,255,255,0.6)";
  else el.style.color = "rgba(255,255,255,0.35)";
}

function populateAgentSelect() {
  const select = document.getElementById("select-agent");
  if (!select) return;

  select.innerHTML = "";
  const randomOpt = document.createElement("option");
  randomOpt.value = "";
  randomOpt.textContent = "Random (Any Owned)";
  select.appendChild(randomOpt);

  for (const agent of availableAgents) {
    const opt = document.createElement("option");
    opt.value = agent.id;
    opt.textContent = agent.name;
    select.appendChild(opt);
  }

  // Keep a saved custom/new agent UUID visible even if not in the built-in list.
  if (
    settings.preferred_agent_id &&
    !agentNameById[settings.preferred_agent_id]
  ) {
    const customOpt = document.createElement("option");
    customOpt.value = settings.preferred_agent_id;
    customOpt.textContent = `Agent ${settings.preferred_agent_id.slice(0, 8)}`;
    select.appendChild(customOpt);
  }

  select.value = settings.preferred_agent_id || "";
}

function renderSettings() {
  for (const key of BOOL_SETTING_KEYS) {
    const enabled = !!settings[key];
    const el = document.getElementById(TOGGLE_IDS[key]);
    if (el) {
      el.setAttribute("aria-checked", enabled ? "true" : "false");
      el.disabled = savingSettings;
    }
    const stateEl = document.getElementById(STATE_IDS[key]);
    if (stateEl) {
      stateEl.textContent = enabled ? "ON" : "OFF";
      stateEl.dataset.on = enabled ? "true" : "false";
      stateEl.dataset.saving = savingSettings ? "true" : "false";
    }
  }

  const select = document.getElementById("select-agent");
  if (select) {
    const desired = settings.preferred_agent_id || "";
    if (desired && !Array.from(select.options).some((o) => o.value === desired)) {
      populateAgentSelect();
    } else {
      select.value = desired;
    }
    select.disabled = savingSettings || !settings.auto_lock_agent;
  }

  const desc = document.getElementById("agent-lock-desc");
  if (desc) {
    const agentName = getSelectedAgentName();
    if (agentName) {
      desc.textContent = `Lock ${agentName} first, or a random owned agent if unavailable.`;
    } else {
      desc.textContent = "Lock a random owned agent during agent select.";
    }
  }

  renderActivity();
}

function openSettings() {
  settingsOpen = true;
  const panel = document.getElementById("settings-panel");
  if (panel) panel.hidden = false;
  const gear = document.getElementById("btn-settings");
  if (gear) {
    gear.classList.add("is-active");
    gear.setAttribute("aria-expanded", "true");
  }
  renderSettings();
  const first = document.getElementById("toggle-requeue");
  if (first && typeof first.focus === "function") {
    try {
      first.focus({ preventScroll: true });
    } catch (err) {
      first.focus();
    }
  }
}

function closeSettings() {
  settingsOpen = false;
  const panel = document.getElementById("settings-panel");
  if (panel) panel.hidden = true;
  const gear = document.getElementById("btn-settings");
  if (gear) {
    gear.classList.remove("is-active");
    gear.setAttribute("aria-expanded", "false");
    try {
      gear.focus({ preventScroll: true });
    } catch (err) {
      // Focus is a nicety, never fatal.
    }
  }
}

function toggleSettings() {
  if (settingsOpen) closeSettings();
  else openSettings();
}

async function saveSettingUpdate(key, nextValue) {
  if (!Object.prototype.hasOwnProperty.call(DEFAULT_SETTINGS, key)) return;
  if (savingSettings) return;

  const previous = settings[key];
  settings = { ...settings, [key]: nextValue };
  savingSettings = true;
  renderSettings();
  setSettingsStatus("Saving...", "muted");

  let response = null;
  try {
    response = await callApi("save_settings", { [key]: nextValue });
  } catch (err) {
    response = {
      ok: false,
      error: err && err.message ? err.message : "Could not save settings.",
    };
  }

  savingSettings = false;
  if (response && response.ok) {
    settings = normalizeSettings(response.settings);
    setSettingsStatus("Saved", "ok");
  } else {
    settings = { ...settings, [key]: previous };
    const message = (response && response.error) || "Could not save settings.";
    setSettingsStatus("Not saved - " + message, "error");
  }
  renderSettings();
}

async function toggleSetting(key) {
  if (!BOOL_SETTING_KEYS.includes(key)) return;
  await saveSettingUpdate(key, !settings[key]);
}

async function selectPreferredAgent(value) {
  const normalized = value ? String(value).trim().toLowerCase() : null;
  await saveSettingUpdate("preferred_agent_id", normalized);
}

async function loadAgents() {
  try {
    const response = await callApi("get_agents");
    if (response && response.ok && Array.isArray(response.agents)) {
      availableAgents = response.agents
        .filter((a) => a && typeof a.id === "string" && typeof a.name === "string")
        .map((a) => ({ id: a.id.toLowerCase(), name: a.name }));
      agentNameById = {};
      for (const agent of availableAgents) {
        agentNameById[agent.id] = agent.name;
      }
      populateAgentSelect();
      renderSettings();
    }
  } catch (err) {
    // Fallback to Random-only option if agent catalog cannot be loaded.
  }
}

async function loadSettings() {
  try {
    const response = await callApi("get_settings");
    if (response && response.ok) {
      settings = normalizeSettings(response.settings);
      renderSettings();
      if (response.warning) {
        setSettingsStatus("Warning - " + response.warning, "error");
      }
    } else if (response && response.error) {
      setSettingsStatus("Could not load - " + response.error, "error");
    }
  } catch (err) {
    setSettingsStatus("Could not load settings", "error");
  }
}

// ── Startup ──────────────────────────────────────────────────────────────────
function initUi() {
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && settingsOpen) {
      event.preventDefault();
      closeSettings();
    }
  });
  renderSettings();
}

function attachBridge() {
  if (bridgeReady || !getBridge()) return false;
  bridgeReady = true;
  loadAgents();
  loadSettings();
  return true;
}

function waitForBridge() {
  if (attachBridge()) return;
  bridgeAttempts += 1;
  if (bridgeAttempts < 200) setTimeout(waitForBridge, 50);
}

window.addEventListener("pywebviewready", attachBridge);

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", initUi);
} else {
  initUi();
}
waitForBridge();
