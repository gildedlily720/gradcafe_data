// 02 The five bots: state (running, idle with the next run, off with the API's reason in full,
// failing with the last error), the last run and its note, and totals for the chosen window.

import { byId, fill, h, reconcile, setAttr, setText } from "../dom.js";
import { ago, countdown, duration, etParts, etStamp, humanize, int, isNum, isText, parseTs, usd } from "../format.js";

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
    ["scanned", "scored"],
    ["kept", "passed"],
    ["killed", "killed or held back"],
    ["errors", "could not score"],
  ],
  brief: [
    ["scanned", "briefs written"],
    ["signals", "delivered"],
    ["errors", "failed attempts"],
  ],
};

const ABOUT_LABELS = {
  threshold: "threshold",
  rubric_version: "rubric",
  alert_cooldown_hours: "cool-down, hours",
  realert_min_gain: "a repeat brief needs a score gain of",
  channel: "delivers to",
  max_attempts: "attempts per brief",
  min_usd: "smallest disclosed amount",
  cluster_days: "cluster window, days",
  backfill_days: "history loaded, days",
  max_reports_per_source: "reports read per poll",
};
const ABOUT_MONEY = new Set(["min_usd"]);

export function render(overview, ctx) {
  const attached = overview.engine_attached === true;
  setText(byId("bots-meta"), attached ? "live state from the running desk" : "a recording, not a live desk");
  const mode = byId("bots-mode");
  mode.hidden = attached;
  if (!attached) {
    setText(
      mode,
      "No engine is attached to this terminal, so this view is a recording: the last runs stored in the " +
        "database, with totals for the chosen window. Nothing below is running.",
    );
  }
  reconcile(
    byId("botlist"),
    Array.isArray(overview.bots) ? overview.bots : [],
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
        h("ul", { class: "bot-about" }),
        h("p", { class: "bot-totals" }),
        h("p", { class: "bot-edgar" }),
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

function update(li, bot, overview, ctx) {
  const attached = overview.engine_attached === true;
  const state = stateOf(bot, attached);
  li.dataset.state = state.code;
  setText(li.querySelector(".bot-title"), bot.title || bot.name);
  setText(li.querySelector(".bot-state-label"), state.label);
  const next = li.querySelector(".bot-next");
  if (state.next && parseTs(state.next)) {
    next.dataset.countdown = state.next;
    setText(next, countdown(state.next, ctx.nowMs()));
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
  para(li.querySelector(".bot-note"), last && isText(last.note) ? last.note : "");
  const lastOk = bot.last_ok;
  let okText = "";
  if (last && last.ok === 0) {
    okText =
      lastOk && parseTs(lastOk.started_at) ? `Last run that worked: ${etStamp(lastOk.started_at)}.` : "No run of this bot has worked yet.";
  }
  para(li.querySelector(".bot-lastok"), okText);

  renderSources(li.querySelector(".bot-sources"), bot.about && bot.about.sources);
  renderAbout(li.querySelector(".bot-about"), bot.about);

  const kind = bot.name === "convergence" || bot.name === "brief" ? bot.name : "source";
  const totals = bot.totals || {};
  const totalsEl = li.querySelector(".bot-totals");
  if (isNum(totals.runs) && totals.runs > 0) {
    const parts = [h("span", { class: "tot" }, h("b", null, int(totals.runs)), totals.runs === 1 ? " run" : " runs")];
    if (isNum(totals.failed) && totals.failed > 0) {
      parts.push(h("span", { class: "tot is-attn" }, h("b", null, int(totals.failed)), " failed"));
    }
    for (const [key, label] of TOTALS[kind]) {
      parts.push(h("span", { class: "tot" }, h("b", null, int(totals[key])), ` ${label}`));
    }
    fill(totalsEl, h("span", { class: "k" }, "In this window"), " ", ...parts);
    totalsEl.hidden = false;
  } else {
    para(totalsEl, "No runs in this window.");
  }
  para(li.querySelector(".bot-edgar"), bot.name === "form4" ? edgarNote(ctx.nowMs()) : "");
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
      if (isNum(info.poll_seconds)) bits.push(` · every ${duration(info.poll_seconds)}`);
      if (parseTs(info.last_ok_at)) bits.push(` · list read ${etStamp(info.last_ok_at)}`);
      if (!on && isText(info.reason)) bits.push(h("span", { class: "src-why" }, `Why: ${info.reason}`));
      if (isText(info.last_error)) bits.push(h("span", { class: "src-why is-attn" }, `Last error: ${info.last_error}`));
      return h("li", null, ...bits);
    }),
  );
}

function renderAbout(list, about) {
  const entries =
    about && typeof about === "object"
      ? Object.entries(about).filter(([key, v]) => key !== "sources" && plain(key, v) !== null)
      : [];
  list.hidden = entries.length === 0;
  fill(
    list,
    entries.map(([key, v]) =>
      h(
        "li",
        { class: key === "error" ? "is-attn" : "" },
        h("span", { class: "ab-key" }, ABOUT_LABELS[key] || humanize(key).toLowerCase()),
        " ",
        h("span", { class: "ab-val" }, plain(key, v)),
      ),
    ),
  );
}

function plain(key, v) {
  if (typeof v === "boolean") return v ? "yes" : "no";
  if (isNum(v)) return ABOUT_MONEY.has(key) ? usd(v) : Number.isInteger(v) ? int(v) : String(v);
  if (isText(v)) return v;
  return null;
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
