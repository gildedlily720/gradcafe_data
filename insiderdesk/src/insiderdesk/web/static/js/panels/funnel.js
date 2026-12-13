// 01 The funnel: records scanned -> killed as noise -> kept -> candidates scored -> passed the
// threshold -> briefs sent, for the chosen window, every number as /api/overview gives it.

import { byId, fill, h, reconcile, setAttr, setText } from "../dom.js";
import { etStamp, int, isNum, pct, share } from "../format.js";

export const SOURCE_NAMES = {
  form4: "SEC Form 4",
  house_ptr: "House PTR",
  senate_ptr: "Senate PTR",
  polymarket: "Polymarket",
};
const SOURCE_UNITS = { form4: "filings", house_ptr: "reports", senate_ptr: "reports", polymarket: "fills" };

const n = (v) => (isNum(v) ? v : 0);

/** The numbers the funnel shows, derived only from /api/overview (the e2e test uses the same). */
export function stages(overview) {
  const f = overview.funnel || {};
  const sig = f.signals || {};
  const alerts = f.alerts || {};
  return {
    scanned: n(f.scanned),
    killed: n(f.killed),
    noisePct: f.noise_killed_pct,
    kept: n(f.kept),
    unparsed: n(f.unparsed),
    errors: n(f.errors),
    candidates: n(sig.total),
    waitingToScore: n(sig.new),
    scored: n(sig.total) - n(sig.new),
    passed: n(sig.passed) + n(sig.briefed) + n(sig.suppressed),
    briefed: n(sig.briefed),
    waitingToBrief: n(sig.passed),
    heldBack: n(sig.suppressed),
    candidatesKilled: n(sig.killed),
    briefs: n(alerts.total),
    delivered: n(alerts.delivered),
  };
}

export function render(overview, ctx) {
  const s = stages(overview);
  const w = overview.window || {};
  const since = w.since ? `, from ${etStamp(w.since)}` : "";
  setText(byId("funnel-meta"), `${w.label || "this window"}${since}`);

  setText(byId("st-scanned"), int(s.scanned));
  setText(byId("st-scanned-sub"), s.scanned ? "every record the bots read" : "nothing scanned in this window");
  setText(byId("st-killed"), int(s.killed));
  setText(byId("st-killed-pct"), isNum(s.noisePct) ? pct(s.noisePct) : "");
  setText(byId("st-killed-sub"), s.scanned ? "of everything scanned" : "");
  setText(byId("st-kept"), int(s.kept));
  const unreadable = [];
  if (s.unparsed) unreadable.push(`${int(s.unparsed)} unreadable`);
  if (s.errors) unreadable.push(`${int(s.errors)} ${s.errors === 1 ? "error" : "errors"}`);
  setText(byId("st-kept-sub"), unreadable.length ? `plus ${unreadable.join(", ")}` : "survived the hard filters");
  setText(byId("st-scored"), int(s.scored));
  setText(
    byId("st-scored-sub"),
    s.candidates
      ? `of ${int(s.candidates)} candidates` + (s.waitingToScore ? `, ${int(s.waitingToScore)} not yet scored` : "")
      : "no candidates yet",
  );
  const threshold = ctx.threshold();
  setText(byId("st-passed"), int(s.passed));
  const passedParts = [];
  if (s.briefed) passedParts.push(`${int(s.briefed)} briefed`);
  if (s.waitingToBrief) passedParts.push(`${int(s.waitingToBrief)} waiting`);
  if (s.heldBack) passedParts.push(`${int(s.heldBack)} held back`);
  setText(
    byId("st-passed-sub"),
    `scored ${int(threshold)} or more` + (passedParts.length ? `: ${passedParts.join(", ")}` : ""),
  );
  setText(byId("st-briefs"), int(s.briefs));
  const undelivered = s.briefs - s.delivered;
  setText(
    byId("st-briefs-sub"),
    s.briefs ? `${int(s.delivered)} delivered` + (undelivered ? `, ${int(undelivered)} not delivered` : "") : "none sent",
  );
  byId("stages").classList.toggle("is-empty", s.scanned === 0);

  segmented("records", s.scanned, [
    { key: "killed", label: "Killed as noise", n: s.killed, tone: "killed" },
    { key: "kept", label: "Kept", n: s.kept, tone: "kept" },
    { key: "unparsed", label: "Unreadable", n: s.unparsed, tone: "attn" },
    { key: "errors", label: "Errors", n: s.errors, tone: "attn-alt" },
  ]);
  segmented("cands", s.candidates, [
    { key: "killed", label: "Killed", n: s.candidatesKilled, tone: "killed" },
    { key: "suppressed", label: "Held back as a repeat", n: s.heldBack, tone: "killed-dim" },
    { key: "new", label: "Not yet scored", n: s.waitingToScore, tone: "open" },
    { key: "passed", label: "Passed, waiting for BRIEF", n: s.waitingToBrief, tone: "kept-dim" },
    { key: "briefed", label: "Briefed", n: s.briefed, tone: "kept" },
  ]);
  setText(byId("flow-records-total"), `${int(s.scanned)} scanned`);
  setText(byId("flow-cands-total"), `${int(s.candidates)} in this window`);

  renderSources(overview.sources || []);
  const hist = overview.history || {};
  const records = n(hist.records);
  const histSignals = n(hist.signals);
  setText(
    byId("history-note"),
    records || histSignals
      ? `History: ${int(records)} older records and ${int(histSignals)} signals were loaded as context. ` +
          "They feed cluster and overlap evidence, but they are not counted above and are never briefed."
      : "History: no older records were loaded as context.",
  );
}

/** A tall segmented bar (one whole split into its parts) plus its legend, the bar's text twin. */
function segmented(name, total, parts) {
  const bar = byId(`seg-${name}`);
  const legend = byId(`legend-${name}`);
  const shown = parts.filter((p) => p.n > 0);
  bar.classList.toggle("is-empty", total === 0);
  if (total === 0) {
    fill(bar, h("span", { class: "seg-empty" }, name === "records" ? "Nothing scanned yet" : "No candidates yet"));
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

function renderSources(sources) {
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
        ),
        ...["scanned", "kept", "killed", "unparsed", "errors", "noise"].map((k) =>
          h("td", { class: `num c-${k}`, "data-label": k === "unparsed" ? "Unreadable" : cap(k) }),
        ),
        h("td", { class: "c-reasons", "data-label": "Top kill reasons" }),
        h("td", { class: "num c-history", "data-label": "History" }),
      );
      updateSource(tr, src);
      return tr;
    },
    updateSource,
  );
}

function updateSource(tr, src) {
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
          top.map((r) => h("li", null, h("span", { class: "r-n" }, int(r.n)), " ", h("span", { class: "r-label" }, r.label || r.code))),
          reasons.length > 2 ? h("li", { class: "r-more" }, `and ${reasons.length - 2} more below`) : null,
        )
      : h("span", { class: "muted" }, n(src.scanned) ? "nothing killed" : "—"),
  );
  setText(cells[7], int(src.history));
  setAttr(cells[7], "title", `${int(src.history)} older ${SOURCE_UNITS[src.key] || "records"} loaded as context`);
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

function cap(word) {
  return word.charAt(0).toUpperCase() + word.slice(1);
}

export function failed(message) {
  setText(byId("funnel-meta"), `The overview could not be loaded: ${message}`);
}
