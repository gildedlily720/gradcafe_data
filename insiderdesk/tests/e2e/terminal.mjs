// End-to-end check of the insiderdesk terminal in a real browser (headless Chromium, Playwright).
//
// Optional: the Python suite does not run it. Start the sample desk, then point the script at it:
//
//   insiderdesk demo --port 8765                          (fictional data; Ctrl-C stops it)
//   node tests/e2e/terminal.mjs http://127.0.0.1:8765
//
// Needs Node 18 or newer and the `playwright` package with its Chromium build. The package is looked
// up in node_modules from this folder upward, then through NODE_PATH, then in the global npm folder,
// so a global install keeps the repository clean:
//   npm install --global playwright && npx playwright install chromium
// The script talks to the base URL only and changes nothing on the desk: outages, refusals, slow
// answers and hostile data below are all simulated inside the browser.
//
// Each check prints "ok" or "FAIL"; the exit status is 1 when any check fails (2 when Playwright is
// missing). The checks:
//   1. every panel renders rows on the sample desk; no text reads NaN, undefined or null; no panel
//      note is up; the masthead names the desk's mode from the API (Live only with an engine), the
//      SAMPLE DATA banner follows the API's demo flag; meters are green only for passed and briefed
//      signals; whale volume is in shares; no tape name or description is cut short; the whale
//      list's lower edge never runs just under a row's figures (commas would read as full stops);
//   2. the funnel, the signal and brief counts and the tape count equal what the API's own records
//      give for the window on screen (signal statuses counted from /api/signals, briefs from
//      /api/alerts, records from /api/overview), before and after the window is switched; a source
//      whose six listed kill reasons do not account for every death says "or more";
//   3. the keyboard: the tape shows 50 rows at a time, and the skip links reach the signals in four
//      key presses; dates in the tape stay on one line inside their column;
//   4. Enter on a signal opens its detail with every rubric component (and the sample tag on the
//      sample desk), Escape closes it and the focus returns to the row's button; the address
//      (#signal-<id>) reopens it after a reload; a re-scored stale signal is told from its own times,
//      and a stamp that is only a date is named by its own day; an insider buy's filing lag names
//      the purchase it counts from; a congressional report's rows carry the report's own numbers
//      (the Senate lists them in reverse) and the signal's row is marked; a signal suppressed when
//      a stronger one superseded its own brief before it was sent is told from that brief's reason;
//      a signal held back is called at or above the threshold only when its score is (scored again
//      as old news it can fall under it; neither number is rounded, and a veto fails it whatever the
//      threshold), and neither a superseded one nor a repeat (whose holding brief can have been
//      withdrawn unsent) claims a brief on the subject went out, in its sentence or recorded reason;
//   5. a slow answer for an earlier choice never paints over a later one (window, tape source,
//      signal history);
//   6. a view the desk refuses says so in its panel and in the masthead and is asked for again on
//      the next poll, without waiting for the desk to change; so does a rubric the desk cannot
//      serve, whose answer says why (200 with an error), and the panel fills in once it is served;
//   7. hostile strings in every outside field of the API (all strings but ids, enum codes and
//      times) render as plain text and never become elements, handlers or links; direction
//      overrides are taken out; long unbroken text wraps, so the page never scrolls sideways; one
//      absurd disclosure lag cannot stretch the lag axis;
//   8. with every API value blanked, nothing reads null, NaN or undefined; with every number below
//      zero, no hyphen stands in for the minus sign (U+2212); format.js gives the documented forms
//      ($1,250,000, $0.0045 for a sub-cent price, 2026-12-11 12:00 EST, an em dash for a missing or
//      absurd value);
//   9. Trusted Types: assigning a string to any HTML sink throws, however it is spelled;
//  10. while the desk cannot be reached on the first load, every panel says so, the filters stay
//      disabled, and the page fills in on its own once the desk answers;
//  11. on a phone (390 x 844): no sideways scroll even with a long run error, inner scrollers hand
//      the swipe to the page and stay under half the screen, the whale list's edge still cuts
//      through its figures, the detail keeps its score axis;
//  12. when the API stops answering, the page turns stale, then offline, keeps what it showed, and
//      goes back to live on its own once the API answers again.
// Throughout, any console error, page error, Content-Security-Policy violation or request to
// another origin fails the run. The one exception is the browser's own "Failed to load resource"
// line for the API calls that checks 6, 10 and 12 refuse on purpose.

import { execFileSync } from "node:child_process";
import { createRequire } from "node:module";
import { join } from "node:path";

const BASE = new URL(process.argv[2] || "http://127.0.0.1:8765").origin;
const VIEWPORT = { width: 1440, height: 900 };
const PHONE = { width: 390, height: 844 };
const WINDOWS = ["session", "24h", "7d", "30d", "all"];
const SIGNALS_LIMIT = 500;
const ALERTS_LIMIT = 200;
const TAPE_LIMIT = 500;
const TAPE_PAGE = 50;
const REASONS_LISTED = 6; // kill reasons the overview lists per source, at most
// A word with no break opportunity: outside text can carry one (a URL, a hash, a wallet address).
const UNBROKEN = "W".repeat(320);
const HOSTILE = `<img src=x onerror="window.__owned=1"><script>window.__owned=2</script>"'><svg onload="window.__owned=3"> ${UNBROKEN}`;
const SCRIPT_LINK = "javascript:window.__owned=4";
const OUTSIDE_HTTP = "http://records.invalid/report";
const OFFICIAL = "https://www.sec.gov/Archives/edgar/data/9990002/";
// A right-to-left override inside a name would reverse the page's own words and numbers after it;
// an invisible right-to-left mark or Syriac abbreviation mark at its end would reorder the figures
// after it (S09, R3X-01). The class is dom.js's (tests/test_briefing.py checks that they agree).
const BIDI_NAME = "Sample \u202Eeman desrever\u202C Filer\u200F\u070F";
const BIDI_CONTROLS = /[\u202A-\u202E\u2066-\u2069\u200E\u200F\u061C\u070F]/;
const LONG_ERROR =
  "EdgarError: HTTP 503 Service Unavailable " +
  "[https://www.sec.gov/Archives/edgar/data/9990002/000999990126000123/0009999901-26-000123-index.htm]";
// Keys whose string values the page uses to find, match or file things: ids, enum codes and times.
// Every other string the API sends is outside text, and check 7 replaces each one with HOSTILE.
const KEEP_KEYS = new Set([
  "id",
  "signal_id",
  "key",
  "token",
  "kind",
  "status",
  "source",
  "disposition",
  "direction",
  "bot",
  "kill_reason",
  "code",
  "venue",
  "now",
  "since",
]);
const TIME_KEY = /(?:^|_)(?:at|date|time)$/;
// Where a scroller's lower edge crosses a line of text, as the share of the line's box above the edge. From
// this share down to the bottom of the box the edge hides little more than the descenders: the figures look
// whole while the tails of their commas are gone, and $3,837,915 reads as $3.837.915.
const UNDER_THE_FIGURES = 0.7;

const problems = [];
let passed = 0;
let failed = 0;

function loadPlaywright() {
  const require = createRequire(import.meta.url);
  const places = [
    () => require("playwright"),
    () => require(join(execFileSync("npm", ["root", "-g"], { encoding: "utf8" }).trim(), "playwright")),
  ];
  for (const place of places) {
    try {
      return place();
    } catch {
      // not found there; try the next place
    }
  }
  console.error("Playwright is missing: npm install --global playwright && npx playwright install chromium");
  return process.exit(2);
}

function assert(condition, message) {
  if (!condition) throw new Error(message);
}

async function check(name, run) {
  try {
    await run();
    passed += 1;
    console.log(`ok    ${name}`);
    return true;
  } catch (err) {
    failed += 1;
    const lines = String(err && err.message ? err.message : err).split("\n");
    console.log(`FAIL  ${name}\n${lines.map((line) => `      ${line}`).join("\n")}`);
    return false;
  }
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const isApi = (url, path) => url.origin === BASE && url.pathname === path;

async function api(path) {
  const response = await fetch(BASE + path, { headers: { Accept: "application/json" } });
  assert(response.ok, `${path} answered ${response.status}`);
  return response.json();
}

/**
 * A fresh context. Its page reports console errors, page errors, CSP violations and requests to
 * other origins; with `watch: false` only page errors and other origins (for the Trusted Types
 * probe, whose blocked assignments are violations on purpose).
 */
async function newPage(browser, label, { viewport = VIEWPORT, watch = true } = {}) {
  const context = await browser.newContext({ viewport, deviceScaleFactor: 1, colorScheme: "dark" });
  if (watch) {
    await context.addInitScript(() => {
      document.addEventListener("securitypolicyviolation", (event) => {
        const where = `${event.sourceFile || "page"}:${event.lineNumber}`;
        console.error(`CSP violation: ${event.violatedDirective} blocked ${event.blockedURI || "inline code"} (${where})`);
      });
    });
  }
  const page = await context.newPage();
  page.outage = false;
  if (watch) {
    page.on("console", (msg) => {
      if (msg.type() !== "error") return;
      if (page.outage && msg.text().startsWith("Failed to load resource")) return;
      problems.push(`[${label}] console error: ${msg.text()}`);
    });
  }
  page.on("pageerror", (err) => problems.push(`[${label}] page error: ${err.message}`));
  page.on("request", (request) => {
    const url = request.url();
    if (!url.startsWith("data:") && new URL(url).origin !== BASE) problems.push(`[${label}] request to ${url}`);
  });
  return { context, page };
}

async function waitLive(page) {
  await page.waitForSelector('#conn[data-state="live"]', { timeout: 20000 });
  await page.waitForSelector("#tape-body tr", { timeout: 20000 });
}

async function openDesk(page) {
  await page.goto(`${BASE}/`, { waitUntil: "domcontentloaded" });
  await waitLive(page);
}

let bumps = 0;

/** Make /api/state report a token the page has not seen, so it asks for every view again. Returns
 * the undo. */
async function bumpToken(page) {
  bumps += 1;
  const suffix = `|e2e-${bumps}`;
  const isState = (url) => isApi(url, "/api/state");
  const bump = async (route) => {
    const response = await route.fetch();
    const data = await response.json();
    await route.fulfill({ response, json: { ...data, token: `${data.token}${suffix}` } });
  };
  await page.route(isState, bump);
  return () => page.unroute(isState, bump);
}

const checkedWindow = (page) => page.$eval('input[name="window"]:checked', (el) => el.value);
const windowLabel = (key) => `label:has(> input[name="window"][value="${key}"])`;

async function chooseWindow(page, key) {
  if ((await checkedWindow(page)) === key) return;
  await Promise.all([page.waitForResponse((r) => r.url().includes(`/api/overview?window=${key}`)), page.click(windowLabel(key))]);
}

/** The lines of text a scroller's lower edge cuts off just under their figures (see UNDER_THE_FIGURES). */
async function cutUnderFigures(page, selector) {
  return page.evaluate(
    ([sel, under]) => {
      const scroller = document.querySelector(sel);
      const edge = scroller.getBoundingClientRect().top + scroller.clientTop + scroller.clientHeight;
      const walk = document.createTreeWalker(scroller, NodeFilter.SHOW_TEXT);
      const cut = [];
      while (walk.nextNode()) {
        const range = document.createRange();
        range.selectNodeContents(walk.currentNode);
        for (const box of range.getClientRects()) {
          if (box.top < edge && box.bottom > edge && (edge - box.top) / box.height >= under) cut.push(walk.currentNode.data.trim());
        }
      }
      return cut;
    },
    [selector, UNDER_THE_FIGURES],
  );
}

// --- 1. every panel renders rows -----------------------------------------------------------------
async function panelsHaveRows(page) {
  const overview = await api("/api/overview?window=session");
  const seen = await page.evaluate(() => {
    const count = (selector) => document.querySelectorAll(selector).length;
    const shown = (id) => !document.getElementById(id).hidden;
    const text = (id) => document.getElementById(id).textContent;
    // The text a screen reader gets: every text node outside aria-hidden parts.
    const spoken = (el) => {
      const walk = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
      const parts = [];
      while (walk.nextNode()) if (!walk.currentNode.parentElement.closest('[aria-hidden="true"]')) parts.push(walk.currentNode.data);
      return parts.join("");
    };
    return {
      rows: {
        "funnel sources": count("#src-body tr"),
        "funnel bars": count("#seg-records .seg") + count("#seg-cands .seg"),
        bots: count("#botlist > li"),
        tape: count("#tape-body tr"),
        signals: count("#sig-body tr"),
        briefs: count("#brieflist > li"),
        "why things die": count("#kill-body tr"),
        "disclosure lag": count("#laglist > li"),
        "paper ledger": count("#paper-body tr"),
        "whale list": count("#whale-body tr"),
        "how scoring works": count("#rubric-body table"),
      },
      empty: ["tape-empty", "sig-empty", "briefs-empty", "kills-empty", "paper-off", "paper-empty", "whales-empty"].filter(shown),
      notes: [...document.querySelectorAll(".pnote")].filter((el) => !el.hidden).map((el) => `${el.id}: ${el.textContent}`),
      banner: shown("sample-banner"),
      connbar: shown("connbar"),
      mode: text("conn-label"),
      connDetail: text("conn-detail"),
      zone: text("clock-zone"),
      version: text("foot-version"),
      tones: [...document.querySelectorAll("#sig-body tr")].map((tr) => [tr.dataset.fate, tr.querySelector(".meter").dataset.tone]),
      totals: [...document.querySelectorAll("#botlist .bot-totals")]
        .filter((el) => el.querySelectorAll(".tot").length > 1)
        .map(spoken),
      botText: text("botlist"),
      lagText: text("laglist"),
      clipped: [...document.querySelectorAll("#tape-body :is(.c-verdict, .who, .what-main, .what-sub), #src-body .r-more")]
        .filter((el) => el.scrollWidth > el.clientWidth + 1 || el.scrollHeight > el.clientHeight + 1)
        .map((el) => el.textContent.trim()),
      volumeHead: document.querySelector(".whale-table thead th:last-child").textContent,
      volumeDollars: [...document.querySelectorAll("#whale-body tr td:last-child")].filter((td) => td.textContent.includes("$")).length,
      text: document.body.textContent,
      attrs: [...document.querySelectorAll("[title], [aria-label]")]
        .map((el) => `${el.getAttribute("title") || ""} ${el.getAttribute("aria-label") || ""}`)
        .join(" "),
    };
  });
  for (const [panel, n] of Object.entries(seen.rows)) assert(n > 0, `${panel}: no rows`);
  assert(seen.rows.bots === 5, `five bots expected, ${seen.rows.bots} shown`);
  assert(seen.rows.tape <= TAPE_PAGE, `${seen.rows.tape} tape rows at once; the tape shows ${TAPE_PAGE} at a time`);
  assert(!seen.empty.length, `empty notices on the sample desk: ${seen.empty.join(", ")}`);
  assert(!seen.notes.length, `panel notes up on a live desk: ${seen.notes.join("; ")}`);
  assert(!seen.connbar, "the connection notice is up on a live desk");
  assert(seen.banner === (overview.demo === true), `SAMPLE DATA banner ${seen.banner ? "shown" : "hidden"} while demo is ${overview.demo}`);
  const runs = (overview.bots || []).some((bot) => bot && bot.last_run);
  const mode = overview.engine_attached === true ? "Live" : runs ? "Recorded" : "No runs stored yet";
  assert(seen.mode === mode, `the masthead says "${seen.mode}" for a desk that is "${mode}"`);
  assert(seen.connDetail.startsWith("Connected · updated"), `the masthead detail reads "${seen.connDetail}"`);
  assert(/^E[SD]T$/.test(seen.zone), `the desk clock names its zone "${seen.zone}"`);
  assert(seen.version.startsWith("insiderdesk"), `the footer reads "${seen.version}"`);
  const green = (tone) => tone === "kept" || tone === "kept-dim";
  const wrongTones = seen.tones.filter(([fate, tone]) => green(tone) !== (fate === "briefed" || fate === "passed"));
  assert(!wrongTones.length, `meters whose colour contradicts the fate: ${wrongTones.map((t) => t.join(" as ")).join(", ")}`);
  const runTogether = seen.totals.filter((t) => !t.includes(" · "));
  assert(!runTogether.length, `bot totals with nothing between them: ${runTogether.join(" | ")}`);
  assert(!/\[[a-z0-9_]+=\d+/i.test(seen.botText), "a bot note shows the raw kill-code tally");
  assert(!/\b0s at the median/.test(seen.lagText), "the lag panel says 0s at the median");
  assert(!seen.clipped.length, `text running out of its cell: ${seen.clipped.join(", ")}`);
  assert(seen.volumeHead.includes("shares"), `the whale volume column is headed "${seen.volumeHead}"`);
  assert(seen.volumeDollars === 0, `${seen.volumeDollars} whale volume(s) shown in dollars`);
  const underFigures = await cutUnderFigures(page, "#whale-scroll");
  assert(!underFigures.length, `the whale list's edge runs just under ${underFigures.join(", ")}`);
  for (const [what, pattern] of [
    ["NaN, undefined or null", /\b(NaN|undefined|null)\b/],
    ["a dollar sign before a hyphen", /\$-\d/],
    ["a bidi control", BIDI_CONTROLS],
  ]) {
    const bad = pattern.exec(seen.text) || pattern.exec(seen.attrs);
    const where = bad ? bad.input : "";
    const around = bad ? where.slice(Math.max(0, bad.index - 40), bad.index + 40).replace(/\s+/g, " ") : "";
    assert(!bad, `the page shows ${what}: …${around}…`);
  }
}

// --- 2. the desk equals the API's records --------------------------------------------------------
const nf0 = new Intl.NumberFormat("en-US", { maximumFractionDigits: 0 });
const nf1 = new Intl.NumberFormat("en-US", { minimumFractionDigits: 1, maximumFractionDigits: 1 });
const isNum = (v) => typeof v === "number" && Number.isFinite(v);
const n = (v) => (isNum(v) ? v : 0);
const count = (v) => (isNum(v) ? nf0.format(Math.round(v)) : "—");
const pct = (v) => (isNum(v) ? `${nf1.format(v)}%` : "—");

/**
 * What the desk must show for one window, from the API's records and their documented meaning:
 * the records stages from /api/overview; a candidate is a non-history signal first seen in the
 * window; scored means not `new` and not killed as `score_error`; passed means it cleared the
 * threshold (`passed`, `briefed`, or `suppressed` as a repeat); a brief is an alert written in the
 * window. History (signals made from older records) is counted apart, by the same window rule, and
 * each bot card says how many of its candidates are history. Throws when the overview's own counts
 * disagree with those records.
 */
async function expectedDesk(windowKey) {
  const [overview, signalList, historyList, alertList, tapeList] = await Promise.all([
    api(`/api/overview?window=${encodeURIComponent(windowKey)}`),
    api(`/api/signals?limit=${SIGNALS_LIMIT}`),
    api(`/api/signals?limit=${SIGNALS_LIMIT}&backfill=true`),
    api(`/api/alerts?limit=${ALERTS_LIMIT}`),
    api(`/api/tape?limit=${TAPE_LIMIT}`),
  ]);
  const allSignals = signalList.items || [];
  const allAlerts = alertList.items || [];
  const allTape = tapeList.items || [];
  assert(allSignals.length < SIGNALS_LIMIT, `more than ${SIGNALS_LIMIT} signals: point the script at the sample desk`);
  const w = overview.window || {};
  const since = typeof w.since === "string" ? Date.parse(w.since) : null;
  const inWindow = (ts) => since === null || (typeof ts === "string" && Date.parse(ts) >= since);
  const signals = allSignals.filter((s) => s.is_backfill !== true && inWindow(s.created_at));
  const withStatus = (...names) => signals.filter((s) => names.includes(s.status)).length;
  const history = (historyList.items || []).filter((s) => s.is_backfill === true && inWindow(s.created_at));
  const unscorable = signals.filter((s) => s.status === "killed" && s.kill_reason === "score_error").length;
  const briefs = allAlerts.filter((a) => inWindow(a.created_at));
  const delivered = briefs.filter((a) => typeof a.delivered_at === "string" && a.delivered_at !== "").length;
  const tape = allTape.filter((r) => inWindow(r.at));
  const f = overview.funnel || {};
  const label = w.label || "this window";

  const disagree = [];
  const sig = f.signals || {};
  for (const status of ["new", "killed", "passed", "briefed", "suppressed"]) {
    if (n(sig[status]) !== withStatus(status)) disagree.push(`${status}: overview ${n(sig[status])}, records ${withStatus(status)}`);
  }
  const windowHistory = overview.window_history || {};
  const historySig = windowHistory.signals || {};
  for (const status of ["new", "killed", "passed", "briefed", "suppressed"]) {
    const records = history.filter((s) => s.status === status).length;
    if (n(historySig[status]) !== records) disagree.push(`history ${status}: overview ${n(historySig[status])}, records ${records}`);
  }
  if (n(historySig.total) !== history.length) disagree.push(`history: overview ${n(historySig.total)}, records ${history.length}`);
  if (allAlerts.length < ALERTS_LIMIT && n((f.alerts || {}).total) !== briefs.length) {
    disagree.push(`briefs: overview ${n((f.alerts || {}).total)}, records ${briefs.length}`);
  }
  for (const key of ["scanned", "kept", "killed", "unparsed", "errors"]) {
    const sum = (overview.sources || []).reduce((total, src) => total + n(src[key]), 0);
    if (sum !== n(f[key])) disagree.push(`${key}: funnel ${n(f[key])}, sources add up to ${sum}`);
  }
  assert(!disagree.length, `window ${windowKey}: the API disagrees with itself: ${disagree.join("; ")}`);

  const capped = (loaded, limit, sep) => (loaded >= limit ? `${sep}newest ${nf0.format(limit)} loaded` : "");
  const want = {
    scanned: count(n(f.scanned)),
    killed: count(n(f.killed)),
    "killed-pct": isNum(f.noise_killed_pct) ? pct(f.noise_killed_pct) : "",
    kept: count(n(f.kept)),
    scored: count(signals.length - withStatus("new") - unscorable),
    passed: count(withStatus("passed", "briefed", "suppressed")),
    briefs: count(briefs.length),
    label: w.label,
    "signal count": allSignals.length ? `${count(signals.length)} in this window${capped(allSignals.length, SIGNALS_LIMIT, " · ")}` : "none yet",
    "brief count": briefs.length
      ? `${count(briefs.length)} ${briefs.length === 1 ? "brief" : "briefs"} ${label}, ${count(delivered)} delivered` +
        `${capped(allAlerts.length, ALERTS_LIMIT, ", ")}; exactly as sent`
      : `the five-line messages written ${label}, exactly as sent`,
    "tape count": allTape.length ? `${count(tape.length)} in this window${capped(allTape.length, TAPE_LIMIT, " · ")}` : "no records",
  };
  for (const src of overview.sources || []) {
    const cells = [src.scanned, src.kept, src.killed, src.unparsed, src.errors].map(count);
    want[`${src.key} row`] = [...cells, pct(src.noise_killed_pct)].join(" ");
    want[`${src.key} more`] = moreReasons(src);
  }
  want["history note"] = historyNote(n(windowHistory.records), history.length, history.filter((s) => s.status === "new").length);
  for (const bot of overview.bots || []) want[`${bot.name} history`] = historyOnCard(bot);
  return want;
}

/** The funnel's note on what the window loaded as history, none of which it counts. */
function historyNote(records, candidates, notScored) {
  if (!records && !candidates) return "History: no older records were loaded as context in this window.";
  const loaded = [
    records ? `${count(records)} older ${records === 1 ? "record" : "records"}` : "",
    candidates ? `${count(candidates)} ${candidates === 1 ? "candidate" : "candidates"} from history` : "",
  ].filter(Boolean);
  const one = records + candidates === 1;
  const scored = candidates
    ? `: CONVERGENCE scores ${candidates === 1 ? "that candidate" : "those candidates"} only for the record` +
      `${notScored ? ` (${count(notScored)} not yet)` : ""}.`
    : ".";
  return (
    `History: ${loaded.join(" and ")} ${one ? "was" : "were"} loaded as context in this window. ` +
    `${one ? "It feeds" : "They feed"} cluster and overlap evidence, but ${one ? "it is" : "they are"} not counted above ` +
    `and ${one ? "is" : "are"} never briefed${scored}`
  );
}

/** What a bot card says of history: how many of a source bot's candidates were made from older
 * records, or how many history candidates CONVERGENCE scored. Nothing for a bot with no run in the
 * window, for BRIEF, or when there was none. */
function historyOnCard(bot) {
  const totals = bot.totals || {};
  const history = n(bot.history);
  if (!(n(totals.runs) > 0) || history <= 0 || bot.name === "brief") return "";
  if (bot.name === "convergence") return `${count(history)} from history, scored only for the record`;
  return `${count(totals.signals)} candidates, ${count(history)} of them from history`;
}

/** The line under a source's first two kill reasons. The overview lists at most six reasons per
 * source, so the rest can be counted only when the listed ones account for every death. */
function moreReasons(src) {
  const reasons = Array.isArray(src.reasons) ? src.reasons : [];
  if (reasons.length <= 2) return "";
  const rest = reasons.length - 2;
  const listed = reasons.reduce((sum, r) => sum + n(r.n), 0);
  const exact = reasons.length < REASONS_LISTED || listed >= n(src.killed) + n(src.unparsed);
  const words = exact ? `${count(rest)} more ${rest === 1 ? "reason" : "reasons"}` : `${count(rest)} or more reasons`;
  return `and ${words} in Why things die`;
}

function deskOnScreen(page) {
  return page.evaluate(() => {
    const text = (id) => document.getElementById(id).textContent.trim();
    const got = {};
    for (const key of ["scanned", "killed", "killed-pct", "kept", "scored", "passed", "briefs"]) got[key] = text(`st-${key}`);
    got.label = text("funnel-meta").split(", from ")[0];
    got["signal count"] = text("sig-count");
    got["brief count"] = text("briefs-meta");
    got["tape count"] = text("tape-count");
    for (const tr of document.querySelectorAll("#src-body tr")) {
      got[`${tr.dataset.key} row`] = [...tr.querySelectorAll("td.num")].map((td) => td.textContent.trim()).join(" ");
      const more = tr.querySelector(".r-more");
      got[`${tr.dataset.key} more`] = more ? more.textContent.trim() : "";
    }
    got["history note"] = text("history-note");
    for (const li of document.querySelectorAll("#botlist > li")) {
      const part = [...li.querySelectorAll(".bot-totals .tot")].find((el) => el.textContent.includes("from history"));
      got[`${li.dataset.key} history`] = part ? part.textContent.trim() : "";
    }
    return got;
  });
}

async function deskMatches(page, windowKey, attempts = 6) {
  let differences = [];
  for (let attempt = 0; attempt < attempts; attempt += 1) {
    if (attempt) await page.waitForTimeout(3000); // the 24 h and 7 d windows move with the clock
    const want = await expectedDesk(windowKey);
    const got = await deskOnScreen(page);
    const keys = new Set([...Object.keys(want), ...Object.keys(got)]);
    differences = [...keys].filter((k) => want[k] !== got[k]).map((k) => `${k}: page "${got[k]}", API "${want[k]}"`);
    if (!differences.length) return;
  }
  throw new Error(`window ${windowKey}: ${differences.join("; ")}`);
}

async function deskEqualsRecords(page) {
  const current = await checkedWindow(page);
  await deskMatches(page, current);
  const other = current === "all" ? "24h" : "all";
  await chooseWindow(page, other);
  await deskMatches(page, other);
}

/**
 * The desk just after it opened, when CONGRESS RADAR's first run found only older House reports: it
 * kept 65 of them as history and made 47 candidates of them, and CONVERGENCE scored those only for
 * the record. Nothing reached the funnel. The bot cards are as /api/overview gave them then.
 */
function historyAlone(overview) {
  const none = { new: 0, killed: 0, passed: 0, briefed: 0, suppressed: 0, total: 0 };
  const zero = { scanned: 0, kept: 0, killed: 0, unparsed: 0, errors: 0, noise_killed_pct: null };
  const runs = {
    congress: [{ runs: 1, scanned: 0, kept: 0, killed: 0, unparsed: 0, errors: 0, signals: 47, requests: 69 }, 47],
    convergence: [{ runs: 1, scanned: 47, kept: 0, killed: 47, unparsed: 0, errors: 0, signals: 0, requests: 0 }, 47],
  };
  return {
    ...overview,
    funnel: { ...overview.funnel, ...zero, signals: none, alerts: { total: 0, delivered: 0, pending: 0, given_up: 0, withdrawn: 0 } },
    sources: (overview.sources || []).map((src) => ({ ...src, ...zero, reasons: [] })),
    history: { records: 65, signals: 47 },
    window_history: { records: 65, by_source: { form4: 0, house_ptr: 65, senate_ptr: 0, polymarket: 0 }, signals: { ...none, killed: 47, total: 47 } },
    bots: (overview.bots || []).map((bot) => {
      const [totals, history] = runs[bot.name] || [{}, 0];
      return { ...bot, totals: { failed: 0, ...totals }, history };
    }),
  };
}

async function historyAloneToldOnBothPanels(browser) {
  const { context, page } = await newPage(browser, "history alone");
  const rewrite = (path, change) =>
    page.route(
      (url) => isApi(url, path),
      async (route) => {
        const response = await route.fetch();
        await route.fulfill({ response, json: change(await response.json()) });
      },
    );
  await rewrite("/api/overview", historyAlone);
  await rewrite("/api/signals", (list) => ({ ...list, items: (list.items || []).filter((s) => s.is_backfill === true) }));
  try {
    await openDesk(page);
    await page.waitForFunction(() => document.getElementById("st-scored-sub").textContent.includes("history"));
    const seen = await page.evaluate(() => {
      const text = (selector) => (document.querySelector(selector) || { textContent: "(missing)" }).textContent.trim();
      return {
        scored: text("#st-scored-sub"),
        bar: text("#seg-cands .seg-empty"),
        note: text("#history-note"),
        house: text('#src-body tr[data-key="house_ptr"] .src-hist'),
        congress: text('#botlist > li[data-key="congress"] .bot-totals'),
        convergence: text('#botlist > li[data-key="convergence"] .bot-totals'),
      };
    });
    const want = {
      scored: "no candidates yet; 47 from history, scored only for the record",
      bar: "No candidates yet; 47 from history left out",
      note:
        "History: 65 older records and 47 candidates from history were loaded as context in this window. They feed " +
        "cluster and overlap evidence, but they are not counted above and are never briefed: CONVERGENCE scores those " +
        "candidates only for the record.",
      house: "+65 history reports",
    };
    const wrong = Object.keys(want).filter((key) => seen[key] !== want[key]);
    assert(!wrong.length, `the funnel reads ${wrong.map((key) => `${key} "${seen[key]}", not "${want[key]}"`).join("; ")}`);
    assert(seen.congress.includes(" · 47 candidates, 47 of them from history · "), `CONGRESS RADAR's totals read "${seen.congress}"`);
    assert(
      seen.convergence.includes(" · 47 scorings, re-scores included · 47 from history, scored only for the record · "),
      `CONVERGENCE's totals read "${seen.convergence}"`,
    );
  } finally {
    await context.close();
  }
}

// --- 3. the keyboard gets past the tape ----------------------------------------------------------
async function keyboardPastTape(page) {
  await page.reload({ waitUntil: "domcontentloaded" });
  await waitLive(page);
  const seen = await page.evaluate(() => {
    const stops = [...document.querySelectorAll("#tape :is(a[href], button, input, select, textarea, [tabindex])")].filter(
      (el) => !el.disabled && el.tabIndex >= 0 && !(el.type === "radio" && !el.checked) && el.getClientRects().length > 0,
    );
    const more = document.getElementById("tape-more");
    return { stops: stops.length, rows: document.querySelectorAll("#tape-body tr").length, more: !more.parentElement.hidden };
  });
  assert(seen.rows <= TAPE_PAGE, `${seen.rows} tape rows at once`);
  assert(seen.stops <= TAPE_PAGE + 10, `${seen.stops} tab stops inside the tape`);
  for (const press of ["#funnel", "#tape", "#signals"]) {
    await page.keyboard.press("Tab");
    const href = await page.evaluate(() => document.activeElement && document.activeElement.getAttribute("href"));
    assert(href === press, `Tab reached "${href}" where the skip link to ${press} belongs`);
  }
  await page.keyboard.press("Enter");
  await page.keyboard.press("Tab");
  const inside = await page.evaluate(() => {
    const el = document.activeElement;
    return el && el.closest("#signals") ? el.id || el.tagName.toLowerCase() : null;
  });
  assert(inside, "after the skip link, Tab did not land inside the signals panel");
  if (seen.more) {
    await page.click("#tape-more");
    const rows = await page.locator("#tape-body tr").count();
    assert(rows > seen.rows && rows <= 2 * TAPE_PAGE, `"Show more" went from ${seen.rows} to ${rows} rows`);
  }
  await page.evaluate(() => window.history.replaceState(null, "", window.location.pathname));
}

/** Rows from before today carry their date under the time: on one line, inside the column. */
async function tapeDatesStayWhole(page) {
  const dated = () => page.locator("#tape-body .t-date:not(:empty)").count();
  while ((await dated()) === 0 && (await page.locator("#tape-more").isVisible())) await page.click("#tape-more");
  const seen = await page.evaluate(() => {
    const lines = (el) => {
      const range = document.createRange();
      range.selectNodeContents(el);
      return range.getClientRects().length;
    };
    const dates = [...document.querySelectorAll("#tape-body .t-date")].filter((el) => el.textContent);
    return {
      dated: dates.length,
      broken: dates.filter((el) => lines(el) > 1).map((el) => el.textContent),
      spilled: dates.filter((el) => el.closest("td").scrollWidth > el.closest("td").clientWidth + 1).map((el) => el.textContent),
    };
  });
  assert(seen.dated > 0, "no tape row from before today, so dates could not be checked");
  assert(!seen.broken.length, `${seen.broken.length} of ${seen.dated} dates break over two lines (${seen.broken[0]})`);
  assert(!seen.spilled.length, `${seen.spilled.length} of ${seen.dated} dates run out of their column (${seen.spilled[0]})`);
}

// --- 4. the detail opens with Enter and closes with Escape ---------------------------------------
const detailOpen = (page) => page.waitForSelector("#detail[open] .dt-verdict", { timeout: 10000 });
const detailClosed = (page) => page.waitForFunction(() => !document.getElementById("detail").open, null, { timeout: 5000 });

/** Close the detail if a failed check left it open: it is modal, and would block the next check. */
async function closeDetail(page) {
  if (!(await page.evaluate(() => document.getElementById("detail").open))) return;
  await page.keyboard.press("Escape");
  await detailClosed(page);
}

async function detailByKeyboard(page) {
  const demo = (await api("/api/overview?window=session")).demo === true;
  const button = page.locator("#sig-body tr button.open").first();
  const id = await button.evaluate((el) => el.closest("tr").dataset.key);
  const sig = await api(`/api/signals/${encodeURIComponent(id)}`);
  const components = (sig.components || []).filter((c) => c && isNum(c.points)).length;

  await button.focus();
  await page.keyboard.press("Enter");
  await detailOpen(page);
  const open = await page.evaluate(() => ({
    hash: window.location.hash,
    kicker: document.getElementById("detail-kicker").textContent,
    tag: Boolean(document.querySelector("#detail-kicker .dt-sample")),
    rows: document.querySelectorAll("#detail-body .wf tbody tr").length,
    focusInside: Boolean(document.activeElement && document.activeElement.closest("#detail")),
  }));
  assert(open.hash === `#signal-${id}`, `the address reads "${open.hash}" for signal ${id}`);
  assert(open.kicker.includes(`signal ${id}`), `the detail is headed "${open.kicker}"`);
  assert(open.tag === demo, `the detail ${open.tag ? "carries" : "lacks"} the sample tag while demo is ${demo}`);
  assert(open.rows === components, `${open.rows} rubric rows shown for ${components} components`);
  assert(open.focusInside, "the focus stayed outside the open detail");

  await page.keyboard.press("Escape");
  await detailClosed(page);
  const closed = await page.evaluate(
    (key) => ({
      hash: window.location.hash,
      back: document.activeElement === document.querySelector(`#sig-body tr[data-key="${key}"] button.open`),
    }),
    id,
  );
  assert(closed.back, "the focus did not return to the signal's button");
  assert(closed.hash === "", `the address still reads "${closed.hash}" after closing`);

  await page.evaluate((key) => window.history.replaceState(null, "", `#signal-${key}`), id);
  await page.reload({ waitUntil: "domcontentloaded" });
  await waitLive(page);
  await detailOpen(page);
  const kicker = await page.textContent("#detail-kicker");
  assert(kicker.includes(`signal ${id}`), `after a reload the detail is headed "${kicker}"`);
  await page.keyboard.press("Escape");
  await detailClosed(page);
}

/** A signal seen 2 s after it became public and re-scored 50 hours later, killed as stale: the
 * detail must tell the timing from those stamps, not repeat the stored label's claim. A stamp that
 * is only a date gets CONVERGENCE's day of slack: seen 60 hours after its day began, it was inside
 * the limit. Such a stamp is named by its own day, whether FORM 4 WATCH wrote it (00:00 UTC, the
 * evening before in Eastern time) or CONGRESS RADAR (00:00 Eastern). */
async function staleRescoreToldFromTimes(page) {
  const button = page.locator("#sig-body tr button.open").first();
  const id = await button.evaluate((el) => el.closest("tr").dataset.key);
  const limit = (await api("/api/overview?window=session")).config?.alert_max_age_hours;
  assert(isNum(limit), "the overview gives no alert age limit");
  const isDetail = (url) => isApi(url, `/api/signals/${id}`);
  const told = async (seenMs, scoredMs, precision, publishedAt = null) => {
    const rewrite = async (route) => {
      const response = await route.fetch();
      const data = await response.json();
      const published = Date.parse(publishedAt || data.published_at || data.created_at);
      const stamp = (ms) => new Date(published + ms).toISOString().replace(/\.\d{3}Z$/, "Z");
      const details = { ...(data.details || {}), published_precision: precision };
      delete details.visible_at;
      await route.fulfill({
        response,
        json: {
          ...data,
          status: "killed",
          kill_reason: "stale_at_first_sight",
          published_at: stamp(0),
          created_at: stamp(seenMs),
          scored_at: stamp(scoredMs),
          details,
        },
      });
    };
    await page.route(isDetail, rewrite);
    try {
      await button.focus();
      await page.keyboard.press("Enter");
      await detailOpen(page);
      const why = await page.$$eval("#detail-body .dt-verdict .dt-why", (els) => els.map((el) => el.textContent).join(" "));
      published = await factText(page, "Published");
      await page.keyboard.press("Escape");
      await detailClosed(page);
      return why;
    } finally {
      await page.unroute(isDetail, rewrite);
    }
  };
  let published = null;
  const hour = 3600 * 1000;
  let why = await told(2000, 50 * hour, "minute");
  assert(why.includes("first saw it 2s later"), `the detail does not say when the desk first saw it: "${why}"`);
  assert(why.includes(`inside the ${nf0.format(limit)}-hour age limit`), `the detail misreads the age limit: "${why}"`);
  assert(!why.includes("already old news"), `the detail calls a 2-second-old record old news: "${why}"`);
  why = await told(60 * hour, 75 * hour, "date");
  assert(
    why.includes(`inside the ${nf0.format(limit + 24)}-hour age limit`),
    `the detail leaves out the day of slack a date-only stamp gets: "${why}"`,
  );
  for (const stamp of ["2026-12-08T00:00:00Z", "2026-12-08T05:00:00Z"]) {
    why = await told(60 * hour, 75 * hour, "date", stamp);
    assert(why.includes("filed on 2026-12-08,"), `the detail names the wrong day for the date stamp ${stamp}: "${why}"`);
    assert(published === "2026-12-08, a date with no time", `the date stamp ${stamp} is published as "${published}"`);
  }
}

/** The text of the open detail's fact with this label; null when there is none. */
async function factText(page, label) {
  return page.$$eval(
    "#detail-body .fact",
    (els, name) => {
      const fact = els.find((el) => el.querySelector("dt").textContent === name);
      return fact ? fact.querySelector("dd").textContent : null;
    },
    label,
  );
}

/** An insider buy's filing lag counts from its first purchase, or from a later one when the filer
 * marked the first as reported early: when the trades span several days, the detail names the one
 * it counts from. */
async function filedLagNamesItsStart(page) {
  const button = page.locator("#sig-body tr button.open").first();
  const id = await button.evaluate((el) => el.closest("tr").dataset.key);
  const isDetail = (url) => isApi(url, `/api/signals/${id}`);
  const filed = async (dates) => {
    const rewrite = async (route) => {
      const response = await route.fetch();
      const data = await response.json();
      const details = { ...(data.details || {}), business_days_to_file: 9, late: true, counted_from: null, ...dates };
      await route.fulfill({ response, json: { ...data, kind: "insider_buy", details } });
    };
    await page.route(isDetail, rewrite);
    try {
      await button.focus();
      await page.keyboard.press("Enter");
      await detailOpen(page);
      const text = await factText(page, "Filed");
      await page.keyboard.press("Escape");
      await detailClosed(page);
      return text;
    } finally {
      await page.unroute(isDetail, rewrite);
    }
  };
  const cases = [
    [{ first_tx_date: "2026-11-30", last_tx_date: "2026-12-10" }, "9 business days after the first trade, late"],
    [
      { first_tx_date: "2026-11-30", last_tx_date: "2026-12-10", counted_from: "2026-12-02" },
      "9 business days after the purchase of 2026-12-02, late",
    ],
    [{ first_tx_date: "2026-12-01", last_tx_date: "2026-12-01", counted_from: "2026-12-01" }, "9 business days after the trade, late"],
  ];
  for (const [dates, expected] of cases) {
    const text = await filed(dates);
    assert(text === expected, `traded ${dates.first_tx_date} to ${dates.last_tx_date}, the detail says "${text}"`);
  }
}

/** A Senate report lists its rows in reverse: the rows table numbers them as the report does (the
 * number the signal's key and "row N" use), not by listing order, and marks the signal's own row. */
async function rowsNumberedAsTheReport(page) {
  const button = page.locator("#sig-body tr button.open").first();
  const id = await button.evaluate((el) => el.closest("tr").dataset.key);
  const isDetail = (url) => isApi(url, `/api/signals/${id}`);
  const report = "0e2e0000-0000-4000-8000-000000000001";
  const row = (seq, number, ticker) => ({
    seq, row: number, tx_code: "sale_full", direction: "sell", disposition: "kept", kill_reason: null,
    kill_reason_label: null, actor: null, ticker, asset_name: `${ticker} sample stock`, tx_date: "2026-05-04",
    shares: null, price: null, value: null, amount_min: 15001, amount_max: 50000, owner: "self",
  });
  const rewrite = async (route) => {
    const response = await route.fetch();
    const data = await response.json();
    const details = { chamber: "senate", report_id: report, row: "2", tx_type: "sale_full", owner: "self" };
    const filing = { id: 1, source: "senate_ptr", ext_id: report, url: data.official_url, published_at: data.published_at };
    await route.fulfill({
      response,
      json: { ...data, kind: "congress_trade", details, filings: [{ ...filing, rows: [row(1, "2", "SMPLA"), row(2, "1", "SMPLB")] }] },
    });
  };
  await page.route(isDetail, rewrite);
  try {
    await button.focus();
    await page.keyboard.press("Enter");
    await detailOpen(page);
    const shown = await page.$$eval("#detail-body .rows-table tbody tr", (trs) =>
      trs.map((tr) => ({
        number: tr.querySelector('[data-label="#"]').textContent.trim(),
        marked: tr.hasAttribute("data-signal-row"),
        verdict: tr.querySelector('[data-label="Verdict"]').textContent,
      })),
    );
    assert(shown.length === 2, `${shown.length} rows shown for a report of 2`);
    const numbers = shown.map((r) => r.number).join(", ");
    assert(numbers === "2, 1", `the rows are numbered ${numbers}, not as the report numbers them (2, 1)`);
    assert(shown[0].marked && !shown[1].marked, "the row marked is not the signal's row 2");
    assert(shown[0].verdict.includes("This signal's row"), `the signal's row reads "${shown[0].verdict}"`);
    await page.keyboard.press("Escape");
    await detailClosed(page);
  } finally {
    await page.unroute(isDetail, rewrite);
  }
}

/** A signal whose own brief was withdrawn before it went out, superseded by a stronger signal on
 * the subject, is suppressed as a duplicate: the detail tells that from the brief's own reason,
 * not as a repeat the subject's earlier brief held back. */
async function supersededBriefToldFromItsAlert(page) {
  const button = page.locator("#sig-body tr button.open").first();
  const id = await button.evaluate((el) => el.closest("tr").dataset.key);
  const isDetail = (url) => isApi(url, `/api/signals/${id}`);
  const reason = "superseded by a stronger signal on SMPL (signal 999, score 98)";
  const rewrite = async (route) => {
    const response = await route.fetch();
    const data = await response.json();
    const alert = {
      id: 999, signal_id: data.id, kind: data.kind, kind_label: data.kind_label, subject: data.subject,
      score: 85, lines: ["a brief that never went out"], created_at: data.created_at, delivered_at: null,
      channel: null, delivery_error: null, attempts: 0, status: "withdrawn",
      status_reason: `withdrawn before it was sent: ${reason}`, official_url: data.official_url,
    };
    await route.fulfill({
      response,
      json: { ...data, status: "suppressed", score: 85, kill_reason: "duplicate_recent_alert", alert },
    });
  };
  await page.route(isDetail, rewrite);
  try {
    await button.focus();
    await page.keyboard.press("Enter");
    await detailOpen(page);
    const why = await page.$$eval("#detail-body .dt-verdict .dt-why", (els) => els.map((el) => el.textContent).join(" "));
    await page.keyboard.press("Escape");
    await detailClosed(page);
    assert(why.includes("Its own brief was written"), `the detail does not say the signal's own brief was written: "${why}"`);
    assert(why.includes(`withdrawn before it was sent: ${reason}.`), `the detail leaves out the brief's own reason: "${why}"`);
    assert(!why.includes("no second brief went out"), `the detail tells a superseded signal as a repeat: "${why}"`);
  } finally {
    await page.unroute(isDetail, rewrite);
  }
}

/** A duplicate is held back at a score that passed, but scored again once it is old news it stays
 * held back whatever it scores: the detail calls the score at or above the threshold only when it
 * is, as CONVERGENCE judges it (neither number rounded, a veto failing it whatever the threshold),
 * and a superseded signal states the rule without claiming a brief on the subject went out. */
async function heldBackScoreToldAsItIs(page) {
  const button = page.locator("#sig-body tr button.open").first();
  const id = await button.evaluate((el) => el.closest("tr").dataset.key);
  const isDetail = (url) => isApi(url, `/api/signals/${id}`);
  const reason = "superseded by a stronger signal on SMPL (signal 999, score 98)";
  const veto = "the market was dissolved (sample)";
  const repeat = "held back as a repeat of another signal on the same subject inside";
  const cases = [
    { score: 63, superseded: true, says: "Scored again later: 63, below the threshold of 80." },
    { score: 80, superseded: true, says: "Scored 80, at or above the threshold of 80." },
    { score: 0, veto, superseded: false, says: `Scored again later: 0, below the threshold of 80, vetoed: ${veto}.` },
    // CONVERGENCE_THRESHOLD takes 79.4: a 79 does not clear it, whatever the two round to
    { score: 79, threshold: 79.4, superseded: true, says: "Scored again later: 79, below the threshold of 79.4." },
    { score: 79, threshold: 79.4, superseded: false, says: `Scored again later: 79, below the threshold of 79.4. It was ${repeat}` },
    { score: 79.5, threshold: 79.4, superseded: false, says: `Scored 79.5, at or above the threshold of 79.4, but it was ${repeat}` },
    { score: 0, threshold: 0, veto, superseded: false, says: `Scored again later: 0, vetoed: ${veto}, which fails a signal whatever the threshold.` },
  ];
  let shown = cases[0];
  const rewrite = async (route) => {
    const response = await route.fetch();
    const data = await response.json();
    const alert = {
      id: 999, signal_id: data.id, kind: data.kind, kind_label: data.kind_label, subject: data.subject,
      score: 85, lines: ["a brief that never went out"], created_at: data.created_at, delivered_at: null,
      channel: null, delivery_error: null, attempts: 0, status: "withdrawn",
      status_reason: `withdrawn before it was sent: ${reason}`, official_url: data.official_url,
    };
    await route.fulfill({
      response,
      json: {
        ...data, status: "suppressed", score: shown.score, threshold: shown.threshold ?? 80, veto: shown.veto || null,
        kill_reason: "duplicate_recent_alert", alert: shown.superseded ? alert : null,
      },
    });
  };
  await page.route(isDetail, rewrite);
  try {
    for (const one of cases) {
      shown = one;
      await button.focus();
      await page.keyboard.press("Enter");
      await detailOpen(page);
      const why = await page.$$eval("#detail-body .dt-verdict .dt-why", (els) => els.map((el) => el.textContent).join(" "));
      const thr = await page.$eval("#detail-body .dt-thr", (el) => el.textContent);
      await page.keyboard.press("Escape");
      await detailClosed(page);
      const threshold = one.threshold ?? 80;
      const which = `${one.superseded ? "a superseded signal" : "a repeat"} scored ${one.score} against ${threshold}${one.veto ? ", vetoed" : ""}`;
      assert(why.includes(one.says), `${which}: the detail does not say "${one.says}": "${why}"`);
      assert(thr === `threshold ${threshold}`, `${which}: the detail heads it "${thr}"`);
      if (one.veto || one.score < threshold) assert(!why.includes("at or above"), `${which}: the detail calls it at or above the threshold: "${why}"`);
      if (one.superseded) {
        assert(why.includes(`withdrawn before it was sent: ${reason}.`), `${which}: the detail leaves out the brief's own reason: "${why}"`);
        assert(
          why.includes("Of two briefs on one subject that have not gone out, only the stronger may be sent."),
          `${which}: the detail does not state the rule: "${why}"`,
        );
        assert(!/\b(?:goes|went) out\b/.test(why), `${which}: the detail claims a brief on the subject went out: "${why}"`);
      } else {
        assert(why.includes(repeat), `${which}: the detail does not say why it was held back: "${why}"`);
      }
    }
  } finally {
    await page.unroute(isDetail, rewrite);
  }
}

/** A repeat held back by a brief that was then withdrawn before it was sent: the holding signal
 * was re-scored under the threshold, and the repeat, old news by then, stays held back at 85. No
 * brief on the subject went out, and the signal's own record does not say which brief held it back,
 * so neither its sentence nor its recorded reason may claim one went out (R8M-03). */
async function repeatClaimsNoBriefWentOut(page) {
  const button = page.locator("#sig-body tr button.open").first();
  const id = await button.evaluate((el) => el.closest("tr").dataset.key);
  const isDetail = (url) => isApi(url, `/api/signals/${id}`);
  const label = ((await api("/api/rubric")).kill_reasons || {}).duplicate_recent_alert;
  assert(typeof label === "string" && label.trim(), "the rubric view names no reason for duplicate_recent_alert");
  const rewrite = async (route) => {
    const response = await route.fetch();
    const data = await response.json();
    await route.fulfill({
      response,
      json: {
        ...data, status: "suppressed", score: 85, threshold: 80, veto: null, kill_reason: "duplicate_recent_alert",
        kill_reason_label: label, alert: null,
      },
    });
  };
  await page.route(isDetail, rewrite);
  try {
    await button.focus();
    await page.keyboard.press("Enter");
    await detailOpen(page);
    const why = await page.$$eval("#detail-body .dt-verdict .dt-why", (els) => els.map((el) => el.textContent).join(" "));
    await page.keyboard.press("Escape");
    await detailClosed(page);
    const says = "Scored 85, at or above the threshold of 80, but it was held back as a repeat of another signal on the same subject inside";
    assert(why.includes(says), `the detail does not state the rule: "${why}"`);
    assert(why.includes(`Recorded reason: ${label}`), `the detail leaves out the recorded reason: "${why}"`);
    const claim = /\b(?:goes|went|gone) out\b|\bbriefed\b|second brief|\bsent\b|\bdelivered\b/i;
    assert(!claim.test(why), `the detail claims a brief on the subject went out: "${why}"`);
    assert(!claim.test(label), `the recorded reason claims a brief on the subject went out: "${label}"`);
  } finally {
    await page.unroute(isDetail, rewrite);
  }
}

// --- 5. a slow answer never paints over a later choice -------------------------------------------
async function slowWindowAnswerIsDropped(page) {
  const current = await checkedWindow(page);
  const scanned = {};
  for (const key of WINDOWS) scanned[key] = n(((await api(`/api/overview?window=${key}`)).funnel || {}).scanned);
  // The window chosen last has a fixed start where possible, so its numbers hold still.
  const others = ["session", "all", "24h", "7d", "30d"].filter((key) => key !== current);
  const chosen = others[0];
  const slow = others.find((key) => key !== chosen && scanned[key] !== scanned[chosen]);
  assert(slow, "every window shows the same numbers on this desk, so a stale answer could not be told apart");
  const isSlow = (url) => isApi(url, "/api/overview") && url.searchParams.get("window") === slow;
  const hold = async (route) => {
    await sleep(2500);
    await route.continue();
  };
  await page.route(isSlow, hold);
  try {
    await Promise.all([
      page.waitForResponse((r) => isSlow(new URL(r.url())), { timeout: 15000 }),
      page.click(windowLabel(slow)).then(() => page.click(windowLabel(chosen))),
    ]);
    await page.waitForTimeout(300);
    const checked = await checkedWindow(page);
    assert(checked === chosen, `${chosen} was chosen last, but ${checked} is checked after the slow ${slow} answer`);
    await deskMatches(page, chosen, 1);
  } finally {
    await page.unroute(isSlow, hold);
  }
}

/** Over all time, so the newest 500 records of every source hold fewer Senate rows than the Senate list. */
async function slowTapeAnswerIsDropped(page) {
  await chooseWindow(page, "all");
  const senate = (await api(`/api/tape?limit=${TAPE_LIMIT}&source=senate_ptr`)).items;
  const mixed = (await api(`/api/tape?limit=${TAPE_LIMIT}`)).items.filter((r) => r.source === "senate_ptr");
  assert(senate.length > mixed.length, "the newest records hold every Senate row, so a stale tape could not be told apart");
  const isSlow = (url) => isApi(url, "/api/tape") && !url.searchParams.has("source");
  const hold = async (route) => {
    await sleep(3000);
    await route.continue();
  };
  const restoreToken = await bumpToken(page);
  await page.route(isSlow, hold);
  try {
    await page.waitForRequest((r) => isSlow(new URL(r.url())), { timeout: 15000 });
    await Promise.all([
      page.waitForResponse((r) => isSlow(new URL(r.url())), { timeout: 15000 }),
      page.selectOption("#tape-source", "senate_ptr"),
    ]);
    await page.waitForTimeout(300);
    const seen = await page.evaluate(() => ({
      source: document.getElementById("tape-source").value,
      rows: document.querySelectorAll("#tape-body tr").length,
      count: document.getElementById("tape-count").textContent,
      names: [...new Set([...document.querySelectorAll("#tape-body .src-name")].map((el) => el.textContent))],
    }));
    assert(seen.source === "senate_ptr", `the source filter reads "${seen.source}"`);
    assert(seen.names.length === 1 && seen.names[0] === "Senate PTR", `the Senate tape shows rows from ${seen.names.join(", ")}`);
    const rows = Math.min(TAPE_PAGE, senate.length);
    assert(seen.rows === rows, `${seen.rows} Senate rows shown, ${rows} expected`);
    const total = `${count(senate.length)} of ${count(senate.length)} in this window`;
    assert(seen.count.startsWith(total), `the tape count reads "${seen.count}" for the Senate list ("${total}")`);
  } finally {
    await page.unroute(isSlow, hold);
    await restoreToken();
  }
  await page.selectOption("#tape-source", "");
  await page.waitForFunction(() => new Set([...document.querySelectorAll("#tape-body .src-name")].map((el) => el.textContent)).size > 1, null, {
    timeout: 15000,
  });
}

async function slowSignalsAnswerIsDropped(page) {
  await chooseWindow(page, "all");
  const all = (await api(`/api/signals?limit=${SIGNALS_LIMIT}&backfill=true`)).items;
  const current = all.filter((s) => s.is_backfill !== true);
  assert(all.length > current.length, "no history signals on this desk, so a stale list could not be told apart");
  const isSlow = (url) => isApi(url, "/api/signals") && !url.searchParams.has("backfill");
  const hold = async (route) => {
    await sleep(3000);
    await route.continue();
  };
  const restoreToken = await bumpToken(page);
  await page.route(isSlow, hold);
  try {
    await page.waitForRequest((r) => isSlow(new URL(r.url())), { timeout: 15000 });
    await Promise.all([page.waitForResponse((r) => isSlow(new URL(r.url())), { timeout: 15000 }), page.check("#sig-history")]);
    await page.waitForTimeout(300);
    const seen = await page.evaluate(() => ({
      history: document.getElementById("sig-history").checked,
      rows: document.querySelectorAll("#sig-body tr").length,
    }));
    assert(seen.history, "the history box came unticked");
    assert(seen.rows === all.length, `${seen.rows} signals shown with history, ${all.length} expected`);
  } finally {
    await page.unroute(isSlow, hold);
    await restoreToken();
  }
  await page.uncheck("#sig-history");
  await page.waitForFunction((want) => document.querySelectorAll("#sig-body tr").length === want, current.length, { timeout: 15000 });
}

// --- 6. a refused view is asked for again --------------------------------------------------------
async function refusedViewIsRetried(page) {
  const isTape = (url) => isApi(url, "/api/tape");
  let refusals = 0;
  const refuse = async (route) => {
    if (refusals < 2) {
      refusals += 1;
      await route.fulfill({ status: 500, contentType: "text/plain", body: "Internal Server Error" });
    } else {
      await route.continue();
    }
  };
  page.outage = true;
  // The token changes once and then holds still: the second try must come from the failure alone.
  const restoreToken = await bumpToken(page);
  await page.route(isTape, refuse);
  try {
    await page.waitForSelector('#conn[data-state="partial"]', { timeout: 15000 });
    const partial = await page.evaluate(() => ({
      note: document.getElementById("tape-note").hidden ? "" : document.getElementById("tape-note").textContent,
      detail: document.getElementById("conn-detail").textContent,
      bar: document.getElementById("connbar").hidden ? "" : document.getElementById("connbar-text").textContent,
      rows: document.querySelectorAll("#tape-body tr").length,
      others: [...document.querySelectorAll(".pnote")].filter((el) => !el.hidden && el.id !== "tape-note").map((el) => el.id),
    }));
    assert(partial.note.startsWith("Not refreshed: the desk answered 500."), `the tape's note reads "${partial.note}"`);
    assert(partial.detail.includes("the tape did not refresh"), `the masthead says "${partial.detail}"`);
    assert(partial.bar.startsWith("Part of the desk did not refresh"), `the connection notice reads "${partial.bar}"`);
    assert(partial.rows > 0, "the tape dropped what it showed when the refresh was refused");
    assert(!partial.others.length, `notes on panels that did refresh: ${partial.others.join(", ")}`);
    await page.waitForSelector('#conn[data-state="live"]', { timeout: 20000 });
    const after = await page.evaluate(() => ({
      note: !document.getElementById("tape-note").hidden,
      bar: !document.getElementById("connbar").hidden,
    }));
    assert(refusals === 2, `the tape was refused ${refusals} time(s) before the page went live again`);
    assert(!after.note && !after.bar, "a note stayed up after the tape refreshed");
  } finally {
    await page.unroute(isTape, refuse);
    await restoreToken();
    page.outage = false;
  }
}

/** A rubric the desk cannot serve comes back as an answer that says why (200 with an error), never
 * as a rubric: on a page that has not loaded it yet, the panel says it could not be loaded and why,
 * the masthead names the rubric, the next poll asks again without the desk changing, and the panel
 * fills in once the desk serves the rubric. */
async function unusableRubricIsARefusal(browser) {
  const { context, page } = await newPage(browser, "rubric refused");
  const problem = "insider_buy.logo is binary data (!!binary), which JSON cannot carry (the terminal serves the rubric as JSON)";
  const isRubric = (url) => isApi(url, "/api/rubric");
  let asked = 0;
  const refuse = async (route) => {
    asked += 1;
    await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ error: problem }) });
  };
  await page.route(isRubric, refuse);
  try {
    await page.goto(`${BASE}/`, { waitUntil: "domcontentloaded" });
    await page.waitForSelector('#conn[data-state="partial"]', { timeout: 20000 });
    const refused = await page.evaluate(() => ({
      note: document.getElementById("rubric-note").hidden ? "" : document.getElementById("rubric-note").textContent,
      detail: document.getElementById("conn-detail").textContent,
      bar: document.getElementById("connbar").hidden ? "" : document.getElementById("connbar-text").textContent,
      shown: document.getElementById("rubric-body").childElementCount,
      rows: document.querySelectorAll("#tape-body tr").length,
      others: [...document.querySelectorAll(".pnote")].filter((el) => !el.hidden && el.id !== "rubric-note").map((el) => el.id),
    }));
    assert(refused.note.startsWith(`Could not be loaded: ${problem}.`), `the rubric's note reads "${refused.note}"`);
    assert(refused.detail.includes("the rubric did not refresh"), `the masthead says "${refused.detail}"`);
    assert(refused.bar.includes(`the rubric (${problem})`), `the connection notice reads "${refused.bar}"`);
    assert(refused.shown === 0, "the rubric panel shows something from an answer that refused the rubric");
    assert(refused.rows > 0, "the tape is empty while only the rubric was refused");
    assert(!refused.others.length, `notes on panels that did load: ${refused.others.join(", ")}`);
    const before = asked;
    for (let waited = 0; asked === before && waited < 15000; waited += 250) await sleep(250);
    assert(asked > before, `the rubric was not asked for again within 15 s of its refusal (asked ${asked} time(s))`);
    await page.unroute(isRubric, refuse);
    await page.waitForSelector('#conn[data-state="live"]', { timeout: 20000 });
    await page.waitForSelector("#rubric-body table", { state: "attached", timeout: 10000 });
    const after = await page.evaluate(() => ({
      note: !document.getElementById("rubric-note").hidden,
      bar: !document.getElementById("connbar").hidden,
    }));
    assert(!after.note && !after.bar, "a note stayed up after the desk served the rubric");
  } finally {
    await context.close();
  }
}

// --- 7. hostile strings stay text ----------------------------------------------------------------
let poisoned = 0;

/** An API answer with every outside string replaced by numbered hostile markup and every address
 * by a script link. Ids, enum codes, times and the bots' own names are left as they are. */
function poison(value, key = "", owner = "") {
  if (Array.isArray(value)) return value.map((v) => poison(v, key, owner));
  if (value && typeof value === "object") {
    return Object.fromEntries(Object.entries(value).map(([k, v]) => [k, poison(v, k, key)]));
  }
  if (typeof value !== "string") return value;
  if (key === "url" || key.endsWith("_url")) return SCRIPT_LINK;
  if (KEEP_KEYS.has(key) || TIME_KEY.test(key) || (owner === "bots" && key === "name")) return value;
  poisoned += 1;
  return `${HOSTILE}${poisoned}`;
}

async function hostileStringsStayText(browser) {
  const { context, page } = await newPage(browser, "hostile data");
  const now = new Date().toISOString();
  const planted = [
    ["x-script", SCRIPT_LINK, HOSTILE],
    ["x-outside", OUTSIDE_HTTP, HOSTILE],
    ["x-official", OFFICIAL, HOSTILE],
    ["x-bidi", OFFICIAL, BIDI_NAME],
  ].map(([id, url, actor]) => ({
    id,
    at: now,
    published_at: now,
    source: "form4",
    source_label: HOSTILE,
    actor,
    subject: HOSTILE,
    subject_name: HOSTILE,
    form_type: "4",
    disposition: "killed",
    reason: "f4_sale",
    reason_label: HOSTILE,
    rows: 1,
    kept_rows: 0,
    url,
    is_backfill: false,
  }));
  await page.route(
    (url) => url.origin === BASE && url.pathname.startsWith("/api/") && url.pathname !== "/api/state",
    async (route) => {
      const response = await route.fetch();
      const data = poison(await response.json());
      const path = new URL(route.request().url()).pathname;
      if (path === "/api/tape") data.items = [...planted, ...data.items];
      if (path === "/api/overview") {
        const form4 = (data.sources || []).find((src) => src.key === "form4");
        if (form4 && form4.lag_days) form4.lag_days.max = 8770; // one trade dated 24 years before its filing
      }
      await route.fulfill({ response, json: data });
    },
  );
  try {
    await openDesk(page);
    await page.waitForSelector('#tape-body tr[data-key="x-official"]', { timeout: 10000 });
    await page.locator("#sig-body tr button.open").first().focus();
    await page.keyboard.press("Enter");
    await detailOpen(page);
    const seen = await page.evaluate(
      ([hostile, controls]) => {
        const row = (key) => document.querySelector(`#tape-body tr[data-key="${key}"]`);
        const official = row("x-official").querySelector(".c-link a");
        const has = (id) => document.getElementById(id).textContent.includes(hostile);
        const wide = (el) => el.scrollWidth > el.clientWidth + 1;
        const bidi = new RegExp(controls);
        return {
          owned: window.__owned,
          handlers: [...document.querySelectorAll("*")]
            .filter((el) => [...el.attributes].some((a) => /^on/i.test(a.name)))
            .map((el) => el.tagName.toLowerCase()),
          injected: document.querySelectorAll("main :is(img, svg, script, iframe), dialog :is(img, svg, script, iframe)").length,
          badLinks: [...document.querySelectorAll("a[href]")].filter((a) => !/^https?:$/.test(new URL(a.href).protocol)).length,
          scriptLink: row("x-script").querySelectorAll(".c-link a").length,
          outsideLink: row("x-outside").querySelectorAll(".c-link a").length,
          official: official ? { href: official.href, target: official.target, rel: official.rel } : null,
          bidiName: row("x-bidi").querySelector(".c-who").textContent,
          bidiAnywhere:
            bidi.test(document.body.textContent) ||
            [...document.querySelectorAll("[title], [aria-label]")].some((el) =>
              bidi.test(`${el.getAttribute("title") || ""}${el.getAttribute("aria-label") || ""}`),
            ),
          text: {
            tape: row("x-script").querySelector(".c-who").textContent.includes(hostile),
            funnel: has("src-body"),
            bots: has("botlist"),
            signals: has("sig-body"),
            briefs: has("brieflist"),
            "why things die": has("kill-body"),
            "paper ledger": has("paper-body"),
            "whale list": has("whale-body"),
            "how scoring works": has("rubric-body"),
            detail: has("detail-body"),
          },
          pageWidth: document.documentElement.scrollWidth,
          viewport: window.innerWidth,
          wide: [...document.querySelectorAll(".panel, .scroller, #detail-body")].filter(wide).map((el) => el.id || el.className),
          ticks: [...document.querySelectorAll("#laglist .lag-axis")].map((el) => el.querySelectorAll(".ax").length),
          beyond: Boolean(document.querySelector('#laglist li[data-source="form4"].has-beyond')),
        };
      },
      [HOSTILE, BIDI_CONTROLS.source],
    );
    assert(seen.owned === undefined, `a hostile string ran as script (window.__owned = ${seen.owned})`);
    assert(!seen.handlers.length, `event-handler attributes on: ${seen.handlers.join(", ")}`);
    assert(seen.injected === 0, `${seen.injected} element(s) built from hostile markup`);
    assert(seen.badLinks === 0, `${seen.badLinks} link(s) that are not http(s)`);
    assert(seen.scriptLink === 0, "a javascript: address became a link");
    assert(seen.outsideLink === 0, "a plain-http address to another host became a link");
    assert(seen.official && seen.official.href === OFFICIAL, "an https official record lost its link");
    const { target, rel } = seen.official;
    assert(target === "_blank" && rel === "noopener noreferrer", `the official link has target "${target}", rel "${rel}"`);
    assert(!BIDI_CONTROLS.test(seen.bidiName) && seen.bidiName.includes("Sample"), `the override name reads "${seen.bidiName}"`);
    assert(!seen.bidiAnywhere, "a direction control reached the page");
    const missing = Object.entries(seen.text)
      .filter(([, shown]) => !shown)
      .map(([where]) => where);
    assert(!missing.length, `the hostile text is not shown as text in: ${missing.join(", ")}`);
    assert(seen.pageWidth <= seen.viewport, `long text made the page ${seen.pageWidth}px wide in a ${seen.viewport}px window`);
    assert(!seen.wide.length, `long text runs out sideways in: ${seen.wide.join(", ")}`);
    assert(seen.ticks.length && seen.ticks.every((t) => t <= 8), `lag axes with ${seen.ticks.join(", ")} ticks`);
    assert(seen.beyond, "an 8,770-day lag is not marked past the end of the axis");
  } finally {
    await context.close();
  }
}

// --- 8. odd values: a dash for what is missing, a true minus sign for what is below zero ---------
const MINUS = "−";
const isIdKey = (key) => key === "id" || key.endsWith("_id");
const RAW_VALUE = /\b(?:null|undefined|NaN|Infinity)\b|Invalid Date|\[object/;
const HYPHEN_SIGN = /\$-|-\$|(?:^|[\s(/])-\d/; // $-5.95, -$5.95, score -89

/** An answer with every value but its ids set to null, as a store with gaps could send it. */
function blank(value, key = "") {
  if (Array.isArray(value)) return value.map((v) => blank(v, key));
  if (value && typeof value === "object") return Object.fromEntries(Object.entries(value).map(([k, v]) => [k, blank(v, k)]));
  return isIdKey(key) ? value : null;
}

/** An answer with every number but its ids below zero: a loss, a refund, a misread row. */
function negate(value, key = "") {
  if (Array.isArray(value)) return value.map((v) => negate(v, key));
  if (value && typeof value === "object") return Object.fromEntries(Object.entries(value).map(([k, v]) => [k, negate(v, k)]));
  return typeof value === "number" && !isIdKey(key) ? -Math.abs(value) - 1.5 : value;
}

/** Every piece of text on the page (each text node, title and aria-label), with every API answer
 * rewritten and the first signal's detail open. The briefs (shown exactly as they were sent) and
 * the raw record (as stored) are left out. */
async function rewrittenDeskText(browser, label, rewrite) {
  const { context, page } = await newPage(browser, label);
  await page.route(
    (url) => url.origin === BASE && url.pathname.startsWith("/api/") && url.pathname !== "/api/state",
    async (route) => {
      const response = await route.fetch();
      await route.fulfill({ response, json: rewrite(await response.json()) });
    },
  );
  try {
    await openDesk(page);
    await page.locator("#sig-body tr button.open").first().focus();
    await page.keyboard.press("Enter");
    await detailOpen(page);
    return await page.evaluate(() => {
      const stored = (el) => Boolean(el.closest(".brief-lines, .raw, script"));
      const out = [];
      const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
      for (let node = walker.nextNode(); node; node = walker.nextNode()) {
        if (!stored(node.parentElement) && node.data.trim()) out.push(node.data.trim());
      }
      for (const el of document.querySelectorAll("[title], [aria-label]")) {
        if (!stored(el)) out.push(...["title", "aria-label"].map((name) => el.getAttribute(name) || "").filter(Boolean));
      }
      return out;
    });
  } finally {
    await context.close();
  }
}

/** The first text that matches, cut to the neighbourhood of the match. */
function firstMatch(texts, pattern) {
  for (const text of texts) {
    const match = text.match(pattern);
    if (match) return text.slice(Math.max(0, match.index - 40), match.index + 30);
  }
  return null;
}

async function oddValuesReadHonestly(browser) {
  const blanked = await rewrittenDeskText(browser, "missing values", blank);
  const raw = firstMatch(blanked, RAW_VALUE);
  assert(!raw, `a missing value leaks into the page: "${raw}"`);
  const negated = await rewrittenDeskText(browser, "negative values", negate);
  const hyphen = firstMatch(negated, HYPHEN_SIGN);
  assert(!hyphen, `a hyphen stands in for a minus sign: "${hyphen}"`);
  assert(negated.some((text) => text.includes(`${MINUS}$`)), "no negative amount on the page carries a true minus sign");

  const { context, page } = await newPage(browser, "formats");
  try {
    await page.goto(`${BASE}/`, { waitUntil: "domcontentloaded" });
    const formats = await page.evaluate(async () => {
      const f = await import("/static/js/format.js");
      const noon = "2026-12-11T17:00:00Z";
      return [
        ["usd(1250000)", f.usd(1250000), "$1,250,000"],
        ["usd(-101.5)", f.usd(-101.5), "−$101.50"],
        ["usdSigned(-3.2)", f.usdSigned(-3.2), "−$3.20"],
        ["price(-5.95)", f.price(-5.95), "−$5.95"],
        ["price(1234.5)", f.price(1234.5), "$1,234.50"],
        ["price(0.4)", f.price(0.4), "$0.40"],
        ["price(0.4567)", f.price(0.4567), "$0.4567"],
        ["price(0.0045)", f.price(0.0045), "$0.0045"],
        ["price(0.005)", f.price(0.005), "$0.005"],
        ["price(-0.0045)", f.price(-0.0045), "−$0.0045"],
        ["price(Infinity)", f.price(Infinity), "—"],
        ["usd(1e300)", f.usd(1e300), "—"],
        ["usdSigned(-1e300)", f.usdSigned(-1e300), "—"],
        ["int(1e300)", f.int(1e300), "—"],
        ["score(-89)", f.score(-89), "−89"],
        ["int(-91.5)", f.int(-91.5), "−91"],
        ["int(-0.3)", f.int(-0.3), "0"],
        ["pct(-0.01)", f.pct(-0.01), "0.0%"],
        ["outcomePrice(-2.133)", f.outcomePrice(-2.133), "−2.133"],
        ["range(1000001, 5000000)", f.range(1000001, 5000000), "$1,000,001–$5,000,000"],
        ["int(null)", f.int(null), "—"],
        ["score(undefined)", f.score(undefined), "—"],
        ["price(NaN)", f.price(NaN), "—"],
        ["etStamp(noon)", f.etStamp(noon), "2026-12-11 12:00 EST"],
        ["eventDate(2026-12-11)", f.eventDate("2026-12-11"), "2026-12-11"],
        ["etStamp(garbage)", f.etStamp("not a time"), "—"],
      ].filter(([, got, want]) => got !== want);
    });
    assert(!formats.length, `format.js: ${formats.map(([call, got, want]) => `${call} gave "${got}", not "${want}"`).join("; ")}`);
  } finally {
    await context.close();
  }
}

// --- 9. Trusted Types ----------------------------------------------------------------------------
async function htmlSinksThrow(browser) {
  const { context, page } = await newPage(browser, "trusted types", { watch: false });
  try {
    await page.goto(`${BASE}/`, { waitUntil: "domcontentloaded" });
    const result = await page.evaluate(() => {
      // Each name is put together at run time, the way a sink can hide from a source scan.
      const html = "<b>x</b>";
      const name = (...parts) => parts.join("");
      const holder = document.createElement("div");
      holder.append(document.createElement("span"));
      const sinks = {
        innerHTML: () => {
          document.createElement("div")[name("inner", "HTML")] = html;
        },
        outerHTML: () => {
          holder.firstChild[name("outer", "HTML")] = html;
        },
        insertAdjacentHTML: () => holder[name("insertAdjacent", "HTML")]("beforeend", html),
        srcdoc: () => {
          document.createElement("iframe")[name("src", "doc")] = html;
        },
        "script text": () => {
          document.createElement("script")[name("te", "xt")] = "window.__owned = 5";
        },
        DOMParser: () => new DOMParser()[name("parseFrom", "String")](html, "text/html"),
        createContextualFragment: () => document.createRange()[name("createContextual", "Fragment")](html),
      };
      const out = {};
      for (const [sink, run] of Object.entries(sinks)) {
        try {
          run();
          out[sink] = "accepted the string";
        } catch (err) {
          out[sink] = err instanceof TypeError ? "blocked" : `threw ${err.name}`;
        }
      }
      return out;
    });
    const open = Object.entries(result).filter(([, outcome]) => outcome !== "blocked");
    assert(!open.length, `HTML sinks not blocked: ${open.map(([sink, outcome]) => `${sink} ${outcome}`).join(", ")}`);
  } finally {
    await context.close();
  }
}

// --- 10. the first load while the desk cannot be reached -----------------------------------------
async function waitingBeforeFirstAnswer(browser) {
  const { context, page } = await newPage(browser, "first load offline");
  const blocked = (url) => url.origin === BASE && url.pathname.startsWith("/api/");
  const refuse = (route) => route.abort("connectionrefused");
  page.outage = true;
  await page.route(blocked, refuse);
  try {
    await page.goto(`${BASE}/`, { waitUntil: "domcontentloaded" });
    await page.waitForSelector('#conn[data-state="offline"]', { timeout: 15000 });
    const filters = "#tape .filters :is(select, input), #signals .filters :is(select, input)";
    const waiting = await page.evaluate((selector) => {
      const notes = [...document.querySelectorAll(".pnote")];
      return {
        notes: notes.length,
        silent: notes.filter((el) => el.hidden || !el.textContent.startsWith("Nothing loaded yet")).map((el) => el.id),
        enabled: [...document.querySelectorAll(selector)].filter((el) => !el.disabled).map((el) => el.id || el.name),
        rows: document.querySelectorAll("#tape-body tr, #sig-body tr, #botlist > li, #brieflist > li").length,
        stagesEmpty: document.getElementById("stages").classList.contains("is-empty"),
        bar: document.getElementById("connbar").hidden ? "" : document.getElementById("connbar-text").textContent,
      };
    }, filters);
    assert(waiting.notes === 10, `${waiting.notes} panel notes; every panel has one`);
    assert(!waiting.silent.length, `panels that do not say nothing has loaded: ${waiting.silent.join(", ")}`);
    assert(!waiting.enabled.length, `filters live before anything loaded: ${waiting.enabled.join(", ")}`);
    assert(waiting.rows === 0, `${waiting.rows} rows before anything loaded`);
    assert(waiting.stagesEmpty, "the funnel's stage cards are not drawn as empty");
    assert(waiting.bar.startsWith("Offline: "), `the connection notice reads "${waiting.bar}"`);
    await page.unroute(blocked, refuse);
    await waitLive(page);
    const after = await page.evaluate(
      (selector) => ({
        notes: [...document.querySelectorAll(".pnote")].filter((el) => !el.hidden).map((el) => el.id),
        disabled: [...document.querySelectorAll(selector)].filter((el) => el.disabled).map((el) => el.id || el.name),
      }),
      filters,
    );
    assert(!after.notes.length, `notes still up once the desk answered: ${after.notes.join(", ")}`);
    assert(!after.disabled.length, `filters still disabled once the desk answered: ${after.disabled.join(", ")}`);
  } finally {
    await context.close();
  }
}

// --- 11. a phone ---------------------------------------------------------------------------------
async function phoneFitsAndScrolls(browser) {
  const { context, page } = await newPage(browser, "phone", { viewport: PHONE });
  await page.route(
    (url) => isApi(url, "/api/overview"),
    async (route) => {
      const response = await route.fetch();
      const data = await response.json();
      for (const bot of data.bots || []) {
        if (bot.name === "form4" && bot.last_run) bot.last_run = { ...bot.last_run, ok: 0, error: LONG_ERROR };
      }
      await route.fulfill({ response, json: data });
    },
  );
  try {
    await openDesk(page);
    await page.waitForSelector('#botlist > li[data-state="failing"] .bot-reason', { timeout: 10000 });
    const seen = await page.evaluate(() => {
      const failing = document.querySelector('#botlist > li[data-state="failing"]');
      const right = (el) => el.getBoundingClientRect().right;
      return {
        pageWidth: document.documentElement.scrollWidth,
        reason: failing.querySelector(".bot-reason").textContent,
        reasonRight: right(failing.querySelector(".bot-reason")),
        labelRight: right(failing.querySelector(".bot-state-label")),
        scrollers: [...document.querySelectorAll(".scroller")].map((el) => ({
          id: el.id,
          overscroll: getComputedStyle(el).overscrollBehaviorY,
          height: el.getBoundingClientRect().height,
        })),
      };
    });
    assert(seen.pageWidth <= PHONE.width, `the phone page is ${seen.pageWidth}px wide`);
    assert(seen.reason.includes("EdgarError"), `the failing bot says "${seen.reason}"`);
    assert(seen.reasonRight <= PHONE.width && seen.labelRight <= PHONE.width, "the failing bot's state runs off the screen");
    const trapping = seen.scrollers.filter((s) => s.overscroll !== "auto").map((s) => s.id);
    assert(!trapping.length, `scrollers that keep the swipe from the page: ${trapping.join(", ")}`);
    const tall = seen.scrollers.filter((s) => s.height > PHONE.height / 2 + 1).map((s) => `${s.id} ${Math.round(s.height)}px`);
    assert(!tall.length, `scrollers taller than half the screen: ${tall.join(", ")}`);
    const underFigures = await cutUnderFigures(page, "#whale-scroll");
    assert(!underFigures.length, `on a phone the whale list's edge runs just under ${underFigures.join(", ")}`);

    await page.locator("#sig-body tr button.open").first().focus();
    await page.keyboard.press("Enter");
    await detailOpen(page);
    const sheet = await page.evaluate(() => {
      const thr = document.querySelector("#detail-body .wf-axis .ax-thr");
      const box = thr && thr.getBoundingClientRect();
      const body = document.getElementById("detail-body");
      return {
        threshold: box && box.width > 0 && box.height > 0 ? thr.textContent : null,
        tag: Boolean(document.querySelector("#detail-kicker .dt-sample")),
        wide: body.scrollWidth > body.clientWidth + 1,
      };
    });
    const demo = (await api("/api/overview?window=session")).demo === true;
    assert(sheet.threshold, "the phone detail shows no score axis with the threshold");
    assert(sheet.tag === demo, `the phone detail ${sheet.tag ? "carries" : "lacks"} the sample tag while demo is ${demo}`);
    assert(!sheet.wide, "the phone detail scrolls sideways");
  } finally {
    await context.close();
  }
}

// --- 12. an outage: stale, then offline, then live again on its own ------------------------------
async function recoversAfterOutage(page) {
  const before = await page.locator("#tape-body tr").count();
  const blocked = (url) => url.origin === BASE && url.pathname.startsWith("/api/");
  const refuse = (route) => route.abort("connectionrefused");
  page.outage = true;
  await page.route(blocked, refuse);
  await page.waitForSelector('#conn[data-state="stale"]', { timeout: 15000 });
  await page.waitForSelector('#conn[data-state="offline"]', { timeout: 45000 });
  const offline = await page.evaluate(() => ({
    bar: !document.getElementById("connbar").hidden,
    text: document.getElementById("connbar-text").textContent,
    rows: document.querySelectorAll("#tape-body tr").length,
  }));
  assert(offline.bar, "no notice while the desk is unreachable");
  assert(offline.text.startsWith("Offline: ") && offline.text.includes("recovers on its own"), `the notice reads "${offline.text}"`);
  assert(offline.rows === before, `the tape went from ${before} to ${offline.rows} rows while offline`);
  await page.unroute(blocked, refuse);
  await page.waitForSelector('#conn[data-state="live"]', { timeout: 45000 });
  page.outage = false;
  const after = await page.evaluate(() => ({
    bar: !document.getElementById("connbar").hidden,
    rows: document.querySelectorAll("#tape-body tr").length,
  }));
  assert(!after.bar, "the notice stayed up after the desk came back");
  assert(after.rows > 0, "the tape is empty after the desk came back");
}

// --- 13. a source whose dated rows are all left out ----------------------------------------------
async function lagNoneCounted(browser) {
  const { context, page } = await newPage(browser, "lag, none counted");
  await page.route(
    (url) => url.origin === BASE && url.pathname === "/api/overview",
    async (route) => {
      const response = await route.fetch();
      const data = await response.json();
      for (const src of data.sources || []) {
        if (src && src.key === "house_ptr") src.lag_days = { n: 0, negative: 1, amended_left_out: 2, limit_days: 45 };
        if (src && src.key === "senate_ptr") src.lag_days = null;
      }
      await route.fulfill({ response, json: data });
    },
  );
  try {
    await openDesk(page);
    await page.waitForFunction(
      () => document.querySelector('#laglist li[data-source="house_ptr"] .lag-unit')?.textContent === "none counted",
      null,
      { timeout: 10000 },
    );
    const seen = await page.evaluate(() => {
      const read = (key) => {
        const li = document.querySelector(`#laglist li[data-source="${key}"]`);
        const vis = li.querySelector(".lag-vis");
        return {
          empty: li.classList.contains("is-empty"),
          big: li.querySelector(".lag-big").textContent,
          unit: li.querySelector(".lag-unit").textContent,
          n: li.querySelector(".lag-n").textContent,
          stats: li.querySelector(".lag-stats").textContent,
          over: li.querySelector(".lag-over").hidden,
          strip: li.querySelector(".lag-strip").childElementCount,
          vis: vis.hidden ? "" : vis.textContent,
          text: li.textContent,
        };
      };
      return { house: read("house_ptr"), senate: read("senate_ptr"), form4: read("form4") };
    });
    const { house, senate, form4 } = seen;
    assert(house.empty && house.big === "—" && house.n === "", `the House lag reads "${house.big}" "${house.n}"`);
    assert(!house.stats && house.over && house.strip === 0, "the House lag draws figures it does not have");
    assert(house.vis.includes("1 row is dated after its own report"), `the House notes read "${house.vis}"`);
    assert(house.vis.includes("2 rows from amended reports or their originals are left out"), `the House notes read "${house.vis}"`);
    assert(senate.unit === "no dated trades yet" && senate.big === "—", `the Senate lag reads "${senate.big} ${senate.unit}"`);
    assert(!form4.empty && form4.unit.endsWith("median"), `the Form 4 lag reads "${form4.unit}"`);
    const raw = [house.text, senate.text].find((text) => RAW_VALUE.test(text));
    assert(!raw, `a missing value leaks into the lag panel: "${raw}"`);
  } finally {
    await context.close();
  }
}

// --- 14. the same notes in the other number, on a second source ----------------------------------
async function lagNotesInTheOtherNumber(browser) {
  const { context, page } = await newPage(browser, "lag notes, other number");
  await page.route(
    (url) => url.origin === BASE && url.pathname === "/api/overview",
    async (route) => {
      const response = await route.fetch();
      const data = await response.json();
      for (const src of data.sources || []) {
        if (src && src.key === "senate_ptr") src.lag_days = { n: 0, negative: 3, amended_left_out: 1, limit_days: 45 };
      }
      await route.fulfill({ response, json: data });
    },
  );
  try {
    await openDesk(page);
    await page.waitForFunction(
      () => document.querySelector('#laglist li[data-source="senate_ptr"] .lag-unit')?.textContent === "none counted",
      null,
      { timeout: 10000 },
    );
    const senate = await page.evaluate(() => {
      const li = document.querySelector('#laglist li[data-source="senate_ptr"]');
      const vis = li.querySelector(".lag-vis");
      return {
        empty: li.classList.contains("is-empty"),
        stats: li.querySelector(".lag-stats").textContent,
        vis: vis.hidden ? "" : vis.textContent,
      };
    });
    assert(senate.empty && !senate.stats, "the Senate lag draws figures it does not have");
    assert(senate.vis.includes("3 rows are dated after their own report"), `the Senate notes read "${senate.vis}"`);
    assert(senate.vis.includes("1 row from amended reports or their originals is left out"), `the Senate notes read "${senate.vis}"`);
  } finally {
    await context.close();
  }
}

// --- run -----------------------------------------------------------------------------------------
console.log(`insiderdesk terminal, end to end, against ${BASE}`);
const { chromium } = loadPlaywright();
const browser = await chromium.launch();
try {
  const { context, page } = await newPage(browser, "sample desk");
  const onDesk = (name, run) => check(name, () => closeDetail(page).then(() => run(page)));
  if (await check("the terminal loads and goes live", () => openDesk(page))) {
    await onDesk("every panel renders rows; nothing reads NaN, undefined or null; the mode is named", panelsHaveRows);
    await onDesk("the funnel and the panel counts equal the API's records, before and after switching the window", deskEqualsRecords);
    await check("with history alone the funnel says why it is empty and the bot cards how much of their count is history", () =>
      historyAloneToldOnBothPanels(browser),
    );
    await onDesk("the tape pages by 50 and the skip links reach the signals", keyboardPastTape);
    await onDesk("tape dates stay on one line inside their column", tapeDatesStayWhole);
    await onDesk("Enter opens a signal's detail, Escape closes it and focus returns; a reload keeps it", detailByKeyboard);
    await onDesk("a re-scored stale signal is told from its own times", staleRescoreToldFromTimes);
    await onDesk("a filing lag names the purchase it counts from", filedLagNamesItsStart);
    await onDesk("a report's rows carry its own numbers and the signal's row is marked", rowsNumberedAsTheReport);
    await onDesk("a signal whose brief was superseded is told from the brief's own reason", supersededBriefToldFromItsAlert);
    await onDesk("a signal held back is called at or above the threshold only when its score is", heldBackScoreToldAsItIs);
    await onDesk("a repeat whose holding brief was withdrawn never claims a brief went out", repeatClaimsNoBriefWentOut);
    await onDesk("a slow answer for an earlier window never paints over the window chosen last", slowWindowAnswerIsDropped);
    await onDesk("a slow tape answer never paints over the source chosen since", slowTapeAnswerIsDropped);
    await onDesk("a slow signals answer never paints over the history setting chosen since", slowSignalsAnswerIsDropped);
    await onDesk("a refused view says so and is asked for again on the next poll", refusedViewIsRetried);
    await check("a rubric the desk cannot serve says why, is asked for again and fills in once served", () =>
      unusableRubricIsARefusal(browser),
    );
    await check("hostile API strings render as text, never as markup, handlers or links, and never widen the page", () =>
      hostileStringsStayText(browser),
    );
    await check("a missing value reads as a dash and a negative one keeps a true minus sign", () => oddValuesReadHonestly(browser));
    await check("every HTML sink throws under the page's Trusted Types policy", () => htmlSinksThrow(browser));
    await check("before the first answer every panel says it is waiting and the filters stay off", () =>
      waitingBeforeFirstAnswer(browser),
    );
    await check("on a phone the page never scrolls sideways and the scrollers let the page move", () =>
      phoneFitsAndScrolls(browser),
    );
    await check("a source whose dated rows are all left out says none were counted, and why", () => lagNoneCounted(browser));
    await check("those notes read in the plural for several rows and in the singular for one", () => lagNotesInTheOtherNumber(browser));
    await onDesk("an API outage shows stale, then offline, and the page recovers on its own", recoversAfterOutage);
  }
  await context.close();
} finally {
  await browser.close();
}
await check("no console errors, page errors, CSP violations or requests to other origins", () => {
  assert(!problems.length, `${problems.length} seen:\n${problems.join("\n")}`);
});
console.log(`\n${passed} passed, ${failed} failed`);
process.exitCode = failed ? 1 : 0;
