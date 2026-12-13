// 10 How scoring works: the rubric in effect, from /api/rubric, in plain words. Collapsed by
// default. The descriptions follow the comments in the packaged scoring.yaml; any rule this page
// has no words for is still listed, under its own name, with its value.

import { byId, fill, h, setText } from "../dom.js";
import { DASH, figure, humanize, int, interval, isNum, isText, outcomePrice, points, score, usd } from "../format.js";

const KINDS = [
  ["insider_buy", "Insider buy", "FORM 4 WATCH"],
  ["congress_trade", "Congress trade", "CONGRESS RADAR"],
  ["whale_cluster", "Whale cluster", "WHALE TRACKER"],
];
const ROLES = {
  ceo: "buyer is the CEO",
  cfo: "buyer is the CFO",
  chair: "buyer is the chair",
  president: "buyer is the president",
  coo: "buyer is the COO",
  officer: "buyer is another named officer",
  director: "buyer is a director",
  ten_percent_owner: "buyer owns 10% or more",
  other: "anyone else",
};
const SIMPLE = {
  insider_buy: {
    base: ["Base", "an open-market cash purchase (code P) that survived the filters"],
    timely: ["Filed on time", "within the 2 business days the law allows"],
    late: ["Filed late", "after the 2 business days"],
    congress_overlap: ["Congress overlap", "a member of Congress disclosed buying the same ticker"],
    congress_committee_overlap: ["Committee overlap", "and that member sits on a committee covering the issuer's sector"],
  },
  congress_trade: {
    leadership: ["Leadership", "the member is Speaker, a floor leader or a whip"],
    late: ["Disclosed late", "after the 45-day limit"],
    option: ["Option", "a call option bought: a leveraged bet on a rise (not a put, and not an option sold)"],
    insider_overlap: ["Insider overlap", "an insider at the issuer made an open-market purchase within 30 days that FORM 4 WATCH kept (buy side only: a purchase, or a put sold)"],
  },
  whale_cluster: {
    base: ["Base", "enough tracked wallets bought the same outcome inside the window"],
  },
};
const PENALTIES = {
  entity_owner: "the buyer is a fund or a company, not a person",
  footnote_caution: "footnotes hint at an offering, placement or plan",
  penny_stock: "paid under $1.00 a share",
  fund_or_shell: "the issuer is a closed-end fund or a blank-check company",
};
const KILL_GROUPS = [
  ["f4_", "Form 4"],
  ["ptr_", "House and Senate reports"],
  ["pm_", "Polymarket fills"],
  ["", "CONVERGENCE"],
];

export function render(data) {
  const threshold = isNum(data.threshold) ? score(data.threshold) : null;
  setText(byId("rubric-meta"), [isText(data.version) ? `version ${data.version}` : "", threshold !== null ? `threshold ${threshold}` : ""].filter(Boolean).join(" · "));
  const cool = isNum(data.alert_cooldown_hours) ? int(data.alert_cooldown_hours) : null;
  const gain = isNum(data.realert_min_gain) ? int(data.realert_min_gain) : null;
  const intro = [
    "Every candidate that survives a bot's filters is scored by adding up the points of each rule that applies. ",
    `The total is kept between 0 and 100; anything under ${threshold ?? "the threshold"} dies and is never briefed. `,
    cool !== null ? `One brief per subject: inside a ${cool}-hour cool-down, another signal on the same ticker or market is briefed only if it scores ` : "",
    cool !== null && gain !== null ? `at least ${gain} points higher than the brief already sent. ` : "",
    "In a tiered rule only the highest tier reached counts. ",
    "The weights are a judgement about which combinations of public evidence deserve a look, not a prediction or advice.",
  ].join("");
  fill(
    byId("rubric-body"),
    h("p", { class: "rubric-intro" }, intro),
    h("div", { class: "rubric-kinds" }, KINDS.filter(([key]) => data[key] && typeof data[key] === "object").map(([key, label, bot]) => kindTable(key, label, bot, data[key]))),
    killReasons(data.kill_reasons),
  );
}

function kindTable(key, label, bot, rules) {
  const rows = [];
  const add = (rule, when, value) => rows.push([rule, when, value]);
  for (const [name, value] of Object.entries(rules)) describe(key, name, value, add);
  return h(
    "section",
    { class: "rubric-kind" },
    h("h3", null, label, h("span", { class: "rubric-bot" }, bot)),
    h(
      "table",
      { class: "grid mini rubric-table" },
      h("caption", { class: "vh" }, `${label} rules and their points`),
      h("thead", null, h("tr", null, h("th", { scope: "col" }, "Rule"), h("th", { scope: "col" }, "When"), h("th", { scope: "col", class: "num" }, "Points"))),
      h(
        "tbody",
        null,
        rows.map(([rule, when, value]) =>
          h(
            "tr",
            null,
            h("th", { scope: "row" }, rule),
            h("td", null, when),
            h("td", { class: `num ${isNum(value) && value < 0 ? "is-neg" : ""}` }, isNum(value) ? points(value) : value),
          ),
        ),
      ),
    ),
  );
}

function tiers(list, add, rule, when) {
  for (const tier of Array.isArray(list) ? list : []) {
    if (tier && isNum(tier.points)) add(rule, when(tier), tier.points);
  }
}

function describe(kind, name, value, add) {
  const simple = SIMPLE[kind] && SIMPLE[kind][name];
  if (simple && isNum(value)) return add(simple[0], simple[1], value);
  if (kind === "insider_buy") {
    if (name === "size") return tiers(value, add, "Size", (t) => `paid at least ${usd(t.min)}`);
    if (name === "role") return Object.entries(value || {}).forEach(([role, pts]) => add("Role", ROLES[role] || humanize(role), pts));
    if (name === "cluster") return tiers(value, add, "Cluster", (t) => `${int(t.min)} or more insiders buying in the cluster window`);
    if (name === "cluster_min_usd") return add("Cluster", `a co-buyer counts from ${usd(value)}`, "—");
    if (name === "conviction" && value && typeof value === "object") {
      if (isNum(value.new_position)) add("Conviction", "a new position", value.new_position);
      return tiers(value.tiers, add, "Conviction", (t) => `the holding grew by at least ${int(t.min)}%`);
    }
    if (name === "penalties") return Object.entries(value || {}).forEach(([p, pts]) => add("Penalty", PENALTIES[p] || humanize(p), pts));
  }
  if (kind === "congress_trade") {
    if (name === "base" && value && typeof value === "object") {
      return Object.entries(value).forEach(([dir, pts]) => add("Base", dir === "buy" ? "a purchase" : dir === "sell" ? "a sale" : humanize(dir), pts));
    }
    if (name === "amount") return tiers(value, add, "Amount", (t) => `the disclosed range starts at ${usd(t.min)} or more`);
    if (name === "committee" && value && typeof value === "object") {
      const words = {
        specific: "sits on a committee whose jurisdiction covers the issuer's sector",
        broad: "sits only on an economy-wide committee",
        chair_or_ranking: "chairs that committee or is its ranking member (on top of a specific match)",
      };
      return Object.entries(value).forEach(([k, pts]) => add("Committee", words[k] || humanize(k), pts));
    }
    if (name === "cluster") return tiers(value, add, "Cluster", (t) => `${int(t.min)} or more members trading the ticker the same way`);
    if (name === "freshness") return tiers(value, add, "Freshness", (t) => `disclosed within ${int(t.max)} days of the trade`);
    if (name === "owner" && value && typeof value === "object") {
      const words = { self: "owned by the member", joint: "owned jointly", spouse: "owned by a spouse", child: "owned by a child" };
      return Object.entries(value).forEach(([k, pts]) => add("Owner", words[k] || humanize(k), pts));
    }
  }
  if (kind === "whale_cluster") {
    if (name === "wallets") return tiers(value, add, "Wallets", (t) => `${int(t.min)} or more tracked wallets`);
    if (name === "size") return tiers(value, add, "Size", (t) => `combined buying of at least ${usd(t.min)}`);
    if (name === "rank" && value && typeof value === "object") {
      const words = { one_top10: "one wallet among the 10 most profitable tracked", two_top10: "two or more among the 10 most profitable" };
      return Object.entries(value).forEach(([k, pts]) => add("Wallet rank", words[k] || humanize(k), pts));
    }
    if (name === "price_room" && value && typeof value === "object") return priceRoom(value, add);
    if (name === "tight" && value && isNum(value.points)) return add("Tight timing", `the cluster formed within ${interval(value.within_seconds)}`, value.points);
    if (name === "every_wallet_meaningful" && value && isNum(value.points)) {
      return add("Every wallet meaningful", `each wallet bought at least ${usd(value.min_usd)}`, value.points);
    }
    if (name === "opposing" && value && isNum(value.per_wallet)) {
      return add("Opposing wallets", `per tracked wallet on the other side${isNum(value.floor) ? `, no lower than ${points(value.floor)} in all` : ""}`, value.per_wallet);
    }
    if (name === "thin_market" && value && isNum(value.points)) return add("Thin market", `market liquidity under ${usd(value.below_liquidity_usd)}`, value.points);
    if (name === "dissolved" && value && isNum(value.points)) return add("Dissolved", "wallets sold again: fewer net buyers left than a cluster needs", value.points);
  }
  return add(humanize(name), isNum(value) ? "" : plainValue(value), isNum(value) ? value : "—");
}

function priceRoom(value, add) {
  const v = value;
  if (v.informative && isNum(v.informative.points)) {
    add("Price room", `entry price between ${outcomePrice(v.informative.low)} and ${outcomePrice(v.informative.high)}`, v.informative.points);
  }
  if (v.near_certain && isNum(v.near_certain.points)) {
    add("Price room", `entry above ${outcomePrice(v.near_certain.above)}: a near-settled outcome`, v.near_certain.points);
  }
  if (v.long_shot && isNum(v.long_shot.points)) add("Price room", `entry below ${outcomePrice(v.long_shot.below)}: a long shot`, v.long_shot.points);
}

/** A rubric setting as text: a missing value is a dash, never "null". */
function plainValue(value) {
  if (value === null || value === undefined || value === "") return DASH;
  if (typeof value === "number") return figure(value);
  if (typeof value !== "object") return String(value);
  return Object.entries(value)
    .map(([k, v]) => `${humanize(k).toLowerCase()} ${v !== null && typeof v === "object" ? "(see scoring.yaml)" : plainValue(v)}`)
    .join("; ");
}

function killReasons(reasons) {
  const entries = reasons && typeof reasons === "object" ? Object.entries(reasons).filter(([, label]) => isText(label)) : [];
  if (!entries.length) return null;
  const used = new Set();
  const groups = KILL_GROUPS.map(([prefix, title]) => {
    const items = entries.filter(([code]) => !used.has(code) && (prefix === "" || code.startsWith(prefix)));
    items.forEach(([code]) => used.add(code));
    return [title, items];
  }).filter(([, items]) => items.length);
  return h(
    "section",
    { class: "rubric-kills" },
    h("h3", null, "Every kill reason, in words"),
    h(
      "div",
      { class: "kill-groups" },
      groups.map(([title, items]) =>
        h(
          "div",
          { class: "kill-group" },
          h("h4", null, title),
          h("dl", null, items.map(([code, label]) => h("div", null, h("dt", null, label), h("dd", null, code)))),
        ),
      ),
    ),
  );
}

