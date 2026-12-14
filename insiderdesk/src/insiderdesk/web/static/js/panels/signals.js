// 04 Signals: every candidate CONVERGENCE scored in the chosen window, its score on the 0-100
// scale against the threshold, its fate and its size. A row opens the full reasoning (detail.js).
// The window counts a signal from when the desk first saw it, as the funnel does.

import { byId, fill, h, markNew, reconcile, setAttr, setText } from "../dom.js";
import { DASH, etCell, etStamp, figure, int, isNum, isText, parseTs, range, score, shortAddress, usd } from "../format.js";

export const FATES = {
  briefed: { label: "Briefed", note: "" },
  passed: { label: "Passed", note: "waiting for BRIEF" },
  killed: { label: "Killed", note: "" },
  suppressed: { label: "Held back", note: "a repeat inside the cool-down" },
  new: { label: "Not yet scored", note: "waiting for CONVERGENCE" },
};
/** The meter is coloured by what happened to the candidate, not by its score alone. */
const FATE_TONE = { briefed: "kept", passed: "kept-dim", suppressed: "killed-dim", killed: "killed", new: "none" };
const LIMIT = 500;

const state = {
  items: [],
  kind: "",
  fate: "",
  seen: new Set(),
  primed: false,
  ctx: null,
};

export function init(ctx) {
  state.ctx = ctx;
  byId("sig-kind").addEventListener("change", (event) => {
    state.kind = event.target.value;
    paint(new Set());
  });
  byId("sig-fate").addEventListener("change", (event) => {
    state.fate = event.target.value;
    paint(new Set());
  });
  byId("sig-history").addEventListener("change", (event) => {
    state.primed = false;
    ctx.reloadSignals(event.target.checked);
  });
  byId("sig-body").addEventListener("click", (event) => {
    if (event.target.closest("a, button")) return;
    const row = event.target.closest("tr");
    const button = row && row.querySelector("button.open");
    if (button) button.click();
  });
}

export function render(data, ctx) {
  state.ctx = ctx;
  state.items = Array.isArray(data.items) ? data.items : [];
  const fresh = new Set();
  const arrivals = [];
  for (const item of state.items) {
    const key = String(item.id);
    if (state.primed && !state.seen.has(key)) {
      fresh.add(key);
      if (item.is_backfill !== true) arrivals.push(item);
    }
    state.seen.add(key);
  }
  state.primed = true;
  paint(fresh);
  if (arrivals.length) ctx.announce(announcement(arrivals));
}

/** Paint again with what is loaded (the window changed). */
export function repaint() {
  if (state.primed) paint(new Set());
}

/** In the window when the desk first saw it inside the window (the funnel's rule). */
export function inWindow(item, since) {
  if (!since) return true;
  const at = parseTs(item.created_at);
  return at !== null && at >= since;
}

function announcement(items) {
  const newest = items[0];
  const what = `${newest.kind_label || "signal"} ${isText(newest.subject) ? newest.subject : ""}`.trim();
  const fate = (FATES[newest.status] || {}).label || newest.status;
  const scored = isNum(newest.score) ? `, score ${score(newest.score)}` : "";
  const lead = items.length === 1 ? "New signal" : `${int(items.length)} new signals; newest`;
  return `${lead}: ${what}${scored}, ${String(fate).toLowerCase()}.`;
}

function matches(item) {
  if (state.kind && item.kind !== state.kind) return false;
  if (state.fate && item.status !== state.fate) return false;
  return true;
}

function paint(fresh) {
  const ctx = state.ctx;
  if (!ctx) return;
  renderAxis(ctx.threshold());
  const today = ctx.today();
  const win = ctx.window();
  const windowed = state.items.filter((item) => inWindow(item, win ? win.since : null));
  const shown = windowed.filter(matches);
  const created = reconcile(
    byId("sig-body"),
    shown,
    (item) => item.id,
    (item) => {
      const tr = h(
        "tr",
        null,
        h("td", { class: "c-when", "data-label": "Published" }, h("time"), h("span", { class: "t-date" })),
        h(
          "td",
          { class: "c-score", "data-label": "Score" },
          h("span", { class: "meter", "aria-hidden": "true" }, h("span", { class: "m-fill" }), h("span", { class: "m-thr" })),
          h("span", { class: "sc-num" }),
        ),
        h("td", { class: "c-fate", "data-label": "Fate" }, h("span", { class: "fate" }), h("span", { class: "fate-note" })),
        h(
          "th",
          { scope: "row", class: "c-cand", "data-label": "Candidate" },
          h("button", { type: "button", class: "open" }),
          h("span", { class: "cand-sub" }),
        ),
        h("td", { class: "c-who", "data-label": "Who" }, h("span", { class: "who" }), h("span", { class: "who-role" })),
        h("td", { class: "c-size num", "data-label": "Size" }, h("span", { class: "size" }), h("span", { class: "size-note" })),
      );
      tr.querySelector("button.open").addEventListener("click", (event) => ctx.openSignal(tr.dataset.key, event.currentTarget));
      update(tr, item, today, ctx);
      return tr;
    },
    (tr, item) => update(tr, item, today, ctx),
  );
  markNew(new Set([...created].filter((tr) => fresh.has(tr.dataset.key))));

  const total = windowed.length;
  const filtered = state.kind || state.fate;
  const history = windowed.filter((item) => item.is_backfill === true).length;
  let count = filtered ? `${int(shown.length)} of ${int(total)} in this window` : `${int(total)} in this window`;
  if (history) count += `, ${int(history)} of them history`;
  if (state.items.length >= LIMIT) count += ` · newest ${int(LIMIT)} loaded`;
  setText(byId("sig-count"), state.items.length ? count : "none yet");
  setText(byId("signals-meta"), `every candidate CONVERGENCE scored, first seen ${win ? win.label : "in this window"}`);
  const empty = byId("sig-empty");
  if (shown.length) {
    empty.hidden = true;
  } else if (total) {
    const clear = h("button", { type: "button", class: "linkish" }, "Show every signal");
    clear.addEventListener("click", () => {
      state.kind = "";
      state.fate = "";
      byId("sig-kind").value = "";
      byId("sig-fate").value = "";
      paint(new Set());
      byId("sig-kind").focus();
    });
    fill(empty, "No signal matches these filters. ", clear);
    empty.hidden = false;
  } else if (state.items.length) {
    fill(empty, `No signal was first seen ${win ? win.label : "in this window"}. A wider window in the masthead shows older ones.`);
    empty.hidden = false;
  } else {
    fill(
      empty,
      "No signals yet. A signal is born when a bot keeps a record worth scoring: an open-market insider buy above the " +
        "dollar floor, a congressional trade that survives the filters, or a cluster of tracked wallets.",
    );
    empty.hidden = false;
  }
}

/** The 0 and threshold marks above the score column (every meter below shares them; the track ends at 100). */
function renderAxis(threshold) {
  const axis = byId("sc-axis");
  if (axis.dataset.threshold === String(threshold)) return;
  axis.dataset.threshold = String(threshold);
  setText(byId("sig-key"), `Each bar is a score out of 100, shaded by its fate; the upright line marks the threshold of ${figure(threshold)}.`);
  const tick = (value, cls) => {
    const el = h("span", { class: `ax ${cls}` }, int(value));
    el.style.left = `${value}%`;
    return el;
  };
  fill(axis, tick(0, "ax-0"), tick(threshold, "ax-thr"));
}

export function sizeOf(item) {
  if (item.kind === "congress_trade" || (!isNum(item.amount_usd) && (isNum(item.amount_min) || isNum(item.amount_max)))) {
    return { text: range(item.amount_min, item.amount_max), note: "disclosed range" };
  }
  if (item.kind === "whale_cluster") return { text: usd(item.amount_usd), note: "net buying" };
  return { text: usd(item.amount_usd), note: isNum(item.amount_usd) ? "paid" : "" };
}

export function candidateName(item) {
  if (item.kind === "whale_cluster") return isText(item.subject_name) ? item.subject_name : text(item.subject);
  return text(item.subject);
}

function update(tr, item, today, ctx) {
  const cells = tr.children;
  tr.classList.toggle("is-history", item.is_backfill === true);
  tr.dataset.fate = item.status;

  const time = cells[0].firstChild;
  const [clock, date] = etCell(item.published_at, today);
  setText(time, clock);
  setText(cells[0].lastChild, date);
  setAttr(time, "datetime", isText(item.published_at) ? item.published_at : null);
  setAttr(cells[0], "title", `published ${etStamp(item.published_at, { seconds: true })}`);

  const threshold = isNum(item.threshold) ? item.threshold : ctx.threshold();
  const meter = cells[1].firstChild;
  const has = isNum(item.score);
  const value = has ? Math.max(0, Math.min(100, item.score)) : 0;
  meter.dataset.tone = has ? FATE_TONE[item.status] || "killed" : "none";
  meter.firstChild.style.width = `${value}%`;
  meter.lastChild.style.left = `${Math.max(0, Math.min(100, threshold))}%`;
  setText(cells[1].lastChild, has ? score(item.score) : DASH);
  setAttr(cells[1], "title", has ? `score ${figure(item.score)} of 100; the threshold is ${figure(threshold)}` : "not scored");

  const fate = FATES[item.status] || { label: text(item.status), note: "" };
  const fateEl = cells[2].firstChild;
  fateEl.className = `fate f-${item.status in FATES ? item.status : "unknown"}`;
  setText(fateEl, fate.label);
  const why = item.status === "killed" && isText(item.kill_reason_label) ? item.kill_reason_label : fate.note;
  setText(cells[2].lastChild, why);

  const button = cells[3].firstChild;
  setText(button, candidateName(item));
  const label = `${item.kind_label || "Signal"} ${candidateName(item)}: open the full reasoning`;
  setAttr(button, "aria-label", label);
  const sub = [item.kind_label, item.kind === "insider_buy" ? "" : isText(item.trade) ? item.trade : item.direction, item.kind === "whale_cluster" ? "" : item.subject_name].filter(isText);
  if (item.is_backfill === true) sub.push("history");
  setText(cells[3].lastChild, sub.join(" · "));

  setText(cells[4].firstChild, isText(item.actor) ? shortAddress(item.actor) : DASH);
  setText(cells[4].lastChild, text(item.actor_role, ""));

  const size = sizeOf(item);
  setText(cells[5].firstChild, size.text);
  setText(cells[5].lastChild, size.note);
}

function text(value, fallback = DASH) {
  return isText(value) ? value : fallback;
}

