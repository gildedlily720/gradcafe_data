// 02 The five bots: state (running, idle with the next run, off with the API's reason in full,
// failing with the last error), the last run and its note, a few settings in words, the rest
// under Settings, and totals for the chosen window, with how much of them is history: the funnel
// leaves history out, so a card that counts it says so.

import { byId, fill, h, reconcile, setAttr, setText } from "../dom.js";
import { DASH, ago, duration, etParts, etStamp, every, figure, humanize, int, interval, isNum, isText, nextRun, parseTs, price, usd } from "../format.js";

/** What each RunStats field means for each kind of bot. */
const TOTALS = {
  source: [
    ["scanned", "scanned"],
    ["kept", "kept"],
    ["killed", "killed"],
    ["signals", "candidates"],
    ["requests", "requests"],
  ],
  convergence: [
    ["scanned", "scorings, re-scores included"],
    ["kept", "passed"],
    ["killed", "killed or held back"],
    ["errors", "could not be scored"],
  ],
  brief: [
    ["scanned", "briefs written"],
    ["signals", "delivered"],
    ["errors", "failed attempts"],
  ],
};

const PERIODS = { all: "all-time", month: "past month", week: "past week", day: "past day" };
const days = (v) => (isNum(v) ? `${int(v)} ${v === 1 ? "day" : "days"}` : DASH);
const unit = (word) => (v) => (isNum(v) ? `${int(v)} ${word}` : DASH);

/** Every setting a bot reports, in words with its unit. Keys missing here are shown humanized. */
const SETTINGS = {
  min_usd: ["Smallest amount", usd],
  poll_seconds: ["Checks the feed every", interval],
  cluster_days: ["Cluster window", days],
  backfill_days: ["Reports read back, by filing date", days],
  max_reports_per_source: ["Reports read per check", int],
  edgar_open: ["EDGAR accepting filings now", (v) => (v ? "yes" : "no")],
  next_open: ["EDGAR next opens", (v) => etStamp(v)],
  last_feed_at: ["Feed last read", (v) => etStamp(v)],
  discovery: ["Discovery", (v) => v],
  period: ["Profit board", (v) => PERIODS[v] || v],
  top_n: ["Wallets taken from the board", int],
  min_profit_ratio: ["Profit per share traded, at least", price],
  active_days: ["Traded within the last", days],
  window_seconds: ["A cluster forms within", interval],
  min_wallets: ["Wallets in a cluster, at least", int],
  min_trade_usd: ["Net buying per wallet, at least", usd],
  refresh_seconds: ["Wallet list rebuilt every", interval],
  onchain_confirmation: ["On-chain check", (v) => (v === "default" ? "the default Polygon endpoint" : v)],
  tracked: ["Wallets followed", int],
  build_summary: ["Wallet list", (v) => v],
  open_clusters: ["Clusters forming now", int],
  threshold: ["Threshold", figure],
  rubric_version: ["Rubric", (v) => v],
  alert_cooldown_hours: ["Cool-down between briefs on one subject", unit("hours")],
  realert_min_gain: ["A repeat brief needs a score gain of", unit("points")],
  channel: ["Delivers to", (v) => (v === "console" ? "the console" : v)],
  tries_when_refused: ["Tries when the channel refuses a brief", int],
};
/** Left out: the whale rule sentence repeats the Whale list panel; the rest is nested state. */
const NOT_SHOWN = new Set(["sources", "watches", "build", "state"]);

/** The one line of settings a card shows; every other setting goes under Settings. */
const FACTS = {
  form4: (a) => [
    isNum(a.min_usd) ? `insider buys of ${usd(a.min_usd)} or more` : "",
    isNum(a.poll_seconds) && a.poll_seconds > 0 ? `checks EDGAR ${every(a.poll_seconds)}` : "",
    a.edgar_open === true ? "EDGAR is accepting filings" : "",
    a.edgar_open === false && parseTs(a.next_open) ? `EDGAR closed until ${etStamp(a.next_open)}` : "",
  ],
  congress: (a) => [isNum(a.min_usd) ? `trades of ${usd(a.min_usd)} or more` : ""],
  whales: (a) => [
    isNum(a.tracked) ? `follows ${int(a.tracked)} wallets` : "",
    isNum(a.poll_seconds) && a.poll_seconds > 0 ? `reads their fills ${every(a.poll_seconds)}` : "",
    isNum(a.open_clusters) ? `${int(a.open_clusters)} ${a.open_clusters === 1 ? "cluster" : "clusters"} forming` : "",
  ],
  convergence: (a) => [
    isNum(a.threshold) ? `passes a score of ${figure(a.threshold)} or more` : "",
    isText(a.rubric_version) ? `rubric ${a.rubric_version}` : "",
  ],
  brief: (a) => [
    isText(a.channel) ? `sends to ${a.channel === "console" ? "the console" : a.channel}` : "",
    isText(a.retried_for) ? `retries a failed delivery ${a.retried_for}` : "",
  ],
};
const FACT_KEYS = {
  form4: ["min_usd", "poll_seconds", "edgar_open", "next_open"],
  congress: ["min_usd"],
  whales: ["tracked", "poll_seconds", "open_clusters"],
  convergence: ["threshold", "rubric_version"],
  brief: ["channel", "retried_for"],
};

export function render(overview, ctx) {
  const attached = overview.engine_attached === true;
  const list = Array.isArray(overview.bots) ? overview.bots : [];
  const runs = list.some((bot) => bot && bot.last_run);
  const win = ctx.window();
  setText(byId("bots-meta"), `totals ${win ? win.label : "for this window"}`);
  const mode = byId("bots-mode");
  mode.hidden = attached;
  if (!attached) {
    setText(
      mode,
      runs
        ? "Recorded: no engine is attached to this terminal, so these are the last stored runs and nothing here is running."
        : "No runs stored yet. Each bot's runs appear here once the desk runs (insiderdesk run).",
    );
  }
  reconcile(
    byId("botlist"),
    list,
    (bot) => bot.name,
    (bot) => {
      const li = h(
        "li",
        { class: "bot" },
        h(
          "div",
          { class: "bot-head" },
          h("h3", { class: "bot-title" }),
          h(
            "p",
            { class: "bot-state" },
            h("span", { class: "glyph", "aria-hidden": "true" }),
            h("span", { class: "bot-state-label" }),
            h("span", { class: "bot-next" }),
          ),
        ),
        h("p", { class: "bot-reason" }),
        h("p", { class: "bot-hint" }),
        h("p", { class: "bot-last" }),
        h("p", { class: "bot-note" }),
        h("p", { class: "bot-lastok" }),
        h("ul", { class: "bot-sources" }),
        h("p", { class: "bot-facts" }),
        h("p", { class: "bot-totals" }),
        h("p", { class: "bot-edgar" }),
        h("details", { class: "bot-settings" }, h("summary", null, "Settings"), h("dl", { class: "bot-about" })),
      );
      update(li, bot, overview, ctx);
      return li;
    },
    (li, bot) => update(li, bot, overview, ctx),
  );
}

function stateOf(bot, attached) {
  const last = bot.last_run;
  const errs = last && isNum(last.errors) && last.errors > 0 ? `, ${plural(last.errors, "error")}` : "";
  if (attached) {
    if (bot.enabled === false) {
      return { code: "off", label: "Off", detail: isText(bot.reason) ? bot.reason : "switched off" };
    }
    if (bot.running) return { code: "running", label: "Running now" };
    if (last && last.ok === 0) return { code: "failing", label: "Failing", detail: errorText(last), next: bot.next_run_at };
    return { code: errs ? "idle-errors" : "idle", label: last ? `Idle${errs}` : "Idle, no run yet", next: bot.next_run_at };
  }
  if (!last) return { code: "never", label: "No run recorded" };
  if (last.ok === 0) return { code: "failing", label: "Last run failed", detail: errorText(last) };
  return { code: errs ? "recorded-errors" : "recorded", label: `Last run finished${errs}` };
}

function errorText(run) {
  return isText(run.error) ? run.error : "the run failed and stored no error text";
}

/** A run note without the bracketed kill-code tally the store appends ("[f4_sale=115, ...]"):
 * those counts are in Why things die, in words. */
function noteText(note) {
  if (!isText(note)) return "";
  return note.replace(/\s*\[(?:[a-z0-9_]+=\d+(?:,\s*)?)+\]\s*$/i, "").trim();
}

function update(li, bot, overview, ctx) {
  const attached = overview.engine_attached === true;
  const state = stateOf(bot, attached);
  const about = bot.about && typeof bot.about === "object" ? bot.about : {};
  li.dataset.state = state.code;
  setText(li.querySelector(".bot-title"), bot.title || bot.name);
  setText(li.querySelector(".bot-state-label"), state.label);
  const next = li.querySelector(".bot-next");
  if (state.next && parseTs(state.next)) {
    next.dataset.countdown = state.next;
    setText(next, nextRun(state.next, ctx.nowMs()));
    setAttr(next, "title", `next run at ${etStamp(state.next, { seconds: true })}`);
  } else {
    delete next.dataset.countdown;
    setText(next, "");
    setAttr(next, "title", null);
  }
  para(li.querySelector(".bot-reason"), state.detail ? `${state.code === "off" ? "Why" : "Error"}: ${state.detail}` : "");
  para(li.querySelector(".bot-hint"), hint(bot, state, overview.config || {}));

  const last = bot.last_run;
  const lastEl = li.querySelector(".bot-last");
  if (last && parseTs(last.started_at)) {
    const took = secondsBetween(last.started_at, last.finished_at);
    fill(
      lastEl,
      h("span", { class: "k" }, "Last run"),
      " ",
      h("span", { "data-ago": last.started_at, title: etStamp(last.started_at, { seconds: true }) }, ago(last.started_at, ctx.nowMs())),
      ` · ${etStamp(last.started_at)}`,
      isNum(took) ? ` · took ${duration(took)}` : "",
    );
    lastEl.hidden = false;
  } else {
    para(lastEl, attached ? "" : "Nothing recorded for this bot yet.");
  }
  para(li.querySelector(".bot-note"), last ? noteText(last.note) : "");
  const lastOk = bot.last_ok;
  let okText = "";
  if (last && last.ok === 0) {
    okText =
      lastOk && parseTs(lastOk.started_at) ? `Last run that worked: ${etStamp(lastOk.started_at)}.` : "No run of this bot has worked yet.";
  }
  para(li.querySelector(".bot-lastok"), okText);

  renderSources(li.querySelector(".bot-sources"), about.sources);
  const facts = (FACTS[bot.name] ? FACTS[bot.name](about) : []).filter(Boolean);
  para(li.querySelector(".bot-facts"), facts.length ? capitalize(facts.join(" · ")) : "");
  renderSettings(li.querySelector(".bot-settings"), about, FACT_KEYS[bot.name] || []);

  const kind = bot.name === "convergence" || bot.name === "brief" ? bot.name : "source";
  const totals = bot.totals || {};
  const totalsEl = li.querySelector(".bot-totals");
  if (isNum(totals.runs) && totals.runs > 0) {
    const parts = [h("span", { class: "tot" }, h("b", null, int(totals.runs)), totals.runs === 1 ? " run" : " runs")];
    if (isNum(totals.failed) && totals.failed > 0) {
      parts.push(h("span", { class: "tot is-attn" }, h("b", null, int(totals.failed)), " failed"));
    }
    // Of a source bot's candidates, those made from older records (history); of CONVERGENCE's
    // scorings, the history candidates, which it scores only for the record.
    const history = isNum(bot.history) && bot.history > 0 ? bot.history : 0;
    for (const [key, label] of TOTALS[kind]) {
      const ofThem = history && kind === "source" && key === "signals" ? [", ", h("b", null, int(history)), " of them from history"] : [];
      parts.push(h("span", { class: "tot" }, h("b", null, int(totals[key])), ` ${label}`, ...ofThem));
      if (history && kind === "convergence" && key === "scanned") {
        parts.push(h("span", { class: "tot" }, h("b", null, int(history)), " from history, scored only for the record"));
      }
    }
    // A real separator, read and copied with the numbers so they never run together.
    const joined = parts.flatMap((part, i) => (i ? [h("span", { class: "tot-sep" }, " · "), part] : [part]));
    fill(totalsEl, h("span", { class: "k" }, "In this window"), " ", ...joined);
    totalsEl.hidden = false;
  } else {
    para(totalsEl, "No runs in this window.");
  }
  const engineSaysEdgar = typeof about.edgar_open === "boolean";
  para(li.querySelector(".bot-edgar"), bot.name === "form4" && !engineSaysEdgar ? edgarNote(ctx.nowMs()) : "");
}

/** EDGAR's filing hours, read off the desk clock. Holidays are not guessed at. */
function edgarNote(nowMs) {
  const p = etParts(new Date(nowMs));
  const hour = Number(p.hour);
  if (p.weekday === "Sat" || p.weekday === "Sun") {
    return "EDGAR is closed for the weekend. It accepts filings 06:00–22:00 ET on business days, so expect few or no new Form 4s before Monday.";
  }
  if (hour < 6 || hour >= 22) {
    return "EDGAR is closed for the night. It accepts filings 06:00–22:00 ET on business days.";
  }
  return "";
}

/** What to set, when the API's own reason does not already say it. */
function hint(bot, state, config) {
  if (state.code !== "off") return "";
  const reason = isText(bot.reason) ? bot.reason : "";
  if (bot.name === "form4" && config.sec_user_agent_set === false && !reason.includes("SEC_USER_AGENT")) {
    return "To switch it on, set SEC_USER_AGENT to your name and an email address (sent to sec.gov only).";
  }
  if (reason === "not selected") return "Left out by INSIDERDESK_BOTS or --bots; add it to that list to include it.";
  return "";
}

function renderSources(list, sources) {
  const entries = sources && typeof sources === "object" ? Object.entries(sources) : [];
  list.hidden = entries.length === 0;
  fill(
    list,
    entries.map(([key, src]) => {
      const info = src && typeof src === "object" ? src : {};
      const on = info.enabled !== false;
      const bits = [
        h("span", { class: `src-state ${on ? "is-on" : "is-off"}` }, on ? "on" : "off"),
        " ",
        h("b", null, isText(info.label) ? info.label : key),
      ];
      if (isNum(info.poll_seconds) && info.poll_seconds > 0) bits.push(` · ${every(info.poll_seconds)}`);
      if (parseTs(info.last_ok_at)) bits.push(` · list read ${etStamp(info.last_ok_at)}`);
      if (!on && isText(info.reason)) bits.push(h("span", { class: "src-why" }, `Why: ${info.reason}`));
      if (isText(info.last_error)) bits.push(h("span", { class: "src-why is-attn" }, `Last error: ${info.last_error}`));
      const state = info.state && typeof info.state === "object" ? info.state : {};
      const problems = Array.isArray(state.problems) ? state.problems.filter(isText) : [];
      for (const problem of problems.slice(0, 5)) bits.push(h("span", { class: "src-why is-attn" }, problem));
      if (problems.length > 5) bits.push(h("span", { class: "src-why is-attn" }, `and ${problems.length - 5} more`));
      if (isText(state.error)) bits.push(h("span", { class: "src-why is-attn" }, `Status unreadable: ${state.error}`));
      return h("li", null, ...bits);
    }),
  );
}

/** Every other setting, collapsed: labelled in words, with units and Eastern times. */
function renderSettings(details, about, factKeys) {
  const rows = Object.entries(about)
    .filter(([key]) => !NOT_SHOWN.has(key) && !factKeys.includes(key))
    .map(([key, value]) => setting(key, value))
    .filter(Boolean);
  details.hidden = rows.length === 0;
  fill(
    details.querySelector(".bot-about"),
    rows.map(([label, value]) => h("div", null, h("dt", null, label), h("dd", null, value))),
  );
}

function setting(key, value) {
  const known = SETTINGS[key];
  if (value === null || value === undefined || value === "") return null;
  if (known) {
    if (typeof value === "object") return null;
    const shown = known[1](value);
    return isText(shown) && shown !== DASH ? [known[0], shown] : null;
  }
  const label = humanize(key);
  if (typeof value === "boolean") return [label, value ? "yes" : "no"];
  if (isNum(value)) return [label, int(value)];
  if (isText(value)) return [label, parseTs(value) && /^\d{4}-\d\d-\d\dT/.test(value) ? etStamp(value) : value];
  if (typeof value === "object" && !Array.isArray(value)) {
    const counts = Object.entries(value).filter(([, n]) => isNum(n) && n > 0);
    return counts.length ? [label, counts.map(([code, n]) => `${humanize(code).toLowerCase()} ${int(n)}`).join(", ")] : null;
  }
  return null;
}

function capitalize(s) {
  return s.charAt(0).toUpperCase() + s.slice(1);
}

function plural(n, word) {
  return `${int(n)} ${n === 1 ? word : `${word}s`}`;
}

function para(el, value) {
  setText(el, value || "");
  el.hidden = !value;
}

function secondsBetween(a, b) {
  const start = parseTs(a);
  const end = parseTs(b);
  return start && end ? Math.max(0, (end.getTime() - start.getTime()) / 1000) : null;
}
