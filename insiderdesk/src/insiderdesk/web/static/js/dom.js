// DOM helpers. Everything that comes from the API is untrusted (filer names, market titles and
// links come from outside feeds), so data only ever enters the page as text: textContent,
// Element.append(string) and createTextNode. Links pass through safeHref() first. The page also
// requires Trusted Types (index.html), so an HTML sink would throw even if one slipped in.

const LOCAL_HOSTS = new Set(["localhost", "127.0.0.1", "[::1]"]);
// Bidirectional embedding, override and isolate controls (U+202A-U+202E, U+2066-U+2069) and the
// invisible direction marks (U+200E, U+200F, U+061C, U+070F). Inside a name from an outside feed they
// would reverse or reorder the page's own words and numbers around it. The same class as the brief's
// and the console's (briefing.BIDI_CONTROLS); tests/test_briefing.py checks that they agree.
const BIDI_CONTROLS = /[\u202A-\u202E\u2066-\u2069\u200E\u200F\u061C\u070F]/g;

/** Text as it may enter the page: a string with the bidi controls taken out. */
export function clean(value) {
  return String(value).replace(BIDI_CONTROLS, "");
}

/** Create an element. `props` sets attributes (strings) and a few special keys; children are
 * nodes or values that become text nodes. Event handlers are attached with addEventListener by
 * the caller, never through attributes. */
export function h(tag, props, ...children) {
  const el = document.createElement(tag);
  if (props) {
    for (const [key, value] of Object.entries(props)) {
      if (value === null || value === undefined || value === false) continue;
      if (key === "class") el.className = value;
      else if (key === "text") el.textContent = clean(value);
      else if (key === "dataset") Object.assign(el.dataset, value);
      else if (key === "href" || key === "src" || key.startsWith("on")) {
        throw new Error(`h(): set ${key} through a vetted helper, not as a property`);
      } else el.setAttribute(key, value === true ? "" : clean(value));
    }
  }
  appendAll(el, children);
  return el;
}

function appendAll(el, children) {
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child instanceof Node ? child : clean(child));
  }
}

/** Replace an element's children with the given nodes or text. */
export function fill(el, ...children) {
  const frag = document.createDocumentFragment();
  appendAll(frag, children);
  el.replaceChildren(frag);
  return el;
}

/** Set text only when it changed (keeps refreshes cheap and avoids needless layout work). */
export function setText(el, value) {
  const text = value === null || value === undefined ? "" : clean(value);
  if (el.textContent !== text) el.textContent = text;
  return el;
}

export function setAttr(el, name, value) {
  if (value === null || value === undefined || value === false) {
    if (el.hasAttribute(name)) el.removeAttribute(name);
  } else {
    const text = value === true ? "" : clean(value);
    if (el.getAttribute(name) !== text) el.setAttribute(name, text);
  }
  return el;
}

/** An address from the API, accepted only as https (or http to this machine). */
export function safeHref(raw) {
  if (typeof raw !== "string" || raw === "") return null;
  let url;
  try {
    url = new URL(raw);
  } catch {
    return null;
  }
  if (url.protocol === "https:") return url.href;
  if (url.protocol === "http:" && LOCAL_HOSTS.has(url.hostname)) return url.href;
  return null;
}

/** A link to another part of this page (`id` is one of the page's own fixed ids, never data). */
export function jumpLink(id, text, className) {
  const a = h("a", { class: className || null }, text);
  a.setAttribute("href", `#${id}`);
  return a;
}

/** An external link that opens in a new tab, or null when the address is not acceptable. */
function extLink(raw, text, label) {
  const href = safeHref(raw);
  if (href === null) return null;
  const a = h("a", { class: "ext", target: "_blank", rel: "noopener noreferrer" }, text);
  a.href = href;
  if (label) setAttr(a, "aria-label", label);
  return a;
}

const RECORD_HOSTS = [
  ["sec.gov", "SEC"],
  ["house.gov", "Clerk"],
  ["senate.gov", "eFD"],
  ["polygonscan.com", "Chain"],
  ["polymarket.com", "Market"],
];

/** A link to an official record, named by where it leads (SEC, Clerk, eFD, Chain, Market). */
export function recordLink(raw, about) {
  const href = safeHref(raw);
  if (href === null) return null;
  const host = new URL(href).hostname;
  const known = RECORD_HOSTS.find(([domain]) => host === domain || host.endsWith(`.${domain}`));
  const label = `${about ? `${about}: ` : ""}official record on ${host} (opens in a new tab)`;
  return extLink(href, known ? known[1] : host, label);
}

/**
 * Keyed update of `parent`'s children to match `items`, reusing existing nodes and moving as few
 * as possible. New nodes are batched into a DocumentFragment. Returns the set of nodes created.
 */
export function reconcile(parent, items, keyOf, create, update) {
  const old = new Map();
  for (const el of parent.children) old.set(el.dataset.key, el);
  const next = [];
  const created = new Set();
  for (const item of items) {
    const key = String(keyOf(item));
    let el = old.get(key);
    if (el) {
      old.delete(key);
      update(el, item);
    } else {
      el = create(item);
      el.dataset.key = key;
      created.add(el);
    }
    next.push(el);
  }
  for (const el of old.values()) el.remove();
  let cursor = parent.firstElementChild;
  let pending = null;
  for (const el of next) {
    if (el === cursor) {
      if (pending) {
        parent.insertBefore(pending, cursor);
        pending = null;
      }
      cursor = cursor.nextElementSibling;
      continue;
    }
    if (!pending) pending = document.createDocumentFragment();
    pending.append(el);
  }
  if (pending) parent.insertBefore(pending, cursor);
  return created;
}

/** Mark freshly arrived rows for a few seconds (the CSS fades the mark unless motion is reduced). */
export function markNew(nodes, ms = 6000) {
  if (!nodes || nodes.size === 0) return;
  for (const el of nodes) el.classList.add("is-new");
  window.setTimeout(() => {
    for (const el of nodes) el.classList.remove("is-new");
  }, ms);
}

/** Read and restore scroll offsets around a DOM update so a refresh never moves the reader. */
export function keepScroll(elements, update) {
  const saved = elements.filter(Boolean).map((el) => [el, el.scrollTop, el.scrollLeft]);
  update();
  for (const [el, top, left] of saved) {
    if (el.scrollTop !== top) el.scrollTop = top;
    if (el.scrollLeft !== left) el.scrollLeft = left;
  }
}

export const byId = (id) => document.getElementById(id);
