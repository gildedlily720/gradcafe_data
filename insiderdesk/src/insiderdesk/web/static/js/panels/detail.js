// The signal detail view: every rubric component with its points and the scorer's own words, the
// evidence, the filing rows with each row's verdict, the brief if one was sent and the official
// link. A native modal dialog: Enter on a row opens it, Escape closes it, focus goes back to the
// row. The address carries #signal-<id> so the view survives a reload.

import { ApiError, getView, paths } from "../api.js";
import { byId, fill, h, keepScroll, recordLink, setText } from "../dom.js";
import {
  DASH,
  duration,
  etStamp,
  eventDate,
  humanize,
  int,
  isNum,
  isText,
  outcomePrice,
  points,
  price,
  range,
  score,
  shortAddress,
  usd,
} from "../format.js";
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
const TX_HASH = /^0x[0-9a-fA-F]{64}$/;

const state = { id: null, raw: null, opener: null, ctx: null, ticket: 0 };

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
  setText(byId("detail-kicker"), `Signal ${state.id}`);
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

async function load(first) {
  const id = state.id;
  const ticket = ++state.ticket;
  try {
    const { data, raw } = await getView(paths.signal(id));
    if (ticket !== state.ticket || id !== state.id || raw === state.raw) return;
    state.raw = raw;
    keepScroll([byId("detail-body")], () => paint(data));
  } catch (err) {
    if (ticket !== state.ticket || id !== state.id) return;
    // While the desk is briefly unreachable an open detail keeps what it shows; the page says so.
    if (first || (err instanceof ApiError && err.status >= 400)) failedToLoad(err, id);
  }
}

function failedToLoad(err, id) {
  state.raw = null;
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
  const kicker = [sig.kind_label, `signal ${sig.id}`, sig.is_backfill === true ? "history" : ""].filter(isText);
  setText(byId("detail-kicker"), kicker.join(" · "));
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
