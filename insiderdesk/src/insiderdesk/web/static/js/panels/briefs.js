// 05 Briefs: the five-line messages exactly as BRIEF wrote them (monospace, line breaks kept),
// with the time, the score and how delivery went.

import { byId, fill, h, markNew, reconcile, setAttr, setText } from "../dom.js";
import { ago, etStamp, int, isNum, isText, score } from "../format.js";

const LIMIT = 200;
const state = { seen: new Set(), primed: false, ctx: null };

export function init(ctx) {
  state.ctx = ctx;
  byId("brieflist").addEventListener("click", (event) => {
    const button = event.target.closest("button.open-signal");
    if (button && button.dataset.signal) ctx.openSignal(button.dataset.signal, button);
  });
}

export function render(data, ctx) {
  state.ctx = ctx;
  const items = Array.isArray(data.items) ? data.items : [];
  const fresh = new Set();
  for (const item of items) {
    const key = String(item.id);
    if (state.primed && !state.seen.has(key)) fresh.add(key);
    state.seen.add(key);
  }
  state.primed = true;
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
  const meta = items.length
    ? `${items.length >= LIMIT ? `latest ${int(items.length)}` : int(items.length)} ${items.length === 1 ? "brief" : "briefs"}, ${int(delivered)} delivered; exactly as sent`
    : "the five-line messages, exactly as sent";
  setText(byId("briefs-meta"), meta);
  const empty = byId("briefs-empty");
  empty.hidden = items.length > 0;
  if (!items.length) {
    setText(
      empty,
      `No briefs yet. BRIEF writes one when a candidate scores ${int(ctx.threshold())} or more and sends it to Discord, ` +
        "or to the console when no webhook is set.",
    );
  }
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
  const tries = isNum(item.attempts) ? `${int(item.attempts)} ${item.attempts === 1 ? "attempt" : "attempts"}` : "";
  const text = delivered
    ? `Delivered to ${isText(item.channel) ? item.channel : "its channel"} ${etStamp(item.delivered_at)}`
    : `Not delivered${tries ? ` after ${tries}` : ""}: ${isText(item.delivery_error) ? item.delivery_error : "no error recorded"}`;
  setText(li.querySelector(".delivery-text"), text);
  const button = li.querySelector("button.open-signal");
  if (isNum(item.signal_id)) {
    button.dataset.signal = String(item.signal_id);
    setAttr(button, "aria-label", `Full reasoning for the brief on ${isText(item.subject) ? item.subject : "this signal"}`);
    button.hidden = false;
  } else {
    button.hidden = true;
  }
}

export function failed(message) {
  const empty = byId("briefs-empty");
  fill(empty, `The briefs could not be loaded: ${message}`);
  empty.hidden = false;
}
