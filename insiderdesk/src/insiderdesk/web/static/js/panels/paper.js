// 08 Paper ledger: what a fixed stake on every brief would have done. The summary is shown as
// /api/paper gives it; nothing is recomputed here. Paper only, never a record of real trades.

import { byId, fill, h, reconcile, setAttr, setText } from "../dom.js";
import { DASH, etCell, etStamp, int, isNum, isText, outcomePrice, pctSigned, price, usd, usdSigned } from "../format.js";

const STATUS = {
  pending: "Pending",
  open: "Open",
  closed: "Closed",
  skipped: "Skipped",
};

export function render(data, ctx) {
  const stake = isNum(data.stake_usd) ? data.stake_usd : 0;
  const hold = isNum(data.hold_days) ? data.hold_days : null;
  const bench = isText(data.benchmark) ? data.benchmark : "SPY";
  const off = stake <= 0;
  const exit = hold === 0 ? "are held with no end date" : hold ? `exit at the first close ${int(hold)} calendar days later` : "exit after a fixed holding period";
  setText(
    byId("paper-rules"),
    `Paper only: a fixed ${off ? "stake" : usd(stake)} on every brief. Stocks enter at the first close after the alert and ${exit}; ` +
      `prediction markets enter at the best ask and settle at payout. ${bench} uses the same closes. No fees or slippage. ` +
      "Not a track record of real trades.",
  );
  const notice = byId("paper-off");
  notice.hidden = !off;
  if (off) {
    fill(
      notice,
      h("p", null, h("strong", null, "The paper ledger is off."), " PAPER_STAKE_USD is 0, so no paper position is opened for a brief."),
      h("p", null, "Set PAPER_STAKE_USD to a dollar amount (for example 100) to follow what a fixed stake on every brief would have done."),
    );
  }
  const summary = data.summary && typeof data.summary === "object" ? data.summary : {};
  const positions = Array.isArray(data.positions) ? data.positions : [];
  const tiles = byId("paper-tiles");
  tiles.hidden = off && positions.length === 0;
  renderTiles(tiles, summary, bench);
  renderPositions(positions, ctx);
  const empty = byId("paper-empty");
  empty.hidden = positions.length > 0;
  if (!positions.length) {
    setText(empty, off ? "No positions: the ledger is off." : "No positions yet. A paper position opens with each brief.");
  }
  byId("paper-scroll").hidden = off && positions.length === 0;
  renderFoot(summary, data.ledger);
}

function tile(label, value, sub, title) {
  return h(
    "div",
    { class: "tile", title: title || null },
    h("dt", null, label),
    h("dd", { class: "tile-v" }, value),
    sub ? h("dd", { class: "tile-sub" }, sub) : null,
  );
}

function renderTiles(tiles, s, bench) {
  const counts = ["pending", "open", "closed", "skipped"].map((k) => `${int(s[k])} ${k}`).join(" · ");
  const b = s.benchmark && typeof s.benchmark === "object" ? s.benchmark : null;
  const priced = isNum(s.priced) ? s.priced : 0;
  const out = [
    tile("Positions", int(s.positions), counts),
    tile("Staked", usd(s.staked_usd), `on ${int(priced)} priced ${priced === 1 ? "position" : "positions"}`),
    tile("Worth now", usd(s.value_usd), `profit or loss ${usdSigned(s.pnl_usd)}`),
    tile("Return on staked", pctSigned(s.return_pct), priced ? `${int(s.winners)} of ${int(priced)} up, ${int(s.losers)} down` : "nothing priced yet"),
  ];
  if (b && isNum(b.positions) && b.positions > 0) {
    out.push(
      tile(
        `Against ${b.symbol || bench}`,
        usdSigned(b.excess_pnl_usd),
        `stocks ${usdSigned(b.pnl_usd)} vs ${b.symbol || bench} ${usdSigned(b.benchmark_pnl_usd)} on ${usd(b.staked_usd)}`,
        `Over the ${int(b.positions)} stock positions with prices: the same stakes in ${b.symbol || bench} would have made ${usdSigned(b.benchmark_pnl_usd)}.`,
      ),
    );
  } else {
    out.push(tile(`Against ${bench}`, DASH, "no priced stock position yet"));
  }
  fill(tiles, out);
}

function renderPositions(positions, ctx) {
  const today = ctx.today();
  reconcile(
    byId("paper-body"),
    positions,
    (p) => p.id,
    (p) => {
      const tr = h(
        "tr",
        null,
        h("td", { class: "c-when", "data-label": "Alerted" }, h("time"), h("span", { class: "t-date" })),
        h("th", { scope: "row", class: "c-pos", "data-label": "Position" }, h("span", { class: "pos-label" }), h("span", { class: "pos-sub" })),
        h("td", { class: "c-status", "data-label": "Status" }, h("span", { class: "pstatus" }), h("span", { class: "pstatus-note" })),
        h("td", { class: "num", "data-label": "Entry" }, h("span", { class: "px" }), h("span", { class: "px-when" })),
        h("td", { class: "num", "data-label": "Last or exit" }, h("span", { class: "px" }), h("span", { class: "px-when" })),
        h("td", { class: "num c-ret", "data-label": "Return" }),
        h("td", { class: "num c-ret", "data-label": "SPY" }),
        h("td", { class: "num c-ret", "data-label": "Difference" }),
      );
      update(tr, p, today);
      return tr;
    },
    (tr, p) => update(tr, p, today),
  );
}

function update(tr, p, today) {
  const cells = tr.children;
  tr.dataset.status = p.status;
  const time = cells[0].firstChild;
  const [clock, date] = etCell(p.alerted_at, today);
  setText(time, clock);
  setText(cells[0].lastChild, date);
  setAttr(time, "datetime", isText(p.alerted_at) ? p.alerted_at : null);
  setAttr(cells[0], "title", `alerted ${etStamp(p.alerted_at, { seconds: true })}`);
  setText(cells[1].firstChild, isText(p.label) ? p.label : isText(p.instrument) ? p.instrument : DASH);
  const venue = p.venue === "polymarket" ? "prediction market" : p.venue === "equity" ? "stock" : p.venue;
  setText(cells[1].lastChild, [venue, isNum(p.score) ? `score ${Math.round(p.score)}` : "", isNum(p.stake_usd) ? `${usd(p.stake_usd)} stake` : ""].filter(isText).join(" · "));
  const status = cells[2].firstChild;
  status.className = `pstatus s-${p.status in STATUS ? p.status : "unknown"}`;
  setText(status, STATUS[p.status] || DASH);
  let note = "";
  if (p.status === "skipped") note = isText(p.note) ? p.note : "no reason recorded";
  else if (p.status === "pending") note = "waiting for the first close after the alert";
  setText(cells[2].lastChild, note);
  const px = p.venue === "polymarket" ? outcomePrice : price;
  const exited = isNum(p.exit_price);
  const day = (value) => {
    const [clock, date] = etCell(value, today);
    return date || clock;
  };
  const lastAt = exited ? p.exit_at : p.last_at;
  setText(cells[3].firstChild, px(p.entry_price));
  setText(cells[3].lastChild, isText(p.entry_at) ? day(p.entry_at) : "");
  setAttr(cells[3], "title", isText(p.entry_at) ? `entry priced ${etStamp(p.entry_at)}` : null);
  setText(cells[4].firstChild, px(exited ? p.exit_price : p.last_price));
  setText(cells[4].lastChild, isText(lastAt) ? `${exited ? "exit " : ""}${day(lastAt)}` : "");
  setAttr(cells[4], "title", isText(lastAt) ? `${exited ? "exit" : "last"} priced ${etStamp(lastAt)}` : null);
  setText(cells[5], pctSigned(p.return_pct));
  setText(cells[6], pctSigned(p.benchmark_return_pct));
  setAttr(cells[6], "title", p.venue === "polymarket" ? "a prediction market has no SPY twin" : null);
  setText(cells[7], pctSigned(p.excess_return_pct));
}

function renderFoot(summary, ledger) {
  const parts = [];
  const venues = summary.by_venue && typeof summary.by_venue === "object" ? Object.entries(summary.by_venue) : [];
  if (venues.length) {
    const named = venues.map(([venue, v]) => {
      const name = venue === "polymarket" ? "Prediction markets" : venue === "equity" ? "Stocks" : venue;
      return `${name}: ${usdSigned(v.pnl_usd)} on ${usd(v.staked_usd)} (${int(v.positions)} priced)`;
    });
    parts.push(`${named.join("; ")}.`);
  }
  if (ledger && typeof ledger === "object") {
    if (isText(ledger.error)) parts.push(`The last price check failed: ${ledger.error}.`);
    else if (isText(ledger.last_run_at)) parts.push(`Prices last checked ${etStamp(ledger.last_run_at)}.`);
  } else {
    parts.push("No engine is attached, so prices are as last recorded.");
  }
  const foot = byId("paper-foot");
  setText(foot, parts.join(" "));
  foot.classList.toggle("is-attn", Boolean(ledger && isText(ledger.error)));
}

export function failed(message) {
  const empty = byId("paper-empty");
  setText(empty, `The paper ledger could not be loaded: ${message}`);
  empty.hidden = false;
}
