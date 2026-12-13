// 03 Tape: every record the bots scanned in the chosen window, newest first, kept and killed, with
// the verdict and the kill reason in words. Source is filtered by the API (so history rows come
// along); the window, verdict and text are filtered here. Fifty rows at a time, so the keyboard
// does not have to walk through hundreds of record links. Rows that arrive while the page is open
// are marked for a few seconds.

import { byId, fill, h, markNew, reconcile, recordLink, safeHref, setAttr, setText } from "../dom.js";
import { DASH, etCell, etStamp, int, isNum, isText, outcomePrice, parseTs, shortAddress, usd } from "../format.js";
import { SOURCE_NAMES } from "./funnel.js";

const VERDICTS = {
  kept: "Kept",
  killed: "Killed",
  unparsed: "Unreadable",
  error: "Error",
};
const ERROR_REASON = "Fetch or parse failed; it will be tried again";
const LIMIT = 500;
const PAGE = 50;

const state = {
  items: [],
  verdict: "",
  query: "",
  source: "",
  rows: PAGE,
  seen: new Set(),
  primed: false,
  ctx: null,
};

export function init(ctx) {
  state.ctx = ctx;
  byId("tape-source").addEventListener("change", (event) => {
    state.source = event.target.value;
    state.primed = false;
    state.rows = PAGE;
    paint(new Set());
    ctx.reloadTape(state.source);
  });
  for (const input of document.querySelectorAll('input[name="tape-verdict"]')) {
    input.addEventListener("change", () => {
      if (!input.checked) return;
      state.verdict = input.value;
      state.rows = PAGE;
      paint(new Set());
    });
  }
  let timer = 0;
  byId("tape-q").addEventListener("input", (event) => {
    window.clearTimeout(timer);
    timer = window.setTimeout(() => {
      state.query = event.target.value.trim().toLowerCase();
      state.rows = PAGE;
      paint(new Set());
    }, 120);
  });
  byId("tape-more").addEventListener("click", () => {
    state.rows += PAGE;
    paint(new Set());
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

function inWindow(item, since) {
  if (!since) return true;
  const at = parseTs(item.at);
  return at !== null && at >= since;
}

function matches(item) {
  if (state.source && item.source !== state.source) return false;
  if (state.verdict === "kept" && item.disposition !== "kept") return false;
  if (state.verdict === "killed" && item.disposition !== "killed") return false;
  if (state.verdict === "unreadable" && item.disposition !== "unparsed" && item.disposition !== "error") return false;
  if (!state.query) return true;
  const hay = [item.actor, item.subject, item.subject_name, item.reason_label, item.reason, item.source_label, item.form_type, item.outcome]
    .filter(isText)
    .join(" ")
    .toLowerCase();
  return hay.includes(state.query);
}

function paint(fresh) {
  const ctx = state.ctx;
  if (!ctx) return;
  const today = ctx.today();
  const win = ctx.window();
  const since = win ? win.since : null;
  const windowed = state.items.filter((item) => inWindow(item, since));
  const matching = windowed.filter(matches);
  const shown = matching.slice(0, state.rows);
  const body = byId("tape-body");
  const created = reconcile(
    body,
    shown,
    (item) => item.id,
    (item) => {
      const tr = h(
        "tr",
        null,
        h("td", { class: "c-seen", "data-label": "Seen" }, h("time"), h("span", { class: "t-date" })),
        h("td", { class: "c-src", "data-label": "Source" }, h("span", { class: "src-name" }), h("span", { class: "src-form" })),
        h("th", { scope: "row", class: "c-who", "data-label": "Who" }, h("span", { class: "who" }), h("span", { class: "who-extra" })),
        h("td", { class: "c-what", "data-label": "What" }, h("span", { class: "what-main" }), h("span", { class: "what-sub" })),
        h("td", { class: "c-verdict", "data-label": "Verdict" }, h("span", { class: "verdict" })),
        h("td", { class: "c-reason", "data-label": "Reason" }),
        h("td", { class: "c-link", "data-label": "Record" }),
      );
      update(tr, item, today);
      return tr;
    },
    (tr, item) => update(tr, item, today),
  );
  markNew(new Set([...created].filter((tr) => fresh.has(tr.dataset.key))));

  const more = byId("tape-more");
  const left = matching.length - shown.length;
  more.parentElement.hidden = left <= 0;
  setText(more, left > 0 ? `Show ${int(Math.min(PAGE, left))} more (${int(left)} not shown yet)` : "");

  const label = win ? win.label : "in this window";
  setText(byId("tape-meta"), `every record scanned ${label}, newest first`);
  const loaded = state.items.length;
  const filtered = state.source || state.verdict || state.query;
  let count;
  if (!loaded) count = "no records";
  else if (filtered) count = `${int(matching.length)} of ${int(windowed.length)} in this window`;
  else count = `${int(windowed.length)} in this window`;
  if (loaded >= LIMIT) count += ` · newest ${int(LIMIT)} loaded`;
  setText(byId("tape-count"), count);

  const empty = byId("tape-empty");
  if (shown.length) {
    empty.hidden = true;
  } else if (windowed.length && filtered) {
    const clear = h("button", { type: "button", class: "linkish" }, "Clear the filters");
    clear.addEventListener("click", clearFilters);
    fill(empty, "No record in this window matches these filters. ", clear);
    empty.hidden = false;
  } else {
    const where = state.source ? `${SOURCE_NAMES[state.source] || state.source} ` : "";
    fill(empty, emptyText(where, loaded > 0, label, ctx));
    empty.hidden = false;
  }
}

function emptyText(where, anyLoaded, label, ctx) {
  if (anyLoaded) return `No ${where}record was scanned ${label}. A wider window in the masthead shows older rows.`;
  const attached = ctx.overview && ctx.overview.engine_attached === true;
  return attached
    ? `No ${where}records scanned yet. Rows appear here the moment a bot reads one.`
    : `No ${where}records in this database yet. Rows appear once the desk runs (insiderdesk run) and reads its first record.`;
}

function clearFilters() {
  state.verdict = "";
  state.query = "";
  state.source = "";
  state.rows = PAGE;
  state.primed = false;
  byId("tape-q").value = "";
  byId("tape-source").value = "";
  for (const input of document.querySelectorAll('input[name="tape-verdict"]')) input.checked = input.value === "";
  paint(new Set());
  state.ctx.reloadTape("");
  byId("tape-source").focus();
}

/** The form under the source name, only when it adds something to that name. */
function formNote(item) {
  if (item.source === "polymarket") return "fill";
  const form = isText(item.form_type) ? item.form_type.trim() : "";
  const name = String(SOURCE_NAMES[item.source] || item.source_label || "").toUpperCase();
  if (!form || name.endsWith(form.toUpperCase())) return "";
  if (/\/A$/i.test(form)) return "amendment";
  if (/^PTR-paper$/i.test(form)) return "paper";
  return form;
}

function update(tr, item, today) {
  const cells = tr.children;
  tr.classList.toggle("is-history", item.is_backfill === true);
  tr.dataset.verdict = item.disposition;

  const time = cells[0].firstChild;
  const [clock, date] = etCell(item.at, today);
  setText(time, clock);
  setText(cells[0].lastChild, date);
  setAttr(time, "datetime", isText(item.at) ? item.at : null);
  const seenTitle = `seen ${etStamp(item.at, { seconds: true })}` + (item.published_at ? `, published ${etStamp(item.published_at, { seconds: true })}` : "");
  setAttr(cells[0], "title", seenTitle);

  setText(cells[1].firstChild, SOURCE_NAMES[item.source] || item.source_label || item.source);
  setText(cells[1].lastChild, formNote(item));

  const who = cells[2].firstChild;
  setText(who, isText(item.actor) ? shortAddress(item.actor) : DASH);
  setAttr(cells[2], "title", isText(item.actor) ? item.actor : null);
  const extra = [];
  if (isNum(item.actor_rank)) extra.push(`#${int(item.actor_rank)}`);
  if (item.is_backfill === true) extra.push("history");
  setText(cells[2].lastChild, extra.join(" · "));
  cells[2].lastChild.classList.toggle("is-history-tag", item.is_backfill === true);

  const [main, sub] = what(item);
  setText(cells[3].firstChild, main);
  setText(cells[3].lastChild, sub);
  setAttr(cells[3], "title", [main, sub].filter((v) => isText(v) && v !== DASH).join(" · ") || null);

  const verdict = cells[4].firstChild;
  verdict.className = `verdict v-${item.disposition in VERDICTS ? item.disposition : "unknown"}`;
  setText(verdict, VERDICTS[item.disposition] || DASH);

  setText(cells[5], reason(item));
  cells[5].classList.toggle("muted", item.disposition === "kept");

  const href = safeHref(item.url);
  if (cells[6].dataset.href !== (href || "")) {
    cells[6].dataset.href = href || "";
    const about = `${SOURCE_NAMES[item.source] || "record"} ${isText(item.actor) ? item.actor : ""}`.trim();
    fill(cells[6], href ? recordLink(href, about) : h("span", { class: "muted", title: "no official link for this record" }, DASH));
  }
}

function what(item) {
  if (item.source === "polymarket") {
    const side = [item.form_type, item.outcome].filter(isText).join(" ");
    const size = isNum(item.usd) ? `${usd(item.usd)}${isNum(item.price) ? ` at ${outcomePrice(item.price)}` : ""}` : "";
    return [[side, size].filter(Boolean).join(" · ") || DASH, text(item.subject_name, text(item.subject, ""))];
  }
  const rows = isNum(item.rows) ? item.rows : null;
  const rowNote = rows !== null && (rows > 1 || !isText(item.subject)) ? `${int(rows)} ${rows === 1 ? "row" : "rows"}, ${int(item.kept_rows)} kept` : "";
  if (isText(item.subject)) return [item.subject, [text(item.subject_name, ""), rowNote].filter(Boolean).join(" · ")];
  return [item.source === "form4" ? "Form 4" : "Transaction report", rowNote];
}

function reason(item) {
  if (isText(item.reason_label)) return item.reason_label;
  if (item.disposition === "error") return ERROR_REASON;
  if (item.disposition === "kept") return DASH;
  return isText(item.reason) ? item.reason : DASH;
}

function text(value, fallback) {
  return isText(value) ? value : fallback;
}
