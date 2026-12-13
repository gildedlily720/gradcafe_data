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
// The script talks to the base URL only and changes nothing on the desk: the outage and the hostile
// data below are simulated inside the browser.
//
// Each check prints "ok" or "FAIL"; the exit status is 1 when any check fails (2 when Playwright is
// missing). The checks:
//   1. every panel renders rows on the sample desk, no text reads NaN, undefined or null, and the
//      SAMPLE DATA banner follows the API's demo flag;
//   2. the funnel's numbers equal /api/overview for the window on screen, before and after the
//      window is switched;
//   3. Enter on a signal opens its detail with every rubric component, Escape closes it and the
//      focus returns to the row's button; the address (#signal-<id>) reopens it after a reload;
//   4. hostile strings from the API (markup, scripts, event handlers, javascript: and outside http:
//      links) render as plain text and never become elements, handlers or links;
//   5. when the API stops answering, the page turns stale, then offline, keeps what it showed, and
//      goes back to live on its own once the API answers again.
// Throughout, any console error, page error, Content-Security-Policy violation or request to
// another origin fails the run. The one exception is the browser's own "Failed to load resource"
// line for the API calls that check 5 blocks on purpose.

import { execFileSync } from "node:child_process";
import { createRequire } from "node:module";
import { join } from "node:path";

const BASE = new URL(process.argv[2] || "http://127.0.0.1:8765").origin;
const VIEWPORT = { width: 1440, height: 900 };
const HOSTILE = `<img src=x onerror="window.__owned=1"><script>window.__owned=2</script>"'><svg onload="window.__owned=3">`;
const SCRIPT_LINK = "javascript:window.__owned=4";
const OUTSIDE_HTTP = "http://records.invalid/report";
const OFFICIAL = "https://www.sec.gov/Archives/edgar/data/999002/";
// Free-text fields of the API answers; check 4 replaces every one of them with HOSTILE.
const TEXT_KEYS = new Set([
  "actor",
  "actor_role",
  "subject",
  "subject_name",
  "kind_label",
  "kill_reason_label",
  "reason",
  "reason_label",
  "label",
  "note",
  "name",
  "lines",
  "error",
  "last_error",
  "delivery_error",
]);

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

async function api(path) {
  const response = await fetch(BASE + path, { headers: { Accept: "application/json" } });
  assert(response.ok, `${path} answered ${response.status}`);
  return response.json();
}

/** A fresh context whose page reports console errors, CSP violations and requests elsewhere. */
async function newPage(browser, label) {
  const context = await browser.newContext({ viewport: VIEWPORT, deviceScaleFactor: 1, colorScheme: "dark" });
  await context.addInitScript(() => {
    document.addEventListener("securitypolicyviolation", (event) => {
      const where = `${event.sourceFile || "page"}:${event.lineNumber}`;
      console.error(`CSP violation: ${event.violatedDirective} blocked ${event.blockedURI || "inline code"} (${where})`);
    });
  });
  const page = await context.newPage();
  page.outage = false;
  page.on("console", (msg) => {
    if (msg.type() !== "error") return;
    if (page.outage && msg.text().startsWith("Failed to load resource")) return;
    problems.push(`[${label}] console error: ${msg.text()}`);
  });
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

// --- 1. every panel renders rows -----------------------------------------------------------------
async function panelsHaveRows(page) {
  const overview = await api("/api/overview?window=session");
  const seen = await page.evaluate(() => {
    const count = (selector) => document.querySelectorAll(selector).length;
    const shown = (id) => !document.getElementById(id).hidden;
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
      banner: shown("sample-banner"),
      zone: document.getElementById("clock-zone").textContent,
      version: document.getElementById("foot-version").textContent,
      text: document.body.textContent,
    };
  });
  for (const [panel, n] of Object.entries(seen.rows)) assert(n > 0, `${panel}: no rows`);
  assert(seen.rows.bots === 5, `five bots expected, ${seen.rows.bots} shown`);
  assert(!seen.empty.length, `empty notices on the sample desk: ${seen.empty.join(", ")}`);
  assert(seen.banner === (overview.demo === true), `SAMPLE DATA banner ${seen.banner ? "shown" : "hidden"} while demo is ${overview.demo}`);
  assert(/^E[SD]T$/.test(seen.zone), `the desk clock names its zone "${seen.zone}"`);
  assert(seen.version.startsWith("insiderdesk"), `the footer reads "${seen.version}"`);
  const bad = /\b(NaN|undefined|null)\b/.exec(seen.text);
  const around = bad ? seen.text.slice(Math.max(0, bad.index - 40), bad.index + 40).replace(/\s+/g, " ") : "";
  assert(!bad, `the page shows "${bad && bad[0]}": …${around}…`);
}

// --- 2. the funnel equals /api/overview ----------------------------------------------------------
const nf0 = new Intl.NumberFormat("en-US", { maximumFractionDigits: 0 });
const nf1 = new Intl.NumberFormat("en-US", { minimumFractionDigits: 1, maximumFractionDigits: 1 });
const isNum = (v) => typeof v === "number" && Number.isFinite(v);
const n = (v) => (isNum(v) ? v : 0);
const count = (v) => (isNum(v) ? nf0.format(Math.round(v)) : "—");
const pct = (v) => (isNum(v) ? `${nf1.format(v)}%` : "—");

/** What the funnel must show for one /api/overview answer (the derivation documented in funnel.js). */
function expectedFunnel(overview) {
  const f = overview.funnel || {};
  const sig = f.signals || {};
  const want = {
    scanned: count(n(f.scanned)),
    killed: count(n(f.killed)),
    "killed-pct": isNum(f.noise_killed_pct) ? pct(f.noise_killed_pct) : "",
    kept: count(n(f.kept)),
    scored: count(n(sig.total) - n(sig.new)),
    passed: count(n(sig.passed) + n(sig.briefed) + n(sig.suppressed)),
    briefs: count(n((f.alerts || {}).total)),
  };
  for (const src of overview.sources || []) {
    const cells = [src.scanned, src.kept, src.killed, src.unparsed, src.errors].map(count);
    want[`${src.key} row`] = [...cells, pct(src.noise_killed_pct)].join(" ");
  }
  return want;
}

function funnelOnScreen(page) {
  return page.evaluate(() => {
    const got = {};
    for (const key of ["scanned", "killed", "killed-pct", "kept", "scored", "passed", "briefs"]) {
      got[key] = document.getElementById(`st-${key}`).textContent.trim();
    }
    for (const tr of document.querySelectorAll("#src-body tr")) {
      got[`${tr.dataset.key} row`] = [...tr.querySelectorAll("td.num")].map((td) => td.textContent.trim()).join(" ");
    }
    return got;
  });
}

async function funnelMatches(page, windowKey) {
  let differences = [];
  for (let attempt = 0; attempt < 6; attempt += 1) {
    const want = expectedFunnel(await api(`/api/overview?window=${encodeURIComponent(windowKey)}`));
    const got = await funnelOnScreen(page);
    const keys = new Set([...Object.keys(want), ...Object.keys(got)]);
    differences = [...keys].filter((k) => want[k] !== got[k]).map((k) => `${k}: page "${got[k]}", API "${want[k]}"`);
    if (!differences.length) return;
    await page.waitForTimeout(3000); // a running desk may have moved on; the page catches up within 15 s
  }
  throw new Error(`window ${windowKey}: ${differences.join("; ")}`);
}

async function funnelEqualsOverview(page) {
  const current = await page.$eval('input[name="window"]:checked', (el) => el.value);
  await funnelMatches(page, current);
  const other = current === "all" ? "24h" : "all";
  const answered = page.waitForResponse((r) => r.url().includes(`/api/overview?window=${other}`));
  await page.click(`label:has(> input[name="window"][value="${other}"])`);
  await answered;
  await funnelMatches(page, other);
}

// --- 3. the detail opens with Enter and closes with Escape ---------------------------------------
const detailOpen = (page) => page.waitForSelector("#detail[open] .dt-verdict", { timeout: 10000 });
const detailClosed = (page) => page.waitForFunction(() => !document.getElementById("detail").open, null, { timeout: 5000 });

async function detailByKeyboard(page) {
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
    rows: document.querySelectorAll("#detail-body .wf tbody tr").length,
    focusInside: Boolean(document.activeElement && document.activeElement.closest("#detail")),
  }));
  assert(open.hash === `#signal-${id}`, `the address reads "${open.hash}" for signal ${id}`);
  assert(open.kicker.includes(`signal ${id}`), `the detail is headed "${open.kicker}"`);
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

// --- 4. hostile strings stay text ----------------------------------------------------------------
/** An API answer with every free-text field replaced by markup and every address by a script link. */
function poison(value, key = "") {
  if (Array.isArray(value)) return value.map((v) => poison(v, key));
  if (value && typeof value === "object") {
    return Object.fromEntries(Object.entries(value).map(([k, v]) => [k, poison(v, k)]));
  }
  if (typeof value !== "string") return value;
  if (key === "url" || key.endsWith("_url")) return SCRIPT_LINK;
  return TEXT_KEYS.has(key) ? HOSTILE : value;
}

async function hostileStringsStayText(browser) {
  const { context, page } = await newPage(browser, "hostile data");
  const now = new Date().toISOString();
  const planted = [
    ["x-script", SCRIPT_LINK],
    ["x-outside", OUTSIDE_HTTP],
    ["x-official", OFFICIAL],
  ].map(([id, url]) => ({
    id,
    at: now,
    published_at: now,
    source: "form4",
    source_label: HOSTILE,
    actor: HOSTILE,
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
      if (new URL(route.request().url()).pathname === "/api/tape") data.items = [...planted, ...data.items];
      await route.fulfill({ response, json: data });
    },
  );
  try {
    await openDesk(page);
    await page.waitForSelector('#tape-body tr[data-key="x-official"]', { timeout: 10000 });
    await page.locator("#sig-body tr button.open").first().focus();
    await page.keyboard.press("Enter");
    await detailOpen(page);
    const seen = await page.evaluate((hostile) => {
      const row = (key) => document.querySelector(`#tape-body tr[data-key="${key}"]`);
      const official = row("x-official").querySelector(".c-link a");
      const has = (id) => document.getElementById(id).textContent.includes(hostile);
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
        text: {
          tape: row("x-script").querySelector(".c-who").textContent.includes(hostile),
          signals: has("sig-body"),
          bots: has("botlist"),
          briefs: has("brieflist"),
          detail: has("detail-body"),
        },
      };
    }, HOSTILE);
    assert(seen.owned === undefined, `a hostile string ran as script (window.__owned = ${seen.owned})`);
    assert(!seen.handlers.length, `event-handler attributes on: ${seen.handlers.join(", ")}`);
    assert(seen.injected === 0, `${seen.injected} element(s) built from hostile markup`);
    assert(seen.badLinks === 0, `${seen.badLinks} link(s) that are not http(s)`);
    assert(seen.scriptLink === 0, "a javascript: address became a link");
    assert(seen.outsideLink === 0, "a plain-http address to another host became a link");
    assert(seen.official && seen.official.href === OFFICIAL, "an https official record lost its link");
    const { target, rel } = seen.official;
    assert(target === "_blank" && rel === "noopener noreferrer", `the official link has target "${target}", rel "${rel}"`);
    const missing = Object.entries(seen.text).filter(([, shown]) => !shown).map(([where]) => where);
    assert(!missing.length, `the hostile text is not shown as text in: ${missing.join(", ")}`);
  } finally {
    await context.close();
  }
}

// --- 5. an outage: stale, then offline, then live again on its own -------------------------------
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

// --- run ------------------------------------------------------------------------------------------
console.log(`insiderdesk terminal, end to end, against ${BASE}`);
const { chromium } = loadPlaywright();
const browser = await chromium.launch();
try {
  const { context, page } = await newPage(browser, "sample desk");
  if (await check("the terminal loads and goes live", () => openDesk(page))) {
    await check("every panel renders rows; nothing reads NaN, undefined or null", () => panelsHaveRows(page));
    await check("the funnel equals /api/overview, before and after switching the window", () => funnelEqualsOverview(page));
    await check("Enter opens a signal's detail, Escape closes it and focus returns; a reload keeps it", () => detailByKeyboard(page));
    await check("hostile API strings render as text, never as markup, handlers or links", () => hostileStringsStayText(browser));
    await check("an API outage shows stale, then offline, and the page recovers on its own", () => recoversAfterOutage(page));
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
