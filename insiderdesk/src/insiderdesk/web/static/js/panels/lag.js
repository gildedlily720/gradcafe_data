// 07 Disclosure lag: per source, calendar days from the trade to its official filing. A big
// median, the spread on one shared axis (min to max, a tick at p90, a dot at the median) and,
// for Congress, the 45-day limit the law allows. The axis stops at twice the largest p90 (and at
// least at the limit): one mis-dated row cannot stretch it, and a longer maximum is marked at the
// end of the axis and given in numbers below it.

import { byId, fill, h, reconcile, setText } from "../dom.js";
import { DASH, decimal, hours, int, isNum, pct } from "../format.js";
import { SOURCE_NAMES } from "./funnel.js";

const LAG_SOURCES = ["form4", "house_ptr", "senate_ptr"];
const UNITS = { form4: "Form 4 rows", house_ptr: "House trades", senate_ptr: "Senate trades" };
const MIN_AXIS_DAYS = 45;
const MAX_TICKS = 7;
const STEPS = [5, 15, 30, 45, 90, 180, 365, 730, 1825, 3650, 18250, 36500];

const days = (v) => (Number.isInteger(v) ? int(v) : decimal(v));

/** One axis for every source: the days it spans and its tick step (never more than 7 ticks). */
export function lagAxis(lags) {
  let top = MIN_AXIS_DAYS;
  for (const lag of lags) {
    if (isNum(lag.limit_days)) top = Math.max(top, lag.limit_days);
    if (isNum(lag.max)) top = Math.max(top, isNum(lag.p90) ? Math.min(lag.max, 2 * lag.p90) : lag.max);
  }
  const step = STEPS.find((s) => Math.ceil(top / s) + 1 <= MAX_TICKS) || Math.ceil(top / (MAX_TICKS - 1));
  return { max: Math.ceil(top / step) * step, step };
}

export function render(overview) {
  const sources = Array.isArray(overview.sources) ? overview.sources : [];
  const rows = LAG_SOURCES.map((key) => sources.find((s) => s && s.key === key) || { key, lag_days: null, visibility: null });
  const axis = lagAxis(rows.map((s) => s.lag_days).filter((lag) => lag && typeof lag === "object"));
  reconcile(
    byId("laglist"),
    rows,
    (s) => s.key,
    (s) => {
      const li = h(
        "li",
        { class: "lag" },
        h("div", { class: "lag-head" }, h("h3", { class: "lag-name" }), h("p", { class: "lag-n" })),
        h("p", { class: "lag-median" }, h("span", { class: "lag-big" }), h("span", { class: "lag-unit" })),
        h("div", { class: "lag-strip", "aria-hidden": "true" }),
        h("div", { class: "lag-axis", "aria-hidden": "true" }),
        h("p", { class: "lag-stats" }),
        h("p", { class: "lag-over" }),
        h("p", { class: "lag-vis" }),
      );
      update(li, s, axis);
      return li;
    },
    (li, s) => update(li, s, axis),
  );
  setText(
    byId("lag-foot"),
    "Calendar days from the trade to its official filing, over the dated trades in the database (the window does not apply). " +
      "A Senate amendment's trades count from the report it amends; House and Form 4 rows from amended reports, " +
      "whose original date is not on file, are left out, and a trade that both reports carry is counted once. " +
      "Median: half were disclosed faster. p90: nine in ten were disclosed within that many days. " +
      "Polymarket fills have no disclosure lag: they are read from the market as they happen.",
  );
}

function update(li, s, axis) {
  const all = s.lag_days && typeof s.lag_days === "object" ? s.lag_days : null;
  // Dated rows can all be left out (n is 0): the notes below still say how many and why.
  const lag = all && isNum(all.n) && all.n > 0 ? all : null;
  const axisMax = axis.max;
  li.dataset.source = s.key;
  li.classList.toggle("is-empty", !lag);
  setText(li.querySelector(".lag-name"), SOURCE_NAMES[s.key] || s.key);
  setText(li.querySelector(".lag-n"), lag ? `${int(lag.n)} ${UNITS[s.key] || "rows"}` : "");
  setText(li.querySelector(".lag-big"), lag ? days(lag.median) : DASH);
  setText(
    li.querySelector(".lag-unit"),
    lag ? `${lag.median === 1 ? "day" : "days"}, median` : all ? "none counted" : "no dated trades yet",
  );
  const strip = li.querySelector(".lag-strip");
  const beyond = Boolean(lag && isNum(lag.max) && lag.max > axisMax);
  if (lag) {
    const clamp = (v) => Math.max(0, Math.min(axisMax, isNum(v) ? v : 0));
    const at = (v) => `${(100 * clamp(v)) / axisMax}%`;
    const span = (cls, left, width) => {
      const el = h("span", { class: cls });
      el.style.left = left;
      if (width !== undefined) el.style.width = width;
      return el;
    };
    const parts = [
      span("ls-track", "0%", "100%"),
      span("ls-range", at(lag.min), `${(100 * Math.max(0, clamp(lag.max) - clamp(lag.min))) / axisMax}%`),
      span("ls-p90", at(lag.p90)),
      span("ls-med", at(lag.median)),
    ];
    if (isNum(lag.limit_days)) parts.unshift(span("ls-limit", at(lag.limit_days)));
    if (beyond) parts.push(span("ls-beyond", "100%"));
    fill(strip, parts);
  } else {
    fill(strip);
  }
  li.classList.toggle("has-beyond", beyond);
  const axisEl = li.querySelector(".lag-axis");
  const axisKey = `${axisMax}|${axis.step}|${lag && isNum(lag.limit_days) ? lag.limit_days : ""}`;
  if (axisEl.dataset.key !== axisKey) {
    axisEl.dataset.key = axisKey;
    fill(axisEl, axisTicks(axis, lag ? lag.limit_days : null));
  }
  setText(
    li.querySelector(".lag-stats"),
    lag
      ? `min ${days(lag.min)} · median ${days(lag.median)} · p90 ${days(lag.p90)} · max ${days(lag.max)} days` +
          (beyond ? ` (the longest runs past the ${int(axisMax)}-day end of the axis)` : "")
      : "",
  );
  const over = li.querySelector(".lag-over");
  if (lag && isNum(lag.limit_days)) {
    const n = isNum(lag.over_limit) ? lag.over_limit : 0;
    setText(
      over,
      n
        ? `${int(n)} of ${int(lag.n)} (${pct(lag.over_limit_pct)}) were disclosed after the ${int(lag.limit_days)}-day limit.`
        : `None was disclosed after the ${int(lag.limit_days)}-day limit.`,
    );
    over.classList.toggle("is-attn", n > 0);
    over.hidden = false;
  } else {
    setText(over, "");
    over.hidden = true;
  }
  const extra = [];
  if (all && isNum(all.negative) && all.negative > 0) {
    const one = all.negative === 1;
    extra.push(
      `${int(all.negative)} ${one ? "row is" : "rows are"} dated after ${one ? "its" : "their"} own report ` +
        "(an error in the source document) and left out.",
    );
  }
  if (all && isNum(all.amended_left_out) && all.amended_left_out > 0) {
    const one = all.amended_left_out === 1;
    extra.push(
      `${int(all.amended_left_out)} ${one ? "row" : "rows"} from amended reports or their originals ${one ? "is" : "are"} left out: ` +
        "a repeat of a trade counted from the other report, or a row of an amendment whose original date is not on file.",
    );
  }
  const vis = visibility(s.visibility);
  if (vis) extra.push(vis);
  const visEl = li.querySelector(".lag-vis");
  setText(visEl, extra.join(" "));
  visEl.hidden = extra.length === 0;
}

/** How long a report took to show up on the official list after its filing stamp. The desk
 * stores these to a tenth of an hour, and they are printed with no more precision than that. */
function visibility(v) {
  if (!v || typeof v !== "object") return "";
  const parts = [];
  const timed = v.timed && typeof v.timed === "object" ? v.timed : null;
  if (timed && isNum(timed.n) && timed.n > 0) {
    parts.push(
      `From the filing stamp to the official list: ${hours(timed.median_hours)} at the median ` +
        `(p90 ${hours(timed.p90_hours)}, longest ${hours(timed.max_hours)}; ${int(timed.n)} timed ${timed.n === 1 ? "report" : "reports"}).`,
    );
  }
  const dated = v.dated && typeof v.dated === "object" ? v.dated : null;
  if (dated && isNum(dated.n) && dated.n > 0) {
    const sameDay = (x) => (x === 0 ? "the same day" : `${days(x)} ${x === 1 ? "day" : "days"} later`);
    parts.push(
      `${int(dated.n)} with a filing date only: ${isNum(dated.median_days) ? sameDay(dated.median_days) : DASH} at the median` +
        (isNum(dated.max_days) && dated.max_days !== dated.median_days ? `, ${sameDay(dated.max_days)} at the longest.` : "."),
    );
  }
  return parts.join(" ");
}

function axisTicks(axis, limit) {
  const ticks = [];
  const at = (v) => `${(100 * v) / axis.max}%`;
  const hasLimit = isNum(limit) && limit > 0 && limit <= axis.max;
  for (let v = 0; v <= axis.max; v += axis.step) {
    const isLimit = hasLimit && v === limit;
    // A plain tick right next to the limit's own label would overprint it.
    if (hasLimit && !isLimit && Math.abs(v - limit) < axis.step / 2) continue;
    const label = isLimit ? `${int(v)}-day limit` : v === axis.max ? `${int(v)} days` : int(v);
    const tick = h("span", { class: `ax${isLimit ? " ax-limit" : ""}${v === axis.max ? " ax-end" : ""}` }, label);
    tick.style.left = at(v);
    ticks.push(tick);
  }
  if (hasLimit && limit % axis.step !== 0) {
    const tick = h("span", { class: "ax ax-limit" }, `${int(limit)}-day limit`);
    tick.style.left = at(limit);
    ticks.push(tick);
  }
  return ticks;
}
