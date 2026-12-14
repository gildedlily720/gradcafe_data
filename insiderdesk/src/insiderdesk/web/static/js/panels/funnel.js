// 01 The funnel: records scanned -> killed as noise -> kept -> candidates scored -> passed the
// threshold -> briefs written (and what became of them), for the chosen window, every number as
// /api/overview gives it. The one count the overview lacks, candidates that could not be scored or
// briefed (score_error), is
// taken from the signals list, with the same window rule. History (older records kept as context,
// and the candidates made from it) is left out of every count and said apart, for the same window.

import { byId, fill, h, jumpLink, reconcile, setText } from "../dom.js";
import { etStamp, figure, int, isNum, pct, plural, share } from "../format.js";
import { inWindow } from "./signals.js";

export const SOURCE_NAMES = {
  form4: "SEC Form 4",
  house_ptr: "House PTR",
  senate_ptr: "Senate PTR",
  polymarket: "Polymarket",
};
const SOURCE_UNITS = { form4: "filings", house_ptr: "reports", senate_ptr: "reports", polymarket: "fills" };

const n = (v) => (isNum(v) ? v : 0);
const SIGNALS_LIMIT = 500;
const SOURCE_REASONS_LISTED = 6;

/** Candidates in the window that were killed because they could not be scored or briefed, from the
 * signals list; null until that list has loaded. `partial` when the list may not hold every signal. */
function scoreErrors(list, since) {
  if (!list) return null;
  const errors = list.items.filter(
    (s) => s && s.is_backfill !== true && s.status === "killed" && s.kill_reason === "score_error" && inWindow(s, since),
  );
  return { n: errors.length, partial: list.items.length >= SIGNALS_LIMIT };
}

/** The numbers the funnel shows: /api/overview, plus the score_error count. The history of the
 * window is counted apart: its records and candidates are in no other figure. */
export function stages(overview, signalList, since) {
  const f = overview.funnel || {};
  const sig = f.signals || {};
  const alerts = f.alerts || {};
  const hist = overview.window_history || {};
  const histSig = hist.signals || {};
  const errors = scoreErrors(signalList, since);
  const unscorable = errors ? errors.n : 0;
  return {
    historyRecords: n(hist.records),
    historyCandidates: n(histSig.total),
    historyNotScored: n(histSig.new),
    scanned: n(f.scanned),
    killed: n(f.killed),
    noisePct: f.noise_killed_pct,
    kept: n(f.kept),
    unparsed: n(f.unparsed),
    errors: n(f.errors),
    candidates: n(sig.total),
    waitingToScore: n(sig.new),
    unscorable,
    unscorableKnown: errors !== null,
    unscorablePartial: Boolean(errors && errors.partial),
    scored: n(sig.total) - n(sig.new) - unscorable,
    passed: n(sig.passed) + n(sig.briefed) + n(sig.suppressed),
    briefed: n(sig.briefed),
    waitingToBrief: n(sig.passed),
    heldBack: n(sig.suppressed),
    candidatesKilled: n(sig.killed) - unscorable,
    briefs: n(alerts.total),
    delivered: n(alerts.delivered),
    waitingToSend: n(alerts.pending),
    givenUp: n(alerts.given_up),
    withdrawn: n(alerts.withdrawn),
  };
}

export function render(overview, ctx) {
  const win = ctx.window();
  const s = stages(overview, ctx.signalList, win ? win.since : null);
  const w = overview.window || {};
  const since = w.since ? `, from ${etStamp(w.since)}` : "";
  setText(byId("funnel-meta"), `${w.label || "this window"}${since}`);

  setText(byId("st-scanned"), int(s.scanned));
  setText(byId("st-scanned-sub"), s.scanned ? "every record the bots read" : "nothing scanned in this window");
  setText(byId("st-killed"), int(s.killed));
  setText(byId("st-killed-pct"), isNum(s.noisePct) ? pct(s.noisePct) : "");
  setText(byId("st-killed-sub"), s.scanned ? "as noise, share of all scanned" : "as noise");
  setText(byId("st-kept"), int(s.kept));
  const unreadable = [];
  if (s.unparsed) unreadable.push(`${int(s.unparsed)} unreadable`);
  if (s.errors) unreadable.push(`${int(s.errors)} ${s.errors === 1 ? "error" : "errors"}`);
  setText(byId("st-kept-sub"), unreadable.length ? `plus ${unreadable.join(", ")}` : "survived the hard filters");
  setText(byId("st-scored"), int(s.scored));
  const scoredNotes = [];
  if (s.waitingToScore) scoredNotes.push(`${int(s.waitingToScore)} not yet scored`);
  if (s.unscorable) scoredNotes.push(`${s.unscorablePartial ? "at least " : ""}${int(s.unscorable)} could not be scored or briefed`);
  setText(
    byId("st-scored-sub"),
    s.candidates ? [`of ${int(s.candidates)} candidates`, ...scoredNotes].join(", ") : noCandidates(s),
  );
  setText(byId("st-passed"), int(s.passed));
  const passedNotes = [
    s.briefed ? `${int(s.briefed)} briefed` : "",
    s.waitingToBrief ? `${int(s.waitingToBrief)} waiting for BRIEF` : "",
    s.heldBack ? `${int(s.heldBack)} held back as a repeat` : "",
  ].filter(Boolean);
  setText(
    byId("st-passed-sub"),
    passedNotes.length ? passedNotes.join(", ") : `none scored ${figure(ctx.threshold())} or more`,
  );
  setText(byId("st-briefs"), int(s.briefs));
  // What became of the briefs not delivered: still being tried, given up, or withdrawn (taken back
  // before they went out). None of them reached a reader.
  const unsent = [
    s.waitingToSend ? `${int(s.waitingToSend)} waiting` : "",
    s.givenUp ? `${int(s.givenUp)} given up` : "",
    s.withdrawn ? `${int(s.withdrawn)} withdrawn` : "",
  ].filter(Boolean);
  setText(byId("st-briefs-sub"), s.briefs ? [`${int(s.delivered)} delivered`, ...unsent].join(", ") : "none sent");
  byId("stages").classList.toggle("is-empty", s.scanned === 0);

  segmented("records", s.scanned, "Nothing scanned yet", [
    { key: "killed", label: "Killed as noise", n: s.killed, tone: "killed" },
    { key: "kept", label: "Kept", n: s.kept, tone: "kept" },
    { key: "unparsed", label: "Unreadable", n: s.unparsed, tone: "attn" },
    { key: "errors", label: "Errors", n: s.errors, tone: "attn-alt" },
  ]);
  // An empty candidates bar beside a bot card that counts candidates says where they went.
  const noCands = s.historyCandidates > 0 ? `No candidates yet; ${int(s.historyCandidates)} from history left out` : "No candidates yet";
  segmented("cands", s.candidates, noCands, [
    { key: "killed", label: "Killed", n: s.candidatesKilled, tone: "killed" },
    { key: "unscorable", label: "Could not be scored or briefed", n: s.unscorable, tone: "attn-alt" },
    { key: "suppressed", label: "Held back as a repeat", n: s.heldBack, tone: "killed-dim" },
    { key: "new", label: "Not yet scored", n: s.waitingToScore, tone: "open" },
    { key: "passed", label: "Passed, waiting for BRIEF", n: s.waitingToBrief, tone: "kept-dim" },
    { key: "briefed", label: "Briefed", n: s.briefed, tone: "kept" },
  ]);
  setText(byId("flow-records-total"), `${int(s.scanned)} scanned`);
  setText(byId("flow-cands-total"), `${int(s.candidates)} in this window`);

  renderSources(overview.sources || [], (overview.window_history || {}).by_source || {});
  setText(byId("history-note"), historyNote(s));
}

/** The Scored stage with no candidate in the window: none yet, or only history, which no count
 * here includes and CONVERGENCE scores only for the record. */
function noCandidates(s) {
  if (!(s.historyCandidates > 0)) return "no candidates yet";
  const pending = s.historyNotScored > 0 ? ` (${int(s.historyNotScored)} not yet)` : "";
  return `no candidates yet; ${int(s.historyCandidates)} from history, scored only for the record${pending}`;
}

/** What the window loaded as history: older records, and the candidates made from them. */
function historyNote(s) {
  const records = Math.max(s.historyRecords, 0);
  const cands = Math.max(s.historyCandidates, 0);
  if (!records && !cands) return "History: no older records were loaded as context in this window.";
  const loaded = [
    records ? plural(records, "older record", "older records") : "",
    cands ? `${plural(cands, "candidate", "candidates")} from history` : "",
  ].filter(Boolean);
  const one = records + cands === 1;
  const pending = s.historyNotScored > 0 ? ` (${int(s.historyNotScored)} not yet)` : "";
  return (
    `History: ${loaded.join(" and ")} ${one ? "was" : "were"} loaded as context in this window. ` +
    `${one ? "It feeds" : "They feed"} cluster and overlap evidence, but ${one ? "it is" : "they are"} not counted above ` +
    `and ${one ? "is" : "are"} never briefed` +
    (cands ? `: CONVERGENCE scores ${cands === 1 ? "that candidate" : "those candidates"} only for the record${pending}.` : ".")
  );
}

/** A tall segmented bar (one whole split into its parts) plus its legend, the bar's text twin.
 * `empty` is what the bar says when its whole is nought. */
function segmented(name, total, empty, parts) {
  const bar = byId(`seg-${name}`);
  const legend = byId(`legend-${name}`);
  const shown = parts.filter((p) => p.n > 0);
  bar.classList.toggle("is-empty", total === 0);
  if (total === 0) {
    fill(bar, h("span", { class: "seg-empty" }, empty));
  } else {
    const width = bar.clientWidth || 600;
    fill(
      bar,
      shown.map((p) => {
        const seg = h("span", {
          class: `seg tone-${p.tone}`,
          title: `${p.label}: ${int(p.n)} of ${int(total)} (${share(p.n, total)})`,
        });
        seg.style.flexGrow = String(p.n);
        const label = int(p.n);
        if ((width * p.n) / total >= label.length * 8 + 14) seg.append(h("span", { class: "seg-label" }, label));
        return seg;
      }),
    );
  }
  fill(
    legend,
    parts.map((p) =>
      h(
        "li",
        { class: p.n > 0 ? "" : "is-zero" },
        h("span", { class: `swatch tone-${p.tone}`, "aria-hidden": "true" }),
        h("span", { class: "lg-label" }, p.label),
        " ",
        h("span", { class: "lg-n" }, int(p.n)),
        total > 0 ? h("span", { class: "lg-share" }, share(p.n, total)) : null,
      ),
    ),
  );
}

/** One row per source. `history` is each source's older records first observed in the window,
 * which the row's counts leave out. */
function renderSources(sources, history) {
  const body = byId("src-body");
  reconcile(
    body,
    sources,
    (src) => src.key,
    (src) => {
      const tr = h(
        "tr",
        null,
        h(
          "th",
          { scope: "row", class: "src-name" },
          h("span", { class: "src-label" }),
          h("span", { class: "mix", "aria-hidden": "true" }),
          h("span", { class: "src-hist" }),
        ),
        ...["scanned", "kept", "killed", "unparsed", "errors", "noise"].map((k) =>
          h("td", { class: `num c-${k}`, "data-label": k === "unparsed" ? "Unreadable" : cap(k) }),
        ),
        h("td", { class: "c-reasons", "data-label": "Top kill reasons" }),
      );
      updateSource(tr, src, history);
      return tr;
    },
    (tr, src) => updateSource(tr, src, history),
  );
}

function updateSource(tr, src, history) {
  const name = SOURCE_NAMES[src.key] || src.label || src.key;
  setText(tr.querySelector(".src-label"), name);
  const cells = tr.querySelectorAll("td");
  setText(cells[0], int(src.scanned));
  setText(cells[1], int(src.kept));
  setText(cells[2], int(src.killed));
  setText(cells[3], int(src.unparsed));
  setText(cells[4], int(src.errors));
  setText(cells[5], pct(src.noise_killed_pct));
  cells[3].classList.toggle("is-attn", n(src.unparsed) > 0);
  cells[4].classList.toggle("is-attn", n(src.errors) > 0);
  const reasons = Array.isArray(src.reasons) ? src.reasons : [];
  const top = reasons.slice(0, 2);
  fill(
    cells[6],
    top.length
      ? h(
          "ul",
          { class: "reasons" },
          top.map((r) =>
            h("li", { title: r.label || r.code }, h("span", { class: "r-n" }, int(r.n)), " ", h("span", { class: "r-label" }, r.label || r.code)),
          ),
          moreReasons(src, reasons),
        )
      : h("span", { class: "muted" }, n(src.scanned) ? "nothing killed" : "—"),
  );
  const hist = n(history[src.key]);
  setText(tr.querySelector(".src-hist"), hist > 0 ? `+${int(hist)} history ${SOURCE_UNITS[src.key] || "records"}` : "");
  const mix = tr.querySelector(".mix");
  const total = n(src.scanned);
  fill(
    mix,
    total
      ? [
          ["killed", src.killed],
          ["kept", src.kept],
          ["attn", src.unparsed],
          ["attn-alt", src.errors],
        ]
          .filter(([, v]) => n(v) > 0)
          .map(([tone, v]) => {
            const seg = h("span", { class: `mseg tone-${tone}` });
            seg.style.flexGrow = String(v);
            return seg;
          })
      : [],
  );
}

/** The reasons past the first two. The overview lists at most six per source, so a full list of
 * six may hide more: the count is exact only when the listed records add up to every death. */
function moreReasons(src, reasons) {
  if (reasons.length <= 2) return null;
  const listed = reasons.reduce((sum, r) => sum + n(r.n), 0);
  const complete = reasons.length < SOURCE_REASONS_LISTED || listed >= n(src.killed) + n(src.unparsed);
  const rest = reasons.length - 2;
  const link = jumpLink("kills", "Why things die", "r-link");
  return h(
    "li",
    { class: "r-more" },
    complete ? `and ${int(rest)} more ${rest === 1 ? "reason" : "reasons"} in ` : `and ${int(rest)} or more reasons in `,
    link,
  );
}

function cap(word) {
  return word.charAt(0).toUpperCase() + word.slice(1);
}

