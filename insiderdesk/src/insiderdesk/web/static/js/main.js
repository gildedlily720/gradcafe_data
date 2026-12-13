// The terminal: polls the desk's cheap fingerprint every 3 s, refetches the views only when it
// changes (and the overview at least every 15 s), pauses while the tab is hidden, backs off on
// errors and says plainly when what is on screen is stale or the desk cannot be reached.

import { ApiError, getView, paths } from "./api.js";
import { byId, setAttr, setText } from "./dom.js";
import { ago, duration, etDate, etParts, etStamp, nextRun, parseTs } from "./format.js";
import * as bots from "./panels/bots.js";
import * as briefs from "./panels/briefs.js";
import * as detail from "./panels/detail.js";
import * as funnel from "./panels/funnel.js";
import * as kills from "./panels/kills.js";
import * as lag from "./panels/lag.js";
import * as paper from "./panels/paper.js";
import * as rubric from "./panels/rubric.js";
import * as signals from "./panels/signals.js";
import * as tape from "./panels/tape.js";
import * as whales from "./panels/whales.js";

const POLL_MS = 3000;
const OVERVIEW_EVERY_MS = 15000;
const BACKOFF_MAX_MS = 30000;
const OFFLINE_AFTER = 3;
const WINDOWS = ["session", "24h", "7d", "30d", "all"];
const STORE_WINDOW = "insiderdesk.window";
const STORE_THEME = "insiderdesk.theme";

const live = {
  token: null,
  failures: 0,
  lastOkAt: 0,
  lastDataAt: 0,
  lastOverviewAt: 0,
  nextAttemptAt: 0,
  timer: 0,
  busy: false,
  loaded: false,
  lastError: "",
};
const raw = new Map();
const view = {
  window: readStored(STORE_WINDOW, WINDOWS, "session"),
  tapeSource: "",
  history: false,
};

/** Shared context handed to every panel. */
const ctx = {
  overview: null,
  clockOffset: 0,
  nowMs: () => Date.now() + ctx.clockOffset,
  today: () => etDate(new Date(ctx.nowMs())),
  threshold: () => {
    const t = ctx.overview && ctx.overview.threshold;
    return typeof t === "number" && Number.isFinite(t) ? t : 80;
  },
  openSignal: (id, opener) => detail.open(id, opener),
  announce,
  reloadTape: (source) => {
    view.tapeSource = source;
    return load([["tape", paths.tape(source)]]).catch(noteFailure);
  },
  reloadSignals: (history) => {
    view.history = history;
    return load([["signals", paths.signals(history)]]).catch(noteFailure);
  },
};

const renderers = {
  overview: (data) => {
    ctx.overview = data;
    const now = parseTs(data.now);
    if (now) ctx.clockOffset = now.getTime() - Date.now();
    live.lastOverviewAt = Date.now();
    renderStatus(data);
    funnel.render(data, ctx);
    bots.render(data, ctx);
    kills.render(data, ctx);
    lag.render(data, ctx);
    whales.renderRule(data, ctx);
  },
  tape: (data) => tape.render(data, ctx),
  signals: (data) => signals.render(data, ctx),
  alerts: (data) => briefs.render(data, ctx),
  paper: (data) => paper.render(data, ctx),
  whales: (data) => whales.render(data, ctx),
  rubric: (data) => rubric.render(data, ctx),
};

// --- loading ---------------------------------------------------------------------------------
async function load(jobs) {
  const results = await Promise.allSettled(jobs.map(([, path]) => getView(path)));
  let unreachable = null;
  results.forEach((result, i) => {
    const name = jobs[i][0];
    if (result.status === "fulfilled") {
      const { data, raw: text } = result.value;
      if (raw.get(name) === text) return;
      raw.set(name, text);
      renderers[name](data);
    } else if (result.reason instanceof ApiError && result.reason.status >= 400) {
      // The desk answered but this view failed: say so in its panel, keep the rest live.
      raw.delete(name);
      viewFailed(name, result.reason.message);
    } else if (!unreachable) {
      unreachable = result.reason;
    }
  });
  if (unreachable) throw unreachable;
  live.lastDataAt = Date.now();
}

function viewFailed(name, message) {
  const panel = {
    overview: funnel,
    tape,
    signals,
    alerts: briefs,
    paper,
    whales,
    rubric,
  }[name];
  if (panel && panel.failed) panel.failed(message, ctx);
}

function everything() {
  const jobs = [
    ["overview", paths.overview(view.window)],
    ["tape", paths.tape(view.tapeSource)],
    ["signals", paths.signals(view.history)],
    ["alerts", paths.alerts()],
    ["paper", paths.paper()],
    ["whales", paths.whales()],
  ];
  if (!raw.has("rubric")) jobs.push(["rubric", paths.rubric()]);
  return jobs;
}

async function tick() {
  if (live.busy || document.hidden) return;
  live.busy = true;
  try {
    const { data } = await getView(paths.state());
    const token = data && typeof data.token === "string" ? data.token : null;
    if (!live.loaded || token !== live.token) {
      await load(everything());
      await detail.refresh(ctx);
      live.token = token;
      live.loaded = true;
    } else if (Date.now() - live.lastOverviewAt >= OVERVIEW_EVERY_MS) {
      await load([["overview", paths.overview(view.window)]]);
    }
    succeeded();
  } catch (err) {
    noteFailure(err);
  } finally {
    live.busy = false;
    schedule(live.failures ? backoff(live.failures) : POLL_MS);
  }
}

function backoff(failures) {
  return Math.min(BACKOFF_MAX_MS, POLL_MS * 2 ** (failures - 1));
}

function schedule(ms) {
  window.clearTimeout(live.timer);
  live.nextAttemptAt = Date.now() + ms;
  if (!document.hidden) live.timer = window.setTimeout(tick, ms);
  renderConnection();
}

function succeeded() {
  live.failures = 0;
  live.lastOkAt = Date.now();
  live.lastError = "";
  renderConnection();
}

function noteFailure(err) {
  live.failures += 1;
  live.lastError = err && err.message ? err.message : "the desk is unreachable";
  renderConnection();
}

// --- connection state ------------------------------------------------------------------------
function connectionState() {
  if (!live.loaded && live.failures === 0) return "connecting";
  if (live.failures >= OFFLINE_AFTER || (!live.loaded && live.failures > 0)) return "offline";
  if (live.failures > 0) return "stale";
  return "live";
}

function renderConnection() {
  const state = connectionState();
  const now = Date.now();
  const retry = Math.max(0, Math.round((live.nextAttemptAt - now) / 1000));
  const since = live.lastDataAt ? new Date(live.lastDataAt + ctx.clockOffset) : null;
  const shown = since ? etStamp(since, { seconds: true }) : null;
  const age = since ? duration((now - live.lastDataAt) / 1000) : null;
  const label = { connecting: "Connecting", live: "Live", stale: "Stale", offline: "Offline" }[state];
  let detailText;
  if (state === "connecting") detailText = "first request to the desk";
  else if (state === "live") detailText = `checked ${ago(new Date(live.lastOkAt), now)}`;
  else if (state === "stale") detailText = `last update failed, next try in ${retry}s`;
  else detailText = `desk unreachable, next try in ${retry}s`;
  document.body.dataset.conn = state;
  const conn = byId("conn");
  setAttr(conn, "data-state", state);
  setText(byId("conn-label"), label);
  setText(byId("conn-detail"), detailText);
  const bar = byId("connbar");
  if (state === "stale" || state === "offline") {
    const why = live.lastError || "the desk is unreachable";
    const head = state === "offline" ? `Offline: ${why}.` : `Stale: the last update failed (${why}).`;
    const msg = shown
      ? `${head} Everything below is from ${shown} (${age} ago) and may be out of date. ` +
        `Next try in ${retry}s; the page recovers on its own.`
      : `${head} Next try in ${retry}s; the page fills in as soon as the desk answers.`;
    setText(byId("connbar-text"), msg);
    bar.hidden = false;
  } else {
    bar.hidden = true;
  }
}

// --- header: status, window, clock, theme ------------------------------------------------------
function renderStatus(data) {
  const sample = byId("sample-banner");
  sample.hidden = data.demo !== true;
  document.title = data.demo === true ? "SAMPLE DATA · insiderdesk terminal" : "insiderdesk terminal";
  const version = typeof data.version === "string" ? data.version : null;
  setText(byId("foot-version"), version ? `insiderdesk ${version}` : "insiderdesk");
  if (data.window && WINDOWS.includes(data.window.key) && data.window.key !== view.window) {
    view.window = data.window.key;
  }
  syncWindowRadios();
}

function syncWindowRadios() {
  for (const input of document.querySelectorAll('input[name="window"]')) {
    input.checked = input.value === view.window;
  }
}

function initWindows() {
  syncWindowRadios();
  byId("windows").addEventListener("change", (event) => {
    const value = event.target && event.target.value;
    if (!WINDOWS.includes(value) || value === view.window) return;
    view.window = value;
    writeStored(STORE_WINDOW, value);
    document.body.classList.add("is-refetching");
    load([["overview", paths.overview(value)]])
      .catch(noteFailure)
      .finally(() => document.body.classList.remove("is-refetching"));
  });
}

function tickClock() {
  const now = new Date(ctx.nowMs());
  const p = etParts(now);
  setText(byId("clock-day"), `${p.weekday} ${p.year}-${p.month}-${p.day}`);
  setText(byId("clock-hms"), `${p.hour}:${p.minute}:${p.second}`);
  setText(byId("clock-zone"), p.timeZoneName);
  setAttr(byId("clock-time"), "datetime", now.toISOString());
  for (const el of document.querySelectorAll("[data-countdown]")) {
    setText(el, nextRun(el.dataset.countdown, ctx.nowMs()));
  }
  if (now.getSeconds() % 5 === 0) {
    for (const el of document.querySelectorAll("[data-ago]")) setText(el, ago(el.dataset.ago, ctx.nowMs()));
  }
  renderConnection();
  window.setTimeout(tickClock, 1000 - (Date.now() % 1000) + 5);
}

function initTheme() {
  const button = byId("theme-toggle");
  const media = window.matchMedia("(prefers-color-scheme: light)");
  const effective = () => document.documentElement.getAttribute("data-theme") || (media.matches ? "light" : "dark");
  const sync = () => {
    const light = effective() === "light";
    button.setAttribute("aria-pressed", light ? "true" : "false");
    button.title = light ? "Light theme is on; press for the dark theme" : "Dark theme is on; press for the light theme";
  };
  button.addEventListener("click", () => {
    const next = effective() === "light" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", next);
    writeStored(STORE_THEME, next);
    sync();
  });
  media.addEventListener("change", sync);
  sync();
}

// --- announcements (the only live region on the page) ------------------------------------------
function announce(message) {
  const region = byId("announcer");
  region.textContent = "";
  window.setTimeout(() => {
    region.textContent = message;
  }, 60);
}

// --- storage ---------------------------------------------------------------------------------
function readStored(key, allowed, fallback) {
  try {
    const value = window.localStorage.getItem(key);
    return allowed.includes(value) ? value : fallback;
  } catch {
    return fallback;
  }
}

function writeStored(key, value) {
  try {
    window.localStorage.setItem(key, value);
  } catch {
    // Storage may be unavailable; the choice then lasts for this visit only.
  }
}

// --- start -----------------------------------------------------------------------------------
function start() {
  initTheme();
  initWindows();
  tape.init(ctx);
  signals.init(ctx);
  briefs.init(ctx);
  detail.init(ctx);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      window.clearTimeout(live.timer);
    } else {
      window.clearTimeout(live.timer);
      tick();
    }
  });
  tickClock();
  tick();
}

start();
