const MOVEMENT_RATE_MIN = 50;
const MOVEMENT_RATE_MAX = 200;
const MOVEMENT_RATE_STEP = 1;
const MOVEMENT_RATE_SAVE_DELAY_MS = 180;
const DEFAULT_SETTINGS = {
  auto_requeue: false,
  auto_lock_agent: true,
  lock_random_agent: true,
  auto_surrender: false,
  preferred_agent_id: null,
  movement_rate: 100,
  stop_at_rank: false,
  stop_at_rank_tier: 3,
};
const BOOL_SETTING_KEYS = [
  "auto_requeue",
  "auto_lock_agent",
  "lock_random_agent",
  "auto_surrender",
  "stop_at_rank",
];
const TOGGLE_IDS = {
  auto_requeue: "toggle-requeue",
  auto_lock_agent: "toggle-agent",
  lock_random_agent: "toggle-random",
  auto_surrender: "toggle-surrender",
  stop_at_rank: "toggle-rank",
};
const STATE_IDS = {
  auto_requeue: "state-requeue",
  auto_lock_agent: "state-agent",
  lock_random_agent: "state-random",
  auto_surrender: "state-surrender",
  stop_at_rank: "state-rank",
};

// Competitive tiers from Riot's MMR payload: 3 = Iron 1 ... 27 = Radiant.
const STOP_AT_RANK_TIER_MIN = 3;
const STOP_AT_RANK_TIER_MAX = 27;
const STOP_AT_RANK_TIER_DEFAULT = 3;
const RANK_DIVISIONS = [
  "Iron",
  "Bronze",
  "Silver",
  "Gold",
  "Platinum",
  "Diamond",
  "Ascendant",
  "Immortal",
];
const COMPETITIVE_RANKS = (() => {
  const ranks = [];
  RANK_DIVISIONS.forEach((division, divisionIndex) => {
    for (let divisionNumber = 1; divisionNumber <= 3; divisionNumber += 1) {
      ranks.push({
        tier:
          STOP_AT_RANK_TIER_MIN + divisionIndex * 3 + divisionNumber - 1,
        name: `${division} ${divisionNumber}`,
      });
    }
  });
  ranks.push({ tier: STOP_AT_RANK_TIER_MAX, name: "Radiant" });
  return ranks;
})();

let startTime = null;
let actionCount = 0;
let timerHandle = null;

let botRunning = false;
let botActivity = null;

let settings = { ...DEFAULT_SETTINGS };
let persistedSettings = { ...DEFAULT_SETTINGS };
let availableAgents = [];
let agentNameById = {};
let settingsOpen = false;
let savingSettings = false;
let saveInFlight = false;
let pendingUpdates = {};
let pendingOrder = [];
let movementRateDraft = null;
let movementRateTimer = null;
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
  const rankStop = settings.stop_at_rank
    ? ` · STOP AT ${stopRankName(settings.stop_at_rank_tier).toUpperCase()}`
    : "";
  const suffix = `SURRENDER ${surrender}`;
  if (!settings.auto_lock_agent) {
    return `AUTO-REQUEUE ${requeue}${rankStop} · AGENT LOCK OFF · ${suffix}`;
  }
  const agentName = getSelectedAgentName();
  const randomAgent = settings.lock_random_agent || !settings.preferred_agent_id;
  const target = randomAgent
    ? "RANDOM"
    : agentName
      ? agentName.toUpperCase()
      : "CUSTOM";
  return `AUTO-REQUEUE ${requeue}${rankStop} · AGENT LOCK: ${target} · ${suffix}`;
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
function clampMovementRate(raw) {
  const numeric = Number(raw);
  if (!Number.isFinite(numeric)) return DEFAULT_SETTINGS.movement_rate;
  const snapped =
    Math.round(numeric / MOVEMENT_RATE_STEP) * MOVEMENT_RATE_STEP;
  return Math.min(
    MOVEMENT_RATE_MAX,
    Math.max(MOVEMENT_RATE_MIN, snapped),
  );
}

function clampStopRank(raw) {
  const numeric = Number(raw);
  if (!Number.isFinite(numeric)) return STOP_AT_RANK_TIER_DEFAULT;
  const rounded = Math.round(numeric);
  return Math.min(
    STOP_AT_RANK_TIER_MAX,
    Math.max(STOP_AT_RANK_TIER_MIN, rounded),
  );
}

function stopRankName(tier) {
  const safe = clampStopRank(tier);
  const rank = COMPETITIVE_RANKS.find((item) => item.tier === safe);
  return rank ? rank.name : "Iron 1";
}

function formatPauseSeconds(value) {
  const rounded = Math.round(value * 10) / 10;
  return Number.isInteger(rounded) ? String(rounded) : rounded.toFixed(1);
}

// Mirrors the backend base pause (6-10s at 100% movement rate).
function movementPauseRange(rate) {
  const safeRate = clampMovementRate(rate);
  const min = (6 * 100) / safeRate;
  const max = (10 * 100) / safeRate;
  return `${formatPauseSeconds(min)}-${formatPauseSeconds(max)}s`;
}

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
    if (
      typeof raw.movement_rate === "number" &&
      Number.isFinite(raw.movement_rate)
    ) {
      next.movement_rate = clampMovementRate(raw.movement_rate);
    }
    if (
      typeof raw.stop_at_rank_tier === "number" &&
      Number.isFinite(raw.stop_at_rank_tier)
    ) {
      next.stop_at_rank_tier = clampStopRank(raw.stop_at_rank_tier);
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

function populateRankSelect() {
  const select = document.getElementById("select-rank-stop");
  if (!select || select.options.length > 0) return;
  for (const rank of COMPETITIVE_RANKS) {
    const opt = document.createElement("option");
    opt.value = String(rank.tier);
    opt.textContent = rank.name;
    select.appendChild(opt);
  }
}

function renderSettings() {
  populateRankSelect();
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

  const rate = clampMovementRate(settings.movement_rate);
  const pauseRange = movementPauseRange(rate);
  const slider = document.getElementById("movement-rate");
  if (slider) {
    slider.value = String(rate);
    const fill =
      ((rate - MOVEMENT_RATE_MIN) /
        (MOVEMENT_RATE_MAX - MOVEMENT_RATE_MIN)) *
      100;
    slider.style.setProperty("--fill", `${fill}%`);
    slider.setAttribute(
      "aria-valuetext",
      `${rate}% - pauses ${pauseRange} between bursts`,
    );
  }
  const rateValue = document.getElementById("movement-rate-value");
  if (rateValue) rateValue.textContent = `${rate}%`;
  const ratePause = document.getElementById("movement-rate-pause");
  if (ratePause) ratePause.textContent = pauseRange;

  const select = document.getElementById("select-agent");
  if (select) {
    const desired = settings.lock_random_agent
      ? ""
      : settings.preferred_agent_id || "";
    if (desired && !Array.from(select.options).some((o) => o.value === desired)) {
      populateAgentSelect();
    } else {
      select.value = desired;
    }
    select.disabled =
      savingSettings || !settings.auto_lock_agent || settings.lock_random_agent;
  }

  const desc = document.getElementById("agent-lock-desc");
  if (desc) {
    const agentName = getSelectedAgentName();
    if (!settings.auto_lock_agent) {
      desc.textContent = "Auto-lock is off - pick your agent manually.";
    } else if (settings.lock_random_agent) {
      desc.textContent = settings.preferred_agent_id
        ? "Lock a random owned agent each match (the saved target is ignored)."
        : "Lock a random owned agent during agent select.";
    } else if (agentName) {
      desc.textContent = `Lock ${agentName} first, or a random owned agent if unavailable.`;
    } else {
      desc.textContent = "Lock a random owned agent during agent select.";
    }
  }
  const randomDesc = document.getElementById("random-agent-desc");
  if (randomDesc) {
    randomDesc.textContent = "Always lock a random owned agent, ignoring the target below.";
    randomDesc.style.opacity = settings.auto_lock_agent ? "" : "0.45";
  }
  const randomToggle = document.getElementById("toggle-random");
  if (randomToggle) {
    randomToggle.disabled = savingSettings || !settings.auto_lock_agent;
  }

  const stopTier = clampStopRank(settings.stop_at_rank_tier);
  const rankSelect = document.getElementById("select-rank-stop");
  if (rankSelect) {
    rankSelect.value = String(stopTier);
    rankSelect.disabled = savingSettings || !settings.stop_at_rank;
  }
  const rankDesc = document.getElementById("rank-stop-desc");
  if (rankDesc) {
    rankDesc.textContent = `Stop auto-requeueing once your rank is ${stopRankName(stopTier)} or below.`;
  }

  renderActivity();
}

function updateSettingsScrollHint() {
  const scroller = document.getElementById("settings-scroll");
  const hint = document.getElementById("settings-scroll-hint");
  if (!scroller || !hint) return;
  const overflowing = scroller.scrollHeight > scroller.clientHeight + 1;
  const atBottom =
    scroller.scrollTop + scroller.clientHeight >=
    scroller.scrollHeight - 2;
  hint.classList.toggle("is-visible", overflowing && !atBottom);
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
  const scroller = document.getElementById("settings-scroll");
  if (scroller) scroller.scrollTop = 0;
  updateSettingsScrollHint();
  if (typeof requestAnimationFrame === "function") {
    requestAnimationFrame(updateSettingsScrollHint);
  }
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

function queueSettingUpdate(key, nextValue) {
  if (!Object.prototype.hasOwnProperty.call(DEFAULT_SETTINGS, key)) return;
  settings = { ...settings, [key]: nextValue };
  pendingUpdates[key] = nextValue;
  if (!pendingOrder.includes(key)) pendingOrder.push(key);
  savingSettings = true;
  renderSettings();
  setSettingsStatus("Saving...", "muted");
  processSaveQueue();
}

async function processSaveQueue() {
  if (saveInFlight) return;
  saveInFlight = true;
  savingSettings = true;
  renderSettings();
  try {
    while (pendingOrder.length > 0) {
      const keys = pendingOrder;
      pendingOrder = [];
      const updates = {};
      for (const key of keys) {
        if (Object.prototype.hasOwnProperty.call(pendingUpdates, key)) {
          updates[key] = pendingUpdates[key];
          delete pendingUpdates[key];
        }
      }
      if (Object.keys(updates).length === 0) continue;

      setSettingsStatus("Saving...", "muted");
      let response = null;
      try {
        response = await callApi("save_settings", updates);
      } catch (err) {
        response = {
          ok: false,
          error: err && err.message ? err.message : "Could not save settings.",
        };
      }

      if (response && response.ok) {
        const fallback = { ...persistedSettings, ...updates };
        const server = normalizeSettings(
          response.settings && typeof response.settings === "object"
            ? response.settings
            : fallback,
        );
        persistedSettings = server;
        const desired = { ...server };
        for (const key of pendingOrder) desired[key] = settings[key];
        if (movementRateDraft !== null) {
          desired.movement_rate = movementRateDraft;
        }
        settings = desired;
        if (pendingOrder.length === 0 && movementRateDraft === null) {
          setSettingsStatus("Saved", "ok");
        }
      } else {
        const message =
          (response && response.error) || "Could not save settings.";
        let hadNewer = false;
        const reverted = { ...settings };
        for (const key of keys) {
          if (Object.prototype.hasOwnProperty.call(pendingUpdates, key)) {
            hadNewer = true;
            continue;
          }
          if (key === "movement_rate" && movementRateDraft !== null) {
            hadNewer = true;
            continue;
          }
          reverted[key] = persistedSettings[key];
        }
        settings = reverted;
        if (!hadNewer) {
          setSettingsStatus("Not saved - " + message, "error");
        }
      }
      renderSettings();
    }
  } finally {
    saveInFlight = false;
    savingSettings = false;
    renderSettings();
  }
}

function saveSettingUpdate(key, nextValue) {
  queueSettingUpdate(key, nextValue);
}

function previewMovementRate(raw) {
  const value = clampMovementRate(raw);
  movementRateDraft = value;
  settings = { ...settings, movement_rate: value };
  setSettingsStatus("Saving...", "muted");
  renderSettings();
  if (movementRateTimer) clearTimeout(movementRateTimer);
  movementRateTimer = setTimeout(() => {
    movementRateTimer = null;
    commitMovementRate();
  }, MOVEMENT_RATE_SAVE_DELAY_MS);
}

function commitMovementRate() {
  if (movementRateTimer) {
    clearTimeout(movementRateTimer);
    movementRateTimer = null;
  }
  if (movementRateDraft === null) return;
  const value = movementRateDraft;
  movementRateDraft = null;
  queueSettingUpdate("movement_rate", value);
}

function onMovementRateInput(raw) {
  previewMovementRate(raw);
}

function onMovementRateChange(raw) {
  previewMovementRate(raw);
  commitMovementRate();
}

function toggleSetting(key) {
  if (!BOOL_SETTING_KEYS.includes(key)) return;
  saveSettingUpdate(key, !settings[key]);
}

function selectPreferredAgent(value) {
  const normalized = value ? String(value).trim().toLowerCase() : null;
  saveSettingUpdate("preferred_agent_id", normalized);
}

function selectStopRank(value) {
  saveSettingUpdate("stop_at_rank_tier", clampStopRank(value));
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
      persistedSettings = { ...settings };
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
  const scroller = document.getElementById("settings-scroll");
  if (scroller) {
    scroller.addEventListener("scroll", updateSettingsScrollHint, {
      passive: true,
    });
  }
  window.addEventListener("resize", updateSettingsScrollHint);
  populateRankSelect();
  renderSettings();
  updateSettingsScrollHint();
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
