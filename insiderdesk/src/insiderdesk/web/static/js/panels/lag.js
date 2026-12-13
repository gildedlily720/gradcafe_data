// 07 Disclosure lag: per source, calendar days from the trade to its official filing. A big
// median, the spread on one shared axis (min to max, a tick at p90, a dot at the median) and,
// for Congress, the 45-day limit the law allows.

import { byId, fill, h, reconcile, setText } from "../dom.js";
import { duration, int, isNum, pct } from "../format.js";
import { SOURCE_NAMES } from "./funnel.js";

const LAG_SOURCES = ["form4", "house_ptr", "senate_ptr"];
const UNITS = { form4: "Form 4 rows", house_ptr: "House trades", senate_ptr: "Senate trades" };

const days = (v) => (isNum(v) ? (Number.isInteger(v) ? int(v) : v.toFixed(1)) : "—");

export function render(overview) {
  const sources = Array.isArray(overview.sources) ? overview.sources : [];
  const rows = LAG_SOURCES.map((key) => sources.find((s) => s && s.key === key) || { key, lag_days: null, visibility: null });
  const top = rows.reduce((m, s) => Math.max(m, s.lag_days && isNum(s.lag_days.max) ? s.lag_days.max : 0, s.lag_days && isNum(s.lag_days.limit_days) ? s.lag_days.limit_days : 0), 45);
  const axisMax = Math.ceil(top / 15) * 15;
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
      update(li, s, axisMax);
      return li;
    },
    (li, s) => update(li, s, axisMax),
  );
  setText(
    byId("lag-foot"),
    "Calendar days from the trade to its official filing, over every dated trade in the database (the window does not apply). " +
      "Median: half were disclosed faster. p90: nine in ten were disclosed within that many days. " +
      "Polymarket fills have no disclosure lag: they are read from the market as they happen.",
  );
}

function update(li, s, axisMax) {
  const lag = s.lag_days && typeof s.lag_days === "object" ? s.lag_days : null;
  li.dataset.source = s.key;
  li.classList.toggle("is-empty", !lag);
  setText(li.querySelector(".lag-name"), SOURCE_NAMES[s.key] || s.key);
  setText(li.querySelector(".lag-n"), lag ? `${int(lag.n)} ${UNITS[s.key] || "rows"}` : "");
  setText(li.querySelector(".lag-big"), lag ? days(lag.median) : "—");
  setText(li.querySelector(".lag-unit"), lag ? `${lag.median === 1 ? "day" : "days"}, median` : "no dated trades yet");
  const strip = li.querySelector(".lag-strip");
  if (lag) {
    const at = (v) => `${(100 * Math.max(0, Math.min(axisMax, v))) / axisMax}%`;
    const span = (cls, left, width) => {
      const el = h("span", { class: cls });
      el.style.left = left;
      if (width !== undefined) el.style.width = width;
      return el;
    };
    const parts = [
      span("ls-track", "0%", "100%"),
      span("ls-range", at(lag.min), `${(100 * Math.max(0, lag.max - lag.min)) / axisMax}%`),
      span("ls-p90", at(lag.p90)),
      span("ls-med", at(lag.median)),
    ];
    if (isNum(lag.limit_days)) parts.unshift(span("ls-limit", at(lag.limit_days)));
    fill(strip, parts);
  } else {
    fill(strip);
  }
  const axis = li.querySelector(".lag-axis");
  const axisKey = `${axisMax}|${lag && isNum(lag.limit_days) ? lag.limit_days : ""}`;
  if (axis.dataset.key !== axisKey) {
    axis.dataset.key = axisKey;
    fill(axis, axisTicks(axisMax, lag ? lag.limit_days : null));
  }
  setText(
    li.querySelector(".lag-stats"),
    lag ? `min ${days(lag.min)} · median ${days(lag.median)} · p90 ${days(lag.p90)} · max ${days(lag.max)} days` : "",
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
  if (lag && isNum(lag.negative) && lag.negative > 0) {
    extra.push(`${int(lag.negative)} ${lag.negative === 1 ? "row is" : "rows are"} dated after their own report (an error in the source document) and left out.`);
  }
  const vis = visibility(s.visibility);
  if (vis) extra.push(vis);
  const visEl = li.querySelector(".lag-vis");
  setText(visEl, extra.join(" "));
  visEl.hidden = extra.length === 0;
}

/** How long a report took to show up on the official list after its filing stamp. */
function visibility(v) {
  if (!v || typeof v !== "object") return "";
  const parts = [];
  const timed = v.timed && typeof v.timed === "object" ? v.timed : null;
  if (timed && isNum(timed.n) && timed.n > 0) {
    const hrs = (x) => (isNum(x) ? duration(x * 3600) : "—");
    parts.push(
      `After filing, reports appeared on the official list within ${hrs(timed.median_hours)} at the median ` +
        `(p90 ${hrs(timed.p90_hours)}, max ${hrs(timed.max_hours)}; ${int(timed.n)} timed).`,
    );
  }
  const dated = v.dated && typeof v.dated === "object" ? v.dated : null;
  if (dated && isNum(dated.n) && dated.n > 0) {
    parts.push(`${int(dated.n)} dated only: median ${days(dated.median_days)} days, max ${days(dated.max_days)}.`);
  }
  return parts.join(" ");
}

function axisTicks(axisMax, limit) {
  const ticks = [];
  for (let v = 0; v <= axisMax; v += 15) {
    const isLimit = isNum(limit) && v === limit;
    const label = isLimit ? `${v}-day limit` : v === axisMax ? `${v} days` : String(v);
    const tick = h("span", { class: `ax${isLimit ? " ax-limit" : ""}${v === axisMax ? " ax-end" : ""}` }, label);
    tick.style.left = `${(100 * v) / axisMax}%`;
    ticks.push(tick);
  }
  return ticks;
}
