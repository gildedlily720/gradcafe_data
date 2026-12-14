// The terminal: polls the desk's cheap fingerprint every 3 s, refetches the views only when it
// changes (and the overview at least every 15 s), pauses while the tab is hidden, backs off on
// errors and says plainly when what is on screen is stale or the desk cannot be reached.
// Every answer is checked against the request the page would make now: an older, slower answer
// (another window, source or history setting) is dropped, never painted over a newer one.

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

const VIEWS = ["overview", "tape", "signals", "alerts", "paper", "whales", "rubric"];
/** The panels each view fills: they carry its waiting, failure and not-refreshed notes. */
const VIEW_PANELS = {
  overview: ["funnel", "bots", "kills", "lag"],
  tape: ["tape"],
  signals: ["signals"],
  alerts: ["briefs"],
  paper: ["paper"],
  whales: ["whales"],
  rubric: ["rubric"],
};
const VIEW_NAMES = {
  overview: "the overview",
  tape: "the tape",
  signals: "the signals",
  alerts: "the briefs",
  paper: "the paper ledger",
  whales: "the whale list",
  rubric: "the rubric",
};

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
const issued = new Map(); // view -> number of its latest request
const loadedAt = new Map(); // view -> when it last answered
const failing = new Map(); // view -> why the desk refused it (HTTP error); retried every poll
const unanswered = new Set(); // views whose latest request never reached the desk; retried
const view = {
  window: readStored(STORE_WINDOW, WINDOWS, "session"),
  tapeSource: "",
  history: false,
};

/** Shared context handed to every panel. */
const ctx = {
  overview: null,
  rubric: null,
  signalList: null,
  clockOffset: 0,
  nowMs: () => Date.now() + ctx.clockOffset,
  today: () => etDate(new Date(ctx.nowMs())),
  threshold: () => {
    const t = ctx.overview && ctx.overview.threshold;
    return typeof t === "number" && Number.isFinite(t) ? t : 80;
  },
  /** The window the overview answered for: { key, since (a Date or null), label }. */
  window: () => {
    const w = ctx.overview && ctx.overview.window;
    if (!w || typeof w !== "object") return null;
    return { key: w.key, since: parseTs(w.since), label: typeof w.label === "string" && w.label ? w.label : "this window" };
  },
  openSignal: (id, opener) => detail.open(id, opener),
  announce,
  reloadTape: (source) => {
    view.tapeSource = source;
    return load(["tape"]).catch(noteFailure);
  },
  reloadSignals: (history) => {
    view.history = history;
    return load(["signals"]).catch(noteFailure);
  },
};

const renderers = {
  overview: (data) => {
    ctx.overview = data;
    const now = parseTs(data.now);
    if (now) ctx.clockOffset = now.getTime() - Date.now();
    renderStatus(data);
    funnel.render(data, ctx);
    bots.render(data, ctx);
    kills.render(data, ctx);
    lag.render(data, ctx);
    whales.renderRule(data, ctx);
    // The window decides which rows the tape, the signals and the briefs show.
    tape.repaint();
    signals.repaint();
    briefs.repaint();
    detail.contextChanged();
  },
  tape: (data) => tape.render(data, ctx),
  signals: (data) => {
    ctx.signalList = { items: Array.isArray(data.items) ? data.items : [], history: view.history };
    signals.render(data, ctx);
    // The funnel counts the candidates that could not be scored from this list, and the briefs
    // name a whale cluster by its market's question from it.
    if (ctx.overview) funnel.render(ctx.overview, ctx);
    briefs.repaint();
  },
  alerts: (data) => briefs.render(data, ctx),
  paper: (data) => paper.render(data, ctx),
  whales: (data) => whales.render(data, ctx),
  rubric: (data) => {
    ctx.rubric = data && typeof data === "object" ? data : null;
    rubric.render(data);
    detail.contextChanged();
  },
};

/** The request the page would make for `name` right now. */
function pathFor(name) {
  if (name === "overview") return paths.overview(view.window);
  if (name === "tape") return paths.tape(view.tapeSource);
  if (name === "signals") return paths.signals(view.history);
  return paths[name]();
}

// --- loading ---------------------------------------------------------------------------------
async function load(names) {
  const jobs = names.map((name) => {
    const n = (issued.get(name) || 0) + 1;
    issued.set(name, n);
    return { name, n, path: pathFor(name) };
  });
  const results = await Promise.allSettled(jobs.map((job) => getView(job.path)));
  let unreachable = null;
  results.forEach((result, i) => {
    const job = jobs[i];
    // A newer request for this view left after this one, or the reader changed what the view
    // asks for: this answer is out of date and is dropped.
    if (issued.get(job.name) !== job.n || pathFor(job.name) !== job.path) return;
    // An answer can say why the desk cannot give the view (a scoring rubric it cannot use).
    const problem = result.status === "fulfilled" ? problemOf(result.value.data) : "";
    if (result.status === "fulfilled" && !problem) {
      settle(job.name, result.value);
    } else if (problem || (result.reason instanceof ApiError && result.reason.status >= 400)) {
      // The desk answered but refused this view: say so in its panels, keep the rest live.
      raw.delete(job.name);
      unanswered.delete(job.name);
      failing.set(job.name, problem || result.reason.message);
    } else {
      unanswered.add(job.name);
      if (!unreachable) unreachable = result.reason;
    }
  });
  renderNotes();
  if (unreachable) throw unreachable;
  live.lastDataAt = Date.now();
}

function problemOf(data) {
  return data && typeof data === "object" && typeof data.error === "string" ? data.error.trim() : "";
}

function settle(name, { data, raw: text }) {
  failing.delete(name);
  unanswered.delete(name);
  const first = !loadedAt.has(name);
  loadedAt.set(name, Date.now());
  if (name === "overview") live.lastOverviewAt = Date.now();
  if (first) enableControls(name);
  if (raw.get(name) === text) return;
  raw.set(name, text);
  renderers[name](data);
}

/** Filters stay disabled until their panel has rows to filter. */
function enableControls(name) {
  const panel = { tape: "tape", signals: "signals" }[name];
  if (!panel) return;
  for (const el of document.querySelectorAll(`#${panel} .filters :disabled`)) el.disabled = false;
}

async function tick() {
  if (live.busy || document.hidden) return;
  live.busy = true;
  try {
    const { data } = await getView(paths.state());
    const token = data && typeof data.token === "string" ? data.token : null;
    if (!live.loaded || token !== live.token) {
      await load(VIEWS.filter((name) => name !== "rubric" || !loadedAt.has("rubric") || failing.has("rubric")));
      await detail.refresh(ctx);
      live.token = token;
      live.loaded = true;
    } else {
      const due = new Set([...failing.keys(), ...unanswered]);
      if (Date.now() - live.lastOverviewAt >= OVERVIEW_EVERY_MS) due.add("overview");
      if (due.size) await load([...due]);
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

// --- connection state and the desk's mode ------------------------------------------------------
function connectionState() {
  if (!live.loaded && live.failures === 0) return "connecting";
  if (live.failures >= OFFLINE_AFTER || (!live.loaded && live.failures > 0)) return "offline";
  if (live.failures > 0) return "stale";
  return failing.size ? "partial" : "live";
}

/** Live only when bots run inside this desk; otherwise the stored runs, or none at all. */
function modeOf(overview) {
  if (!overview) return { code: "unknown", label: "Connected" };
  if (overview.engine_attached === true) return { code: "live", label: "Live" };
  const runs = Array.isArray(overview.bots) && overview.bots.some((bot) => bot && bot.last_run);
  return runs ? { code: "recorded", label: "Recorded" } : { code: "empty", label: "No runs stored yet" };
}

function renderConnection() {
  const state = connectionState();
  const now = Date.now();
  const retry = Math.max(0, Math.round((live.nextAttemptAt - now) / 1000));
  const since = live.lastDataAt ? new Date(live.lastDataAt + ctx.clockOffset) : null;
  const shown = since ? etStamp(since, { seconds: true }) : null;
  const age = since ? duration((now - live.lastDataAt) / 1000) : null;
  const mode = modeOf(ctx.overview);
  let label;
  let detailText;
  if (state === "connecting") {
    label = "Connecting";
    detailText = "first request to the desk";
  } else if (state === "live" || state === "partial") {
    label = mode.label;
    const updated = `updated ${ago(new Date(live.lastOkAt), now)}`;
    detailText = state === "partial" ? `Connected · ${failedList()} did not refresh` : `Connected · ${updated}`;
  } else if (state === "stale") {
    label = "Stale";
    detailText = `last update failed, next try in ${retry}s`;
  } else {
    label = "Offline";
    detailText = `desk unreachable, next try in ${retry}s`;
  }
  document.body.dataset.conn = state;
  const conn = byId("conn");
  setAttr(conn, "data-state", state);
  setAttr(conn, "data-mode", mode.code);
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
  } else if (state === "partial") {
    const reasons = [...failing.entries()].map(([name, why]) => `${VIEW_NAMES[name] || name} (${why})`);
    setText(
      byId("connbar-text"),
      `Part of the desk did not refresh: ${reasons.join("; ")}. Everything else is current; ` +
        `trying again every ${POLL_MS / 1000} s.`,
    );
    bar.hidden = false;
  } else {
    bar.hidden = true;
  }
  renderNotes();
}

function failedList() {
  const names = [...failing.keys()].map((name) => VIEW_NAMES[name] || name);
  return names.length > 2 ? `${names.length} views` : names.join(" and ");
}

/** Per panel: waiting before the first answer, why it failed, or that it shows an older copy. */
function renderNotes() {
  const state = connectionState();
  const retry = Math.max(0, Math.round((live.nextAttemptAt - Date.now()) / 1000));
  const down = state === "offline" || state === "stale";
  for (const name of VIEWS) {
    const why = failing.get(name);
    const at = loadedAt.get(name);
    let note = "";
    let attn = false;
    if (why && at) {
      const when = etStamp(new Date(at + ctx.clockOffset), { seconds: true });
      note = `Not refreshed: ${why}. Showing what was loaded at ${when}; trying again every ${POLL_MS / 1000} s.`;
      attn = true;
    } else if (why) {
      note = `Could not be loaded: ${why}. Trying again every ${POLL_MS / 1000} s.`;
      attn = true;
    } else if (!at) {
      note = down
        ? `Nothing loaded yet: ${live.lastError || "the desk is unreachable"}. Next try in ${retry}s.`
        : "Waiting for the desk — nothing loaded yet.";
      attn = down;
    }
    for (const panel of VIEW_PANELS[name]) {
      const el = byId(`${panel}-note`);
      setText(el, note);
      el.hidden = !note;
      el.classList.toggle("is-attn", attn);
    }
  }
}

// --- header: status, window, clock, theme ------------------------------------------------------
function renderStatus(data) {
  const sample = byId("sample-banner");
  sample.hidden = data.demo !== true;
  document.title = data.demo === true ? "SAMPLE DATA · insiderdesk terminal" : "insiderdesk terminal";
  const version = typeof data.version === "string" ? data.version : null;
  setText(byId("foot-version"), version ? `insiderdesk ${version}` : "insiderdesk");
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
    load(["overview"])
      .catch(noteFailure)
      .finally(() => {
        if (view.window === value) document.body.classList.remove("is-refetching");
      });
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
  setText(region, "");
  window.setTimeout(() => {
    setText(region, message);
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
