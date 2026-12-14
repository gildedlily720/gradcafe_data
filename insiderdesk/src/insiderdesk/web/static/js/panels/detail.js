// The signal detail view: every rubric component with its points and the scorer's own words, the
// evidence, the filing rows with each row's verdict, the brief if one was sent and the official
// link. A native modal dialog: Enter on a row opens it, Escape closes it, focus goes back to the
// row. The address carries #signal-<id> so the view survives a reload.

import { ApiError, getView, paths } from "../api.js";
import { byId, fill, h, keepScroll, recordLink, setAttr, setText } from "../dom.js";
import {
  DASH,
  duration,
  etDate,
  etStamp,
  eventDate,
  figure,
  humanize,
  int,
  isNum,
  isText,
  outcomePrice,
  parseTs,
  pct,
  points,
  price,
  range,
  shortAddress,
  usd,
} from "../format.js";
import { undelivered } from "./briefs.js";
import { SOURCE_NAMES } from "./funnel.js";
import { FATES, candidateName, sizeOf } from "./signals.js";

const COMPONENT_LABELS = {
  base: "Base",
  size: "Size",
  role: "Role",
  cluster: "Cluster",
  conviction: "Conviction",
  timely: "Filed on time",
  late: "Filed late",
  congress_overlap: "Congress overlap",
  congress_committee_overlap: "Committee overlap",
  entity_owner: "Entity owner",
  footnote_caution: "Footnote caution",
  penny_stock: "Penny stock",
  fund_or_shell: "Fund or shell",
  amount: "Amount",
  committee: "Committee",
  committee_rank: "Committee rank",
  leadership: "Leadership",
  freshness: "Freshness",
  owner: "Owner",
  option: "Option",
  insider_overlap: "Insider overlap",
  wallets: "Wallets",
  rank: "Wallet rank",
  price_room: "Price room",
  tight: "Tight timing",
  meaningful: "Every wallet meaningful",
  opposing: "Opposing wallets",
  thin_market: "Thin market",
  dissolved: "Dissolved",
};
const ROW_VERDICTS = { kept: "Kept", killed: "Killed", unparsed: "Unreadable", error: "Error" };
const FATE_TONE = { briefed: "kept", passed: "kept-dim", suppressed: "killed-dim", killed: "killed", new: "none" };
const TX_HASH = /^0x[0-9a-fA-F]{64}$/;

const state = { id: null, raw: null, data: null, context: "", opener: null, ctx: null, ticket: 0 };

export function init(ctx) {
  state.ctx = ctx;
  const dialog = byId("detail");
  byId("detail-close").addEventListener("click", () => dialog.close());
  dialog.addEventListener("click", (event) => {
    if (event.target === dialog) dialog.close();
  });
  dialog.addEventListener("close", closed);
  window.addEventListener("hashchange", fromHash);
  fromHash();
}

function fromHash() {
  const match = /^#signal-(\d+)$/.exec(window.location.hash);
  if (match && match[1] !== state.id) open(match[1], null);
}

/** Open the detail of signal `id`; `opener` gets the focus back when it closes. */
export function open(id, opener) {
  const dialog = byId("detail");
  state.id = String(id);
  state.opener = opener || null;
  state.raw = null;
  state.data = null;
  kicker([`Signal ${state.id}`]);
  setText(byId("detail-title"), "Loading");
  fill(byId("detail-body"), h("p", { class: "dt-loading" }, "Loading the full reasoning…"));
  if (!dialog.open) dialog.showModal();
  if (window.location.hash !== `#signal-${state.id}`) {
    window.history.replaceState(null, "", `#signal-${state.id}`);
  }
  return load(true);
}

/** Called after every change on the desk: an open detail is fetched again, keeping its scroll. */
export function refresh() {
  if (!state.id || !byId("detail").open) return Promise.resolve();
  return load(false);
}

/** What the detail reads from the rest of the desk: the sample flag, the age limit, the threshold
 * and the cool-down. When one of them arrives or changes, an open detail is painted again. */
function contextKey() {
  const ctx = state.ctx;
  const o = ctx && ctx.overview ? ctx.overview : {};
  const r = ctx && ctx.rubric ? ctx.rubric : {};
  const c = o.config || {};
  return [o.demo === true, c.alert_max_age_hours, o.threshold, r.alert_cooldown_hours, r.realert_min_gain].join("|");
}

export function contextChanged() {
  const key = contextKey();
  if (key === state.context) return;
  state.context = key;
  if (state.data && state.id && byId("detail").open) {
    keepScroll([byId("detail-body"), byId("detail")], () => paint(state.data));
  }
}

async function load(first) {
  const id = state.id;
  const ticket = ++state.ticket;
  try {
    const { data, raw } = await getView(paths.signal(id));
    if (ticket !== state.ticket || id !== state.id || raw === state.raw) return;
    state.raw = raw;
    state.data = data;
    state.context = contextKey();
    keepScroll([byId("detail-body"), byId("detail")], () => paint(data));
  } catch (err) {
    if (ticket !== state.ticket || id !== state.id) return;
    // While the desk is briefly unreachable an open detail keeps what it shows; the page says so.
    if (first || (err instanceof ApiError && err.status >= 400)) failedToLoad(err, id);
  }
}

function failedToLoad(err, id) {
  state.raw = null;
  state.data = null;
  const missing = err instanceof ApiError && err.status === 404;
  setText(byId("detail-title"), missing ? "No such signal" : "Could not load this signal");
  const retry = h("button", { type: "button", class: "linkish" }, "Try again");
  retry.addEventListener("click", () => load(true));
  fill(
    byId("detail-body"),
    h(
      "div",
      { class: "notice is-attn" },
      h("p", null, missing ? `The desk has no signal ${id}.` : `Signal ${id} could not be loaded: ${err.message}.`),
      missing ? null : h("p", null, retry),
    ),
  );
}

function closed() {
  state.ticket += 1;
  const id = state.id;
  state.id = null;
  state.raw = null;
  state.data = null;
  if (/^#signal-/.test(window.location.hash)) {
    window.history.replaceState(null, "", window.location.pathname + window.location.search);
  }
  let target = state.opener && state.opener.isConnected ? state.opener : null;
  if (!target && id) target = document.querySelector(`#sig-body tr[data-key="${CSS.escape(id)}"] button.open`);
  if (!target) {
    target = byId("signals-h");
    target.setAttribute("tabindex", "-1");
  }
  state.opener = null;
  target.focus();
}

// --- the view --------------------------------------------------------------------------------
function paint(sig) {
  const ctx = state.ctx;
  kicker([sig.kind_label, `signal ${sig.id}`, sig.is_backfill === true ? "history" : ""].filter(isText));
  setText(byId("detail-title"), titleOf(sig));
  fill(
    byId("detail-body"),
    verdict(sig, ctx),
    section("Score, component by component", waterfall(sig, ctx)),
    section("The facts", facts(sig)),
    evidence(sig),
    filings(sig),
    brief(sig),
    everything(sig),
  );
}

/** The line above the title; on the sample desk it starts with a tag, since on a phone the sheet
 * covers the page's own sample banner. */
function kicker(parts) {
  const demo = Boolean(state.ctx && state.ctx.overview && state.ctx.overview.demo === true);
  fill(byId("detail-kicker"), demo ? h("span", { class: "dt-sample" }, "Sample data") : null, parts.join(" · "));
  setAttr(byId("detail"), "data-sample", demo ? "yes" : null);
}

function titleOf(sig) {
  const name = candidateName(sig);
  if (sig.kind === "whale_cluster") return name;
  return isText(sig.subject_name) ? `${name} · ${sig.subject_name}` : name;
}

function section(title, ...content) {
  return h("section", { class: "dt-sec" }, h("h3", { class: "dt-h" }, title), ...content);
}

function text(value, fallback = DASH) {
  return isText(value) ? value : fallback;
}

// The member's committees by name where the signal names them, else by code. A subcommittee is
// listed in brackets after its committee when both are there (its code starts with the committee's).
function committeeText(codes, names) {
  const named = names && typeof names === "object" ? names : {};
  const groups = [];
  for (const code of codes.filter(isText)) {
    const name = isText(named[code]) ? named[code] : code;
    const parent = groups.find((g) => code.length > g.code.length && code.startsWith(g.code));
    if (!parent) groups.push({ code, name, subs: [] });
    else parent.subs.push(name.startsWith(`${parent.name}, `) ? name.slice(parent.name.length + 2) : name);
  }
  return groups.map((g) => (g.subs.length ? `${g.name} (${g.subs.join("; ")})` : g.name)).join("; ");
}

function thresholdOf(sig, ctx) {
  return isNum(sig.threshold) ? sig.threshold : ctx.threshold();
}

/** A score or a threshold as it is stored: a whole number as it is, any other with its decimals (a
 * score keeps one, a threshold can be set with more). Rounded, a score of 79 would read as at or
 * above a threshold of 79.4. */
function mark(v) {
  return figure(v);
}

/** How far a score falls short of the threshold, without the binary noise of the subtraction (80
 * minus 79.4 is 0.5999999999999943 in floating point; the shortfall is 0.6). */
function shortfall(threshold, value) {
  return Math.round((threshold - value) * 1e9) / 1e9;
}

/** Whether a signal's score clears the threshold as CONVERGENCE judges it (Score.passed): neither
 * number rounded, and a veto fails it whatever it scores. */
function clears(sig, threshold) {
  return isNum(sig.score) && !isText(sig.veto) && sig.score >= threshold;
}

/** A score that does not clear the threshold, set against it: below it, or vetoed. */
function against(sig, threshold) {
  const veto = isText(sig.veto) ? sig.veto : null;
  if (!(sig.score >= threshold)) return `below the threshold of ${mark(threshold)}${veto ? `, vetoed: ${veto}` : ""}`;
  return `vetoed: ${veto}, which fails a signal whatever the threshold`;
}

// --- the verdict: what happened to this candidate and why, in one paragraph ------------------
function verdict(sig, ctx) {
  const threshold = thresholdOf(sig, ctx);
  const has = isNum(sig.score);
  const passes = clears(sig, threshold);
  const fate = FATES[sig.status] || { label: text(sig.status) };
  const lines = [];
  const alert = sig.alert && typeof sig.alert === "object" ? sig.alert : null;
  if (sig.status === "briefed") {
    if (has && !passes) {
      // A brief already sent keeps its alert when a later re-score no longer clears the threshold.
      lines.push(`Scored again after its brief: ${mark(sig.score)}, ${against(sig, threshold)}. The brief that went out stands.`);
    } else {
      lines.push(`Scored ${mark(sig.score)}, at or above the threshold of ${mark(threshold)}.`);
    }
    if (alert) {
      lines.push(
        isText(alert.delivered_at)
          ? `A brief went out ${etStamp(alert.created_at)}, delivered to ${text(alert.channel, "its channel")} ${etStamp(alert.delivered_at)}.`
          : `A brief was written ${etStamp(alert.created_at)}. ${undelivered(alert)}.`,
      );
      if (isNum(alert.score) && has && mark(alert.score) !== mark(sig.score)) {
        lines.push(`It was briefed at a score of ${mark(alert.score)}; scored again later, it now stands at ${mark(sig.score)}.`);
      }
    }
  } else if (sig.status === "passed") {
    lines.push(`Scored ${mark(sig.score)}, at or above the threshold of ${mark(threshold)}. BRIEF sends it on its next run.`);
  } else if (sig.status === "suppressed" && superseded(alert)) {
    // Not a repeat held back: its own brief was written, and withdrawn before it went out when a
    // stronger signal on the subject passed. The alert's reason names that signal.
    const why = alert.status_reason.replace(/^withdrawn before it was sent:\s*/i, "").replace(/\.\s*$/, "");
    lines.push(
      `${heldScore(sig, threshold)} Its own brief was written ${etStamp(alert.created_at)} and withdrawn before it was sent: ${why}. Of two briefs on one subject that have not gone out, only the stronger may be sent.`,
    );
  } else if (sig.status === "suppressed") {
    // What held it back can be a brief written inside the cool-down (sent, waiting, or withdrawn
    // since) or a stronger signal passing: the rule is told, not that a brief went out.
    const rubric = ctx.rubric || {};
    const cool = isNum(rubric.alert_cooldown_hours) ? `the ${mark(rubric.alert_cooldown_hours)}-hour cool-down` : "the cool-down";
    const gain = isNum(rubric.realert_min_gain) ? ` (a repeat needs a score at least ${mark(rubric.realert_min_gain)} points higher)` : "";
    const repeat = `a repeat of another signal on the same subject inside ${cool}${gain}`;
    lines.push(
      passes
        ? `Scored ${mark(sig.score)}, at or above the threshold of ${mark(threshold)}, but it was held back as ${repeat}.`
        : `${heldScore(sig, threshold)} It was held back as ${repeat}.`,
    );
  } else if (sig.status === "killed") {
    lines.push(killedBecause(sig, ctx, threshold));
  } else if (sig.status === "new") {
    lines.push("Not scored yet. CONVERGENCE scores new candidates on its next run.");
  }
  if ((sig.status === "killed" || sig.status === "suppressed") && isText(sig.kill_reason_label)) {
    lines.push(h("span", { class: "dt-code" }, `Recorded reason: ${sig.kill_reason_label}`));
  }
  const value = has ? Math.max(0, Math.min(100, sig.score)) : 0;
  const meter = h(
    "span",
    { class: "meter meter-lg", "aria-hidden": "true", "data-tone": has ? FATE_TONE[sig.status] || "killed" : "none" },
    h("span", { class: "m-fill" }),
    h("span", { class: "m-thr" }),
  );
  meter.firstChild.style.width = `${value}%`;
  meter.lastChild.style.left = `${Math.max(0, Math.min(100, threshold))}%`;
  return h(
    "div",
    { class: "dt-verdict", "data-fate": sig.status },
    h(
      "p",
      { class: "dt-score" },
      h("span", { class: "dt-score-num" }, has ? mark(sig.score) : DASH),
      h("span", { class: "dt-score-of" }, "/ 100"),
      h("span", { class: "vh" }, `, threshold ${mark(threshold)}`),
    ),
    h(
      "div",
      { class: "dt-fate" },
      h("p", null, h("span", { class: `fate f-${sig.status in FATES ? sig.status : "unknown"}` }, fate.label), h("span", { class: "dt-thr" }, `threshold ${mark(threshold)}`)),
      meter,
      ...lines.map((line) => h("p", { class: "dt-why" }, line)),
    ),
  );
}

/** A brief withdrawn before it was sent because a stronger signal on its subject superseded it. */
function superseded(alert) {
  return Boolean(alert) && alert.status === "withdrawn" && isText(alert.status_reason) && /\bsuperseded by\b/i.test(alert.status_reason);
}

/** The score of a signal held back as a duplicate, set against the threshold. It was held back at a
 * score that passed, but one scored again once it is old news stays held back whatever it scores
 * now (a veto included), so that score can be under the threshold. */
function heldScore(sig, threshold) {
  if (!isNum(sig.score)) return "No score is recorded for it.";
  if (clears(sig, threshold)) return `Scored ${mark(sig.score)}, at or above the threshold of ${mark(threshold)}.`;
  return `Scored again later: ${mark(sig.score)}, ${against(sig, threshold)}.`;
}

function killedBecause(sig, ctx, threshold) {
  const code = sig.kill_reason;
  if (code === "score_below_threshold" && isText(sig.veto)) {
    return `Vetoed: ${sig.veto}. A veto kills a signal whatever else it scores, so it was not briefed.`;
  }
  if (code === "score_below_threshold" && isNum(sig.score) && sig.score < threshold) {
    const gap = shortfall(threshold, sig.score);
    return `Scored ${mark(sig.score)}: ${mark(gap)} ${gap === 1 ? "point" : "points"} short of the threshold of ${mark(threshold)}, so it was not briefed.`;
  }
  if (code === "stale_at_first_sight") return staleText(sig, ctx);
  if (code === "score_error") {
    return "It could not be scored, or its brief could not be written: the record is malformed, so nothing was briefed. Everything recorded for it is listed at the end.";
  }
  return isText(sig.kill_reason_label) ? `Killed: ${sig.kill_reason_label}.` : "Killed.";
}

/** The day a stamp that is only a date names, as written: FORM 4 WATCH writes it as 00:00 UTC and
 * CONGRESS RADAR as 00:00 Eastern, and either way its own calendar date is the filing day (in
 * Eastern time, 00:00 UTC is the evening before). Null for anything else. */
function stampDay(value) {
  const m = isText(value) ? /^(\d{4}-\d{2}-\d{2})(?:T|$)/.exec(value.trim()) : null;
  return m ? m[1] : null;
}

/** The age rule, told from the record's own times: when it became public, when the desk first saw
 * it and when it was last scored. A stamp that is only a date (00:00 that day) gets a day of slack,
 * as CONVERGENCE gives it. The stored reason is shown below as it was recorded. */
function staleText(sig, ctx) {
  const config = (ctx.overview && ctx.overview.config) || {};
  const limitHours = isNum(config.alert_max_age_hours) ? config.alert_max_age_hours : null;
  const details = sig.details && typeof sig.details === "object" ? sig.details : {};
  const dated = !isText(details.visible_at) && details.published_precision === "date";
  // After a gap between two reads of the list, visible_at is only the earliest moment it can have appeared.
  const earliest = isText(details.visible_at) && details.visible_earliest === true;
  const publicAt = parseTs(isText(details.visible_at) ? details.visible_at : sig.published_at);
  const seenAt = parseTs(sig.created_at);
  const scoredAt = parseTs(sig.scored_at);
  const kept = isNum(sig.score) ? ` Its score (${mark(sig.score)}) is kept for the record.` : "";
  if (!publicAt || !seenAt) {
    return `Killed under the alert age rule: it was already old news when CONVERGENCE first looked at it, so it is never briefed.${kept}`;
  }
  const seenAfter = Math.max(0, (seenAt.getTime() - publicAt.getTime()) / 1000);
  const since = dated ? "after the day it was filed began" : earliest ? "after the earliest moment it can have appeared" : "after it became public";
  const at = etStamp(publicAt, { seconds: true });
  const firstSight = dated
    ? `It was filed on ${stampDay(sig.published_at) || etDate(publicAt)}, a date with no time; the desk first saw it ${duration(seenAfter)} ${since}.`
    : earliest
      ? `It appeared on the official list between ${at} and the desk's first sight, ${duration(seenAfter)} later.`
      : `It became public ${at}; the desk first saw it ${duration(seenAfter)} later.`;
  if (limitHours === null) return `${firstSight} It was killed under the alert age rule, so it is never briefed.${kept}`;
  const allowedHours = dated ? limitHours + 24 : limitHours;
  const limit = dated
    ? `${int(allowedHours)}-hour age limit for a brief (${int(limitHours)} hours, plus a day because the stamp is a date)`
    : `${int(limitHours)}-hour age limit for a brief`;
  if (seenAfter > allowedHours * 3600) {
    return `${firstSight} That is past the ${limit}, so it counts as old news and is never briefed.${kept}`;
  }
  const scored =
    scoredAt && scoredAt > seenAt
      ? ` It was last scored ${etStamp(scoredAt)}, ${duration((scoredAt.getTime() - publicAt.getTime()) / 1000)} ${since}, and that scoring recorded it as too old.`
      : "";
  return `${firstSight} That is inside the ${limit}.${scored} It is killed and never briefed.${kept}`;
}

// --- the waterfall: each component moves the running total; the threshold is a dashed line ----
function waterfall(sig, ctx) {
  const comps = (Array.isArray(sig.components) ? sig.components : []).filter((c) => c && isNum(c.points));
  if (!comps.length) {
    return h(
      "p",
      { class: "muted" },
      sig.status === "new" ? "Not scored yet, so there are no components to show." : "No components were recorded for this signal.",
    );
  }
  const threshold = thresholdOf(sig, ctx);
  let run = 0;
  const steps = comps.map((c) => {
    const from = run;
    run += c.points;
    return { c, from, to: run };
  });
  const sum = run;
  const final = isNum(sig.score) ? sig.score : Math.max(0, Math.min(100, sum));
  const lo = Math.min(0, ...steps.map((st) => st.to));
  const hi = Math.max(100, ...steps.map((st) => st.to));
  const at = (v) => ((v - lo) / (hi - lo)) * 100;
  const cell = (from, to, cls) => {
    const td = h("td", { class: "wf-cell", "aria-hidden": "true" });
    const thr = h("span", { class: "wf-thr" });
    thr.style.left = `${at(threshold)}%`;
    td.append(thr);
    if (lo < 0) {
      const zero = h("span", { class: "wf-zero" });
      zero.style.left = `${at(0)}%`;
      td.append(zero);
    }
    const bar = h("span", { class: `wf-bar ${cls}` });
    bar.style.left = `${at(Math.min(from, to))}%`;
    bar.style.width = `${Math.max(0.4, (Math.abs(to - from) / (hi - lo)) * 100)}%`;
    td.append(bar);
    return td;
  };
  const axis = h("th", { scope: "col", class: "wf-axis" }, h("span", { class: "vh" }, "Running total"));
  const ticks = [lo < 0 ? lo : null, 0, threshold, 100, hi > 100 ? hi : null].filter((v) => v !== null);
  for (const v of ticks) {
    const edge = v === lo ? " ax-start" : v === hi ? " ax-end" : "";
    const tick = h("span", { class: `ax${v === threshold ? " ax-thr" : ""}${edge}`, "aria-hidden": "true" }, v === threshold ? mark(v) : int(v));
    tick.style.left = `${at(v)}%`;
    axis.append(tick);
  }
  const rows = steps.map((st) =>
    h(
      "tr",
      null,
      h("th", { scope: "row", class: "wf-label" }, COMPONENT_LABELS[st.c.code] || humanize(st.c.code)),
      h("td", { class: `num wf-pts ${st.c.points < 0 ? "is-neg" : ""}` }, points(st.c.points)),
      cell(st.from, st.to, st.c.points < 0 ? "is-neg" : "is-pos"),
      h("td", { class: "wf-why" }, text(st.c.reason, "")),
    ),
  );
  const vetoed = isText(sig.veto);
  // The stored score is the clamped sum to one decimal: it was clamped only when it differs from the
  // sum by more than that rounding (79.45 stored as 79.5 was not).
  const clamped = Math.abs(sum - final) > 0.05 + 1e-9;
  const note = vetoed
    ? `Vetoed: ${sig.veto}. A veto holds the score at 0 and fails the signal whatever the threshold.`
    : clamped
      ? `The components add up to ${mark(Math.round(sum * 10) / 10)}; a score is kept between 0 and 100, so this one is ${mark(final)}.`
      : final >= threshold
        ? `At or above the threshold of ${mark(threshold)}.`
        : `${mark(shortfall(threshold, final))} short of the threshold of ${mark(threshold)}.`;
  return h(
    "div",
    { class: "wf-wrap" },
    h(
      "table",
      { class: "wf" },
      h("caption", { class: "vh" }, "Each rubric component, its points, the running total and the scorer's explanation"),
      h(
        "thead",
        null,
        h("tr", null, h("th", { scope: "col" }, "Component"), h("th", { scope: "col", class: "num" }, "Points"), axis, h("th", { scope: "col" }, "Why")),
      ),
      h("tbody", null, rows),
      h(
        "tfoot",
        null,
        h(
          "tr",
          null,
          h("th", { scope: "row", class: "wf-label" }, "Score"),
          h("td", { class: "num wf-pts wf-total" }, mark(final)),
          cell(0, Math.max(0, Math.min(100, final)), !vetoed && final >= threshold ? "is-pass" : "is-fail"),
          h("td", { class: "wf-why" }, note),
        ),
      ),
    ),
  );
}

// --- the facts -------------------------------------------------------------------------------
function facts(sig) {
  const d = sig.details && typeof sig.details === "object" ? sig.details : {};
  const rows = [];
  const add = (label, value, always = false) => {
    const missing = value === null || value === undefined || value === "" || value === DASH;
    if (missing && !always) return;
    rows.push(h("div", { class: "fact" }, h("dt", null, label), h("dd", null, missing ? DASH : value)));
  };
  add("Who", [text(sig.actor), isText(sig.actor_role) ? ` (${sig.actor_role})` : ""].join(""), true);
  const size = sizeOf(sig);
  add("Size", size.text === DASH ? DASH : `${size.text}${size.note ? `, ${size.note}` : ""}`, true);
  if (sig.kind === "insider_buy") insiderFacts(sig, d, add);
  else if (sig.kind === "congress_trade") congressFacts(sig, d, add);
  else if (sig.kind === "whale_cluster") whaleFacts(sig, d, add);
  const day = d.published_precision === "date" ? stampDay(sig.published_at) : null;
  add("Published", day ? `${day}, a date with no time` : etStamp(sig.published_at, { seconds: true }), true);
  add("First seen by the desk", etStamp(sig.created_at, { seconds: true }));
  add("Scored", etStamp(sig.scored_at, { seconds: true }));
  add("Rubric version", text(sig.rubric_version, ""));
  add("Official record", recordLink(sig.official_url, titleOf(sig)), true);
  return h("dl", { class: "facts" }, rows);
}

function insiderFacts(sig, d, add) {
  if (isNum(sig.quantity)) add("Bought", `${int(sig.quantity)} shares at ${price(sig.entry_price)} average`);
  // Table I can carry preferred stock, units or notes: say what was bought, as filed.
  const titles = Array.isArray(d.security_titles) ? d.security_titles.filter(isText) : [];
  if (titles.length) {
    const swap = d.equity_swap === true ? "; an equity swap was involved" : "";
    add(titles.length === 1 ? "Security" : "Securities", `${titles.join("; ")}${swap}`);
  }
  const first = eventDate(d.first_tx_date || sig.event_time);
  const several = isText(d.last_tx_date) && d.last_tx_date !== d.first_tx_date;
  add("Traded", `${first}${several ? `–${d.last_tx_date}` : ""}`, true);
  if (isNum(d.business_days_to_file)) {
    const n = d.business_days_to_file;
    // The days count from the first purchase, or from a later one when the first was reported early.
    const from = isText(d.counted_from) && d.counted_from !== d.first_tx_date ? `the purchase of ${d.counted_from}` : several ? "the first trade" : "the trade";
    add("Filed", `${int(n)} business ${n === 1 ? "day" : "days"} after ${from}${d.late === true ? ", late" : ""}`);
  }
  // Purchase dates after the filing day, or decades before it, are mistyped: not judged for timeliness.
  const odd = Array.isArray(d.date_problems) ? d.date_problems.filter(isText) : [];
  if (odd.length) add("Date problem", `${odd.join(", ")} as filed cannot be right; not counted for the filing lag`);
  if (isNum(d.shares_after)) {
    const change = d.new_position === true ? ", a new position" : isNum(d.holding_increase_pct) ? `, up ${pct(d.holding_increase_pct)}` : "";
    add("Holding after", `${int(d.shares_after)} shares${change}`);
  }
  const owners = Array.isArray(d.owners) ? d.owners.filter((o) => o && isText(o.name)) : [];
  if (owners.length) add(owners.length === 1 ? "Reporting owner" : "Reporting owners", owners.map(ownerText).join("; "));
  if (d.is_entity === true) add("Owner type", "an entity, not a person");
  if (Array.isArray(d.footnote_flags) && d.footnote_flags.length) add("Footnote flags", d.footnote_flags.filter(isText).join(", "));
  add("Sector", sectorText(d));
  add("Accession number", text(d.accession, ""));
  add("Issuer CIK", text(d.issuer_cik, ""));
}

function ownerText(o) {
  const roles = [];
  if (isText(o.officer_title)) roles.push(o.officer_title);
  else if (o.is_officer === true) roles.push("officer");
  if (o.is_director === true) roles.push("director");
  if (o.is_ten_percent_owner === true) roles.push("10% owner");
  return roles.length ? `${o.name} (${roles.join(", ")})` : o.name;
}

function sectorText(d) {
  if (!isText(d.sector)) return isText(d.sic) ? `SIC ${d.sic}` : "";
  return isText(d.sic) ? `${d.sector} (SIC ${d.sic})` : d.sector;
}

function congressFacts(sig, d, add) {
  add("Traded", eventDate(sig.event_time), true);
  if (isText(d.filing_date)) {
    const lag = isNum(d.lag_days) ? `, ${int(d.lag_days)} ${d.lag_days === 1 ? "day" : "days"} after the trade` : "";
    add("Disclosed", `${d.filing_date}${lag}`);
  }
  if (isText(d.visible_at)) {
    // After a gap between two reads of the list, only the earliest moment it can have appeared is known.
    const at = etStamp(d.visible_at, { seconds: true });
    add("Appeared on the official list", d.visible_earliest === true ? `between ${at} and the desk's first sight` : at);
  }
  const tx = [isText(d.tx_type) ? humanize(d.tx_type) : "", isText(d.owner) ? `owner: ${d.owner}` : ""].filter(Boolean);
  add("Transaction", tx.join("; "));
  if (isText(d.asset_type)) {
    const typed = isText(d.asset_type_raw) ? `${d.asset_type} (${d.asset_type_raw})` : d.asset_type;
    // A put bought takes the sell side of the stock; say which side the option bets on.
    const bought = d.tx_type === "purchase";
    const bet = d.option_kind === "put" ? `: a bet ${bought ? "on" : "against"} a fall` : d.option_kind === "call" ? `: a bet ${bought ? "on" : "against"} a rise` : "";
    add("Asset type", isText(d.option_kind) ? `${typed}, a ${d.option_kind}${bet}` : typed);
  }
  const match = d.committee_match && typeof d.committee_match === "object" ? d.committee_match : null;
  if (match && isText(match.committee_name)) {
    const title = isText(match.title) ? `, ${match.title}` : "";
    const why = [match.level, match.why].filter(isText).join(": ");
    add("Committee match", `${match.committee_name}${title}${why ? ` (${why})` : ""}`);
  }
  if (Array.isArray(d.committees) && d.committees.length) add("Committees", committeeText(d.committees, d.committee_names));
  add("Leadership", text(d.leadership, ""));
  add("Sector", sectorText(d));
  const amended = isNum(d.amendment) && d.amendment > 0 ? `, amendment ${int(d.amendment)}` : isText(d.filing_status) ? `, row marked ${d.filing_status}` : "";
  add("Report", isText(d.report_id) ? `${d.report_id}${isText(d.row) ? `, row ${d.row}` : ""}${amended}` : "");
  add("History", text(d.history_why, ""));
}

function whaleFacts(sig, d, add) {
  add("Outcome", [sig.direction, d.outcome].filter(isText).join(" "));
  if (isNum(d.wallet_count)) {
    const of = isNum(d.tracked_count) ? ` of ${int(d.tracked_count)} tracked wallets` : " tracked wallets";
    const needs = isNum(d.min_wallets) ? ` (a cluster needs ${int(d.min_wallets)})` : "";
    add("Wallets", `${int(d.wallet_count)}${of}${needs}`);
  }
  if (isNum(sig.quantity)) add("Bought", `${int(sig.quantity)} shares at ${outcomePrice(sig.entry_price)} average`);
  if (isNum(d.span_seconds)) {
    add("Formed in", `${duration(d.span_seconds)}${isNum(d.window_seconds) ? `, inside a ${duration(d.window_seconds)} window` : ""}`);
  }
  if (isText(d.first_trade_at)) add("Fills", `${etStamp(d.first_trade_at, { seconds: true })} to ${etStamp(d.last_trade_at, { seconds: true })}`);
  const now = d.price_now && typeof d.price_now === "object" ? d.price_now : null;
  if (now && (isNum(now.best_bid) || isNum(now.best_ask))) {
    add("Price when scored", `${outcomePrice(now.best_bid)} bid, ${outcomePrice(now.best_ask)} ask (${etStamp(now.at)})`);
  }
  const opposing = d.opposing && typeof d.opposing === "object" ? d.opposing : null;
  if (opposing && isNum(opposing.wallets)) {
    add("Opposing", opposing.wallets ? `${int(opposing.wallets)} wallets, ${usd(opposing.usd)}` : "no tracked wallet bought the other side");
  }
  const market = d.market && typeof d.market === "object" ? d.market : null;
  if (market) {
    const bits = [];
    if (market.closed === true) bits.push("closed");
    if (isText(market.end_date)) bits.push(`ends ${eventDate(market.end_date)}`);
    if (isNum(market.liquidity)) bits.push(`liquidity ${usd(market.liquidity)}`);
    if (isNum(market.volume)) bits.push(`volume ${usd(market.volume)}`);
    add("Market", bits.join("; "));
  }
  // false only when a later round found the receipts and one contradicts a fill; the reason says which
  const why = isText(d.onchain_reason) ? d.onchain_reason : "";
  const unchecked = why ? `not checked on chain: ${why}` : "not checked on chain";
  add("On-chain check", d.onchain_verified === true ? "fills confirmed on chain" : d.onchain_verified === false ? why || "the chain contradicts these fills" : unchecked);
  add("Market page", recordLink(d.market_url, "market"));
}

// --- the evidence ----------------------------------------------------------------------------
function evidence(sig) {
  if (sig.kind === "whale_cluster") return section("The wallets", wallets(sig));
  const ev = sig.evidence && typeof sig.evidence === "object" ? sig.evidence : {};
  const cluster = Array.isArray(ev.cluster) ? ev.cluster.filter((m) => m && typeof m === "object") : [];
  const overlap = Array.isArray(ev.overlap) ? ev.overlap.filter((m) => m && typeof m === "object") : [];
  const who = sig.kind === "congress_trade" ? "members" : "insiders";
  const days = isNum(ev.cluster_window_days) && ev.cluster_window_days > 0 ? `${int(ev.cluster_window_days)}-day ` : "";
  const parts = [];
  if (cluster.length) {
    parts.push(h("p", { class: "dt-lede" }, `${int(cluster.length)} ${cluster.length === 1 ? who.slice(0, -1) : who} in the ${days}cluster window, counting this one:`));
    parts.push(members(cluster, "Cluster members"));
  } else {
    parts.push(h("p", { class: "dt-lede muted" }, "No cluster evidence was recorded."));
  }
  if (overlap.length) {
    const other = sig.kind === "congress_trade" ? "insider buys" : "members of Congress";
    const match = ev.overlap_committee_match === true ? " (with a committee match)" : "";
    parts.push(h("p", { class: "dt-lede" }, `Corroboration from ${other} in the same stock${match}:`));
    parts.push(members(overlap, "Corroboration from another source"));
  }
  return section("The evidence", ...parts);
}

function members(list, caption) {
  return h(
    "div",
    { class: "table-wrap" },
    h(
      "table",
      { class: "grid mini" },
      h("caption", { class: "vh" }, caption),
      h(
        "thead",
        null,
        h(
          "tr",
          null,
          h("th", { scope: "col" }, "Name"),
          h("th", { scope: "col" }, "Role"),
          h("th", { scope: "col", class: "num" }, "Size"),
          h("th", { scope: "col" }, "Dates"),
          h("th", { scope: "col" }, h("span", { class: "vh" }, "Official record")),
        ),
      ),
      h(
        "tbody",
        null,
        list.map((m) =>
          h(
            "tr",
            null,
            h("th", { scope: "row", "data-label": "Name" }, text(m.name)),
            h("td", { "data-label": "Role" }, text(m.role)),
            h("td", { class: "num", "data-label": "Size" }, isNum(m.usd) ? usd(m.usd) : range(m.amount_min, m.amount_max)),
            h("td", { "data-label": "Dates" }, dates(m.first_date, m.last_date)),
            h("td", { "data-label": "Record" }, recordLink(m.url, text(m.name, "member")) || DASH),
          ),
        ),
      ),
    ),
  );
}

function dates(first, last) {
  if (!isText(first)) return text(last);
  return isText(last) && last !== first ? `${first}–${last}` : first;
}

function wallets(sig) {
  const d = sig.details && typeof sig.details === "object" ? sig.details : {};
  const list = Array.isArray(d.wallets) ? d.wallets.filter((w) => w && typeof w === "object") : [];
  if (!list.length) return h("p", { class: "muted" }, "No wallet rows were recorded.");
  return h(
    "div",
    { class: "table-wrap" },
    h(
      "table",
      { class: "grid mini" },
      h("caption", { class: "vh" }, "The tracked wallets in this cluster"),
      h(
        "thead",
        null,
        h(
          "tr",
          null,
          h("th", { scope: "col", class: "num" }, "Rank"),
          h("th", { scope: "col" }, "Wallet"),
          h("th", { scope: "col", class: "num" }, "Bought"),
          h("th", { scope: "col", class: "num" }, "Avg price"),
          h("th", { scope: "col" }, "First fill"),
          h("th", { scope: "col", class: "num" }, "Board profit"),
          h("th", { scope: "col" }, "Transaction"),
        ),
      ),
      h(
        "tbody",
        null,
        list.map((w) => {
          const tx = isText(w.tx_hash) && TX_HASH.test(w.tx_hash) ? h("code", { class: "tx", title: w.tx_hash }, shortAddress(w.tx_hash)) : null;
          return h(
            "tr",
            null,
            h("td", { class: "num", "data-label": "Rank", title: isNum(w.list_rank) ? `number ${int(w.list_rank)} in the tracked list` : null }, isNum(w.rank) ? `#${int(w.rank)}` : DASH),
            h("th", { scope: "row", "data-label": "Wallet", title: text(w.address, "") || null }, shortAddress(w.address)),
            h("td", { class: "num", "data-label": "Bought" }, usd(w.usd)),
            h("td", { class: "num", "data-label": "Avg price" }, outcomePrice(w.avg_price)),
            h("td", { "data-label": "First fill" }, etStamp(w.first_trade_at, { seconds: true })),
            h("td", { class: "num", "data-label": "Board profit" }, usd(w.pnl)),
            h("td", { "data-label": "Transaction" }, tx || DASH),
          );
        }),
      ),
    ),
  );
}

// --- the filing rows, each with its own verdict ------------------------------------------------
function filings(sig) {
  if (sig.kind === "whale_cluster") return null;
  const list = Array.isArray(sig.filings) ? sig.filings.filter((f) => f && typeof f === "object") : [];
  if (!list.length) return section("The filing rows", h("p", { class: "muted" }, "No filing is linked to this signal."));
  return section(
    "The filing rows",
    ...list.map((f) =>
      h(
        "div",
        { class: "filing" },
        h(
          "p",
          { class: "filing-head" },
          h("b", null, SOURCE_NAMES[f.source] || text(f.source)),
          isText(f.ext_id) ? ` ${f.ext_id}` : "",
          ` · published ${etStamp(f.published_at)} `,
          recordLink(f.url, `${SOURCE_NAMES[f.source] || "filing"} ${text(f.ext_id, "")}`.trim()),
        ),
        rowsTable(Array.isArray(f.rows) ? f.rows : [], signalRow(sig, f)),
      ),
    ),
  );
}

/** The report's own number of the row this signal came from, when `f` is the report its key names. */
function signalRow(sig, f) {
  const d = sig.details && typeof sig.details === "object" ? sig.details : {};
  if (sig.kind !== "congress_trade" || !isText(d.report_id) || d.report_id !== f.ext_id) return null;
  return isText(d.row) || isNum(d.row) ? String(d.row) : null;
}

/** A row's number as its report prints it, the number "row N" uses: the listing order (seq) can run
 * the other way (the Senate lists rows in reverse). Rows without one fall back to the order. */
function rowNumber(r) {
  if (isText(r.row)) return r.row;
  if (isNum(r.row)) return int(r.row);
  return isNum(r.seq) ? int(r.seq) : DASH;
}

function rowsTable(rows, mine) {
  if (!rows.length) return h("p", { class: "muted" }, "No rows were stored for this filing.");
  const isMine = (r) => mine !== null && (isText(r.row) || isNum(r.row)) && String(r.row) === mine;
  return h(
    "div",
    { class: "table-wrap" },
    h(
      "table",
      { class: "grid mini rows-table" },
      h("caption", { class: "vh" }, "Rows of this filing with each row's verdict"),
      h(
        "thead",
        null,
        h(
          "tr",
          null,
          h("th", { scope: "col", class: "num" }, "#"),
          h("th", { scope: "col" }, "Code"),
          h("th", { scope: "col" }, "Security"),
          h("th", { scope: "col" }, "Traded"),
          h("th", { scope: "col", class: "num" }, "Shares"),
          h("th", { scope: "col", class: "num" }, "Price"),
          h("th", { scope: "col", class: "num" }, "Value"),
          h("th", { scope: "col" }, "Owner"),
          h("th", { scope: "col" }, "Verdict"),
        ),
      ),
      h(
        "tbody",
        null,
        rows.map((r) =>
          h(
            "tr",
            { "data-verdict": text(r.disposition, ""), "data-signal-row": isMine(r) },
            h("td", { class: "num", "data-label": "#" }, isMine(r) ? h("b", null, rowNumber(r)) : rowNumber(r)),
            h("td", { "data-label": "Code" }, [text(r.tx_code), isText(r.direction) ? ` ${r.direction}` : ""].join("")),
            h("th", { scope: "row", "data-label": "Security" }, security(r)),
            h("td", { "data-label": "Traded" }, eventDate(r.tx_date)),
            h("td", { class: "num", "data-label": "Shares" }, isNum(r.shares) ? int(r.shares) : DASH),
            h("td", { class: "num", "data-label": "Price" }, price(r.price)),
            h("td", { class: "num", "data-label": "Value" }, isNum(r.value) ? usd(r.value) : range(r.amount_min, r.amount_max)),
            h("td", { "data-label": "Owner" }, text(r.owner)),
            h(
              "td",
              { "data-label": "Verdict" },
              h("span", { class: `verdict v-${r.disposition in ROW_VERDICTS ? r.disposition : "unknown"}` }, ROW_VERDICTS[r.disposition] || DASH),
              isText(r.kill_reason_label) ? h("span", { class: "row-why" }, r.kill_reason_label) : null,
              isMine(r) ? h("span", { class: "row-why" }, "This signal's row") : null,
            ),
          ),
        ),
      ),
    ),
  );
}

function security(r) {
  const name = text(r.asset_name, "");
  if (!isText(r.ticker)) return name || DASH;
  return name.includes(r.ticker) ? name : `${name}${name ? " " : ""}(${r.ticker})`;
}

// --- the brief, exactly as sent ----------------------------------------------------------------
function brief(sig) {
  const alert = sig.alert && typeof sig.alert === "object" ? sig.alert : null;
  if (!alert) return null;
  const lines = Array.isArray(alert.lines) ? alert.lines.map((line) => (typeof line === "string" ? line : "")) : [];
  const delivered = isText(alert.delivered_at);
  const tries = isNum(alert.attempts) ? `${int(alert.attempts)} ${alert.attempts === 1 ? "attempt" : "attempts"}` : "";
  return section(
    "The brief",
    h("pre", { class: "brief-lines" }, lines.join("\n")),
    h(
      "p",
      { class: `brief-meta ${delivered ? "" : "is-attn"}` },
      `Written ${etStamp(alert.created_at)} at score ${mark(alert.score)}. `,
      delivered
        ? `Delivered to ${text(alert.channel, "its channel")} ${etStamp(alert.delivered_at)}${tries ? ` (${tries})` : ""}.`
        : `${undelivered(alert)}.`,
    ),
    !delivered && isText(alert.delivery_error) ? h("p", { class: "dt-code" }, `Recorded error: ${alert.delivery_error}`) : null,
  );
}

// --- everything recorded, for the reader who wants the raw fields ------------------------------
function everything(sig) {
  const rows = [];
  flatten("details", sig.details, rows);
  flatten("evidence", sig.evidence, rows);
  if (!rows.length) return null;
  return h(
    "details",
    { class: "dt-raw" },
    h("summary", null, `Everything recorded for this signal (${int(rows.length)} fields)`),
    h(
      "dl",
      { class: "raw" },
      rows.map(([key, value]) => h("div", null, h("dt", null, key), h("dd", null, value))),
    ),
  );
}

function flatten(prefix, value, out) {
  if (out.length >= 400) return;
  if (Array.isArray(value)) {
    if (value.every((v) => v === null || typeof v !== "object")) {
      out.push([prefix, value.length ? value.map(rawText).join(", ") : "none"]);
    } else {
      value.forEach((v, i) => flatten(`${prefix}[${i + 1}]`, v, out));
    }
    return;
  }
  if (value && typeof value === "object") {
    for (const [key, v] of Object.entries(value)) flatten(`${prefix}.${key}`, v, out);
    return;
  }
  out.push([prefix, rawText(value)]);
}

function rawText(v) {
  if (v === null || v === undefined || v === "") return DASH;
  if (typeof v === "boolean") return v ? "true" : "false";
  if (typeof v === "number") return Number.isFinite(v) ? String(v) : DASH;
  return String(v);
}
