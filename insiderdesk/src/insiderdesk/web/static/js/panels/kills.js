// 06 Why things die: every kill reason in the window, ranked, with its count and its share of
// all the records that died with a recorded reason. One series, so one colour and no legend.

import { byId, h, reconcile, setAttr, setText } from "../dom.js";
import { int, isNum, isText, share } from "../format.js";

const FAMILY = { f4: "Form 4", ptr: "PTR", pm: "Polymarket" };
const FIRST_ROWS = 12;
const state = { expanded: false, overview: null };

export function render(overview) {
  state.overview = overview;
  const reasons = (Array.isArray(overview.kill_reasons) ? overview.kill_reasons : []).filter((r) => r && isNum(r.n) && r.n > 0);
  const total = reasons.reduce((sum, r) => sum + r.n, 0);
  const max = reasons.reduce((m, r) => Math.max(m, r.n), 0);
  const shown = state.expanded ? reasons : reasons.slice(0, FIRST_ROWS);
  const label = (overview.window && overview.window.label) || "this window";
  setText(
    byId("kills-cap"),
    total
      ? `${int(total)} records died with a recorded reason ${label}: killed by a filter, or unreadable. Share is of those ${int(total)}.`
      : "",
  );
  reconcile(
    byId("kill-body"),
    shown,
    (r) => r.code,
    (r) => {
      const tr = h(
        "tr",
        null,
        h("td", { class: "num c-rank", "data-label": "Rank" }),
        h("th", { scope: "row", class: "c-reason" }, h("span", { class: "k-label" }), h("span", { class: "k-code" })),
        h("td", { class: "c-bar", "data-label": "Records" }, h("span", { class: "kbar", "aria-hidden": "true" }, h("span", { class: "kbar-fill" })), h("span", { class: "k-n" })),
        h("td", { class: "num c-share", "data-label": "Share" }),
      );
      update(tr, r, reasons.indexOf(r) + 1, max, total);
      return tr;
    },
    (tr, r) => update(tr, r, reasons.indexOf(r) + 1, max, total),
  );
  const empty = byId("kills-empty");
  empty.hidden = reasons.length > 0;
  if (!reasons.length) {
    const scanned = overview.funnel && isNum(overview.funnel.scanned) ? overview.funnel.scanned : 0;
    setText(empty, scanned ? "Nothing died with a recorded reason in this window." : "Nothing scanned in this window, so nothing has died yet.");
  }
  toggle(reasons.length);
}

function update(tr, r, rank, max, total) {
  const cells = tr.children;
  setText(cells[0], int(rank));
  setText(cells[1].firstChild, isText(r.label) ? r.label : r.code);
  const family = FAMILY[String(r.code).split("_")[0]];
  setText(cells[1].lastChild, family ? `${family} · ${r.code}` : r.code);
  cells[2].querySelector(".kbar-fill").style.width = `${max ? (100 * r.n) / max : 0}%`;
  setText(cells[2].querySelector(".k-n"), int(r.n));
  setText(cells[3], share(r.n, total));
  setAttr(tr, "title", `${int(r.n)} records, ${share(r.n, total)} of ${int(total)}`);
}

/** A real button below the table reveals the long tail; it says how many rows it adds. */
function toggle(count) {
  const panel = byId("kills").querySelector(".pb");
  let button = byId("kills-more");
  if (count <= FIRST_ROWS) {
    if (button) button.remove();
    return;
  }
  if (!button) {
    button = h("button", { type: "button", class: "linkish more", id: "kills-more", "aria-controls": "kill-body" });
    button.addEventListener("click", () => {
      state.expanded = !state.expanded;
      render(state.overview);
    });
    panel.append(button);
  }
  setAttr(button, "aria-expanded", state.expanded ? "true" : "false");
  setText(button, state.expanded ? `Show the top ${FIRST_ROWS} only` : `Show all ${int(count)} reasons`);
}
