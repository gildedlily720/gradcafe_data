// 09 Whale list: the wallets WHALE TRACKER follows, in board order, with when the list was built.

import { byId, h, reconcile, setAttr, setText } from "../dom.js";
import { DASH, ago, duration, etStamp, int, isNum, isText, shortAddress, usd } from "../format.js";

const PERIODS = { all: "all-time", month: "past month", week: "past week", day: "past day" };

/** The rule the list is built by, from the desk's configuration (shown with the overview). */
export function renderRule(overview) {
  const c = overview.config || {};
  if (!isNum(c.whale_top_n)) {
    setText(byId("whale-rule"), "");
    return;
  }
  const period = PERIODS[c.whale_leaderboard_period] || c.whale_leaderboard_period || "all-time";
  const active = isNum(c.whale_active_days) && c.whale_active_days > 0 ? ` that traded in the last ${int(c.whale_active_days)} days` : "";
  const ratio = isNum(c.whale_min_profit_ratio) && c.whale_min_profit_ratio > 0 ? ` and earned at least $${c.whale_min_profit_ratio.toFixed(2)} of profit per share traded` : "";
  const cluster =
    isNum(c.whale_min_wallets) && isNum(c.whale_window_seconds)
      ? ` A cluster is ${int(c.whale_min_wallets)} or more of them buying the same outcome within ${duration(c.whale_window_seconds)}` +
        (isNum(c.whale_min_trade_usd) ? `, each with at least ${usd(c.whale_min_trade_usd)} of net buying.` : ".")
      : "";
  setText(byId("whale-rule"), `The top ${int(c.whale_top_n)} wallets on Polymarket's ${period} profit board${active}${ratio}.${cluster}`);
}

export function render(data, ctx) {
  const tracked = Array.isArray(data.tracked) ? data.tracked : [];
  const updated = isText(data.updated_at) ? data.updated_at : null;
  const meta = byId("whales-meta");
  if (updated) {
    setText(meta, `${int(tracked.length)} wallets · list built ${etStamp(updated)} (${ago(updated, ctx.nowMs())})`);
    setAttr(meta, "title", etStamp(updated, { seconds: true }));
  } else {
    setText(meta, "the wallets WHALE TRACKER follows");
    setAttr(meta, "title", null);
  }
  reconcile(
    byId("whale-body"),
    tracked,
    (w) => w.address || w.rank,
    (w) => {
      const tr = h(
        "tr",
        null,
        h("td", { class: "num c-rank", "data-label": "Rank" }),
        h("th", { scope: "row", class: "c-wallet", "data-label": "Wallet" }, h("span", { class: "w-name" }), h("span", { class: "w-addr" })),
        h("td", { class: "num", "data-label": "Profit" }),
        h("td", { class: "num", "data-label": "Volume" }),
      );
      update(tr, w);
      return tr;
    },
    update,
  );
  const empty = byId("whales-empty");
  empty.hidden = tracked.length > 0;
  if (!tracked.length) {
    setText(
      empty,
      "No wallets tracked yet. WHALE TRACKER builds the list from the Polymarket profit board when it first runs.",
    );
  }
}

function update(tr, w) {
  const cells = tr.children;
  setText(cells[0], isNum(w.rank) ? int(w.rank) : DASH);
  const named = isText(w.name);
  setText(cells[1].firstChild, named ? w.name : shortAddress(w.address));
  setText(cells[1].lastChild, named ? shortAddress(w.address) : "");
  setAttr(cells[1], "title", isText(w.address) ? w.address : null);
  setText(cells[2], usd(w.pnl));
  setText(cells[3], usd(w.volume));
}

export function failed(message) {
  const empty = byId("whales-empty");
  setText(empty, `The whale list could not be loaded: ${message}`);
  empty.hidden = false;
}
