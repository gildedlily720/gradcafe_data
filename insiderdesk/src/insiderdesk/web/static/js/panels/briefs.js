// 05 Briefs: the five-line messages exactly as BRIEF wrote them (monospace, line breaks kept),
// with the time, the score and how delivery went, for the briefs written in the chosen window.

import { byId, h, markNew, reconcile, setAttr, setText } from "../dom.js";
import { ago, etStamp, figure, int, isNum, isText, parseTs, score } from "../format.js";

const LIMIT = 200;
const state = { items: [], seen: new Set(), primed: false, ctx: null };

/** Why a brief has not gone out: still being tried, or given up or withdrawn and never sent. */
export function undelivered(item) {
  const tries = isNum(item.attempts) ? `${int(item.attempts)} ${item.attempts === 1 ? "attempt" : "attempts"}` : "";
  const reason = isText(item.status_reason) ? item.status_reason.replace(/^withdrawn before it was sent:\s*/i, "") : "";
  if (item.status === "withdrawn") return `Withdrawn before it was sent${reason ? `: ${reason}` : ""}`;
  if (item.status === "given_up") {
    return `Given up${tries ? ` after ${tries}` : ""}, never sent: ${reason || deliveryError(item.delivery_error)}`;
  }
  return `Not delivered yet${tries ? ` after ${tries}` : ""}: ${deliveryError(item.delivery_error)}`;
}

/** A delivery error in words; the stored text stays one hover (or one detail view) away. */
export function deliveryError(raw) {
  if (!isText(raw)) return "no error was recorded";
  const http = /\b(?:HTTP|status)\D{0,3}([45]\d\d)\b/i.exec(raw);
  if (/broken pipe|errno 32/i.test(raw)) return "the console it was written to had closed";
  if (/\b429\b|rate.?limit/i.test(raw)) return "the channel asked the desk to slow down (rate limited)";
  if (http && http[1].startsWith("5")) return `the channel had a server error (HTTP ${http[1]})`;
  if (http) return `the channel refused it (HTTP ${http[1]})`;
  if (/time(?:d)?\s?out/i.test(raw)) return "the channel did not answer in time";
  if (/connect|resolve|getaddrinfo|name or service|unreachable|refused/i.test(raw)) return "the channel could not be reached";
  return raw.replace(/^[A-Za-z_.]*(?:Error|Exception):\s*/, "");
}

export function init(ctx) {
  state.ctx = ctx;
  byId("brieflist").addEventListener("click", (event) => {
    const button = event.target.closest("button.open-signal");
    if (button && button.dataset.signal) ctx.openSignal(button.dataset.signal, button);
  });
}

export function render(data, ctx) {
  state.ctx = ctx;
  state.items = Array.isArray(data.items) ? data.items : [];
  const fresh = new Set();
  for (const item of state.items) {
    const key = String(item.id);
    if (state.primed && !state.seen.has(key)) fresh.add(key);
    state.seen.add(key);
  }
  state.primed = true;
  paint(fresh);
}

/** Paint again with what is loaded (the window changed). */
export function repaint() {
  if (state.primed) paint(new Set());
}

function paint(fresh) {
  const ctx = state.ctx;
  const win = ctx.window();
  const since = win ? win.since : null;
  const items = state.items.filter((item) => {
    if (!since) return true;
    const at = parseTs(item.created_at);
    return at !== null && at >= since;
  });
  const created = reconcile(
    byId("brieflist"),
    items,
    (item) => item.id,
    (item) => {
      const li = h(
        "li",
        { class: "brief" },
        h(
          "div",
          { class: "brief-head" },
          h("span", { class: "brief-score" }, h("span", { class: "vh" }, "score "), h("b"), h("span", { class: "brief-of", "aria-hidden": "true" }, "/100")),
          h("span", { class: "brief-what" }),
          h("span", { class: "brief-time" }, h("time"), h("span", { class: "brief-ago" })),
        ),
        h("pre", { class: "brief-lines" }),
        h(
          "div",
          { class: "brief-foot" },
          h("span", { class: "delivery" }, h("span", { class: "glyph", "aria-hidden": "true" }), h("span", { class: "delivery-text" })),
          h("button", { type: "button", class: "linkish open-signal" }, "Full reasoning"),
        ),
      );
      update(li, item, ctx);
      return li;
    },
    (li, item) => update(li, item, ctx),
  );
  markNew(new Set([...created].filter((li) => fresh.has(li.dataset.key))));

  const delivered = items.filter((a) => isText(a.delivered_at)).length;
  const label = win ? win.label : "in this window";
  const capped = state.items.length >= LIMIT ? `, newest ${int(LIMIT)} loaded` : "";
  setText(
    byId("briefs-meta"),
    items.length
      ? `${int(items.length)} ${items.length === 1 ? "brief" : "briefs"} ${label}, ${int(delivered)} delivered${capped}; exactly as sent`
      : `the five-line messages written ${label}, exactly as sent`,
  );
  const empty = byId("briefs-empty");
  empty.hidden = items.length > 0;
  if (!items.length) {
    setText(
      empty,
      state.items.length
        ? `No brief was written ${label}. A wider window in the masthead shows older ones.`
        : `No briefs yet. BRIEF writes one when a candidate scores ${figure(ctx.threshold())} or more and sends it to Discord, ` +
            "or to the console when no webhook is set.",
    );
  }
}

/** What the brief was about, in words a screen reader can use: the ticker, or the market's question. */
function aboutOf(item, ctx) {
  if (item.kind !== "whale_cluster") return isText(item.subject) ? item.subject : "this signal";
  const list = ctx.signalList ? ctx.signalList.items : [];
  const sig = list.find((s) => s && String(s.id) === String(item.signal_id));
  return sig && isText(sig.subject_name) ? sig.subject_name : "this whale cluster";
}

function update(li, item, ctx) {
  const delivered = isText(item.delivered_at);
  li.dataset.delivered = delivered ? "yes" : "no";
  setText(li.querySelector(".brief-score b"), score(item.score));
  setText(li.querySelector(".brief-what"), [item.kind_label, item.kind === "whale_cluster" ? "" : item.subject].filter(isText).join(" · "));
  const time = li.querySelector("time");
  setText(time, etStamp(item.created_at));
  setAttr(time, "datetime", isText(item.created_at) ? item.created_at : null);
  const agoEl = li.querySelector(".brief-ago");
  agoEl.dataset.ago = item.created_at || "";
  setText(agoEl, ago(item.created_at, ctx.nowMs()));
  const lines = Array.isArray(item.lines) ? item.lines.map((line) => (typeof line === "string" ? line : "")) : [];
  setText(li.querySelector(".brief-lines"), lines.join("\n"));
  const deliveryText = li.querySelector(".delivery-text");
  setText(
    deliveryText,
    delivered
      ? `Delivered to ${isText(item.channel) ? item.channel : "its channel"} ${etStamp(item.delivered_at)}`
      : undelivered(item),
  );
  setAttr(deliveryText, "title", !delivered && isText(item.delivery_error) ? `recorded error: ${item.delivery_error}` : null);
  const button = li.querySelector("button.open-signal");
  if (isNum(item.signal_id)) {
    button.dataset.signal = String(item.signal_id);
    setAttr(button, "aria-label", `Full reasoning for the brief on ${aboutOf(item, ctx)}, ${etStamp(item.created_at)}`);
    button.hidden = false;
  } else {
    button.hidden = true;
  }
}
