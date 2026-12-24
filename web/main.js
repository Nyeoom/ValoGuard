const DEFAULT_SETTINGS = { auto_requeue: false, auto_lock_agent: true };
const SETTING_KEYS = ["auto_requeue", "auto_lock_agent"];
const TOGGLE_IDS = { auto_requeue: "toggle-requeue", auto_lock_agent: "toggle-agent" };

let startTime = null;
let actionCount = 0;
let timerHandle = null;

let botRunning = false;
let botActivity = null;

let settings = { ...DEFAULT_SETTINGS };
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

// ── Bot status / activity line ───────────────────────────────────────────────
function settingsSummary() {
  const requeue = settings.auto_requeue ? "ON" : "OFF";
  const lock = settings.auto_lock_agent ? "ON" : "OFF";
  return `AUTO-REQUEUE ${requeue} · RANDOM AGENT LOCK ${lock}`;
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
    for (const key of SETTING_KEYS) {
      if (typeof raw[key] === "boolean") next[key] = raw[key];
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

function renderSettings() {
  for (const key of SETTING_KEYS) {
    const el = document.getElementById(TOGGLE_IDS[key]);
    if (!el) continue;
    el.setAttribute("aria-checked", settings[key] ? "true" : "false");
    el.disabled = savingSettings;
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

async function toggleSetting(key) {
  if (!Object.prototype.hasOwnProperty.call(DEFAULT_SETTINGS, key)) return;
  if (savingSettings) return;

  const previous = settings[key];
  const nextValue = !previous;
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
