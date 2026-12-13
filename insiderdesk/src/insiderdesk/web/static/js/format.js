// Formatting. A missing value is always an em dash: the page never shows NaN, undefined or null.
// Money: $1,250,000 (no cents from $1,000 up, cents below and for prices); ranges with an en dash.
// Times: US Eastern with the zone abbreviation; dates as 2026-12-11. Percent to one decimal.

export const DASH = "—";
export const MINUS = "−";
export const NDASH = "–";
const ET_ZONE = "America/New_York";

const nf0 = new Intl.NumberFormat("en-US", { maximumFractionDigits: 0 });
const nf1 = new Intl.NumberFormat("en-US", { minimumFractionDigits: 1, maximumFractionDigits: 1 });
const nf2 = new Intl.NumberFormat("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const nfPrice = new Intl.NumberFormat("en-US", { minimumFractionDigits: 3, maximumFractionDigits: 3 });

export const isNum = (v) => typeof v === "number" && Number.isFinite(v);
export const isText = (v) => typeof v === "string" && v.trim() !== "";
export const text = (v) => (isText(v) ? v : DASH);

/** A count with thousands separators. */
export function int(v) {
  return isNum(v) ? nf0.format(Math.round(v)) : DASH;
}

/** Dollars: no cents from $1,000 up, cents below. */
export function usd(v) {
  if (!isNum(v)) return DASH;
  const abs = Math.abs(v);
  const body = abs >= 1000 ? nf0.format(Math.round(abs)) : nf2.format(abs);
  return (v < 0 && body !== "0.00" ? MINUS : "") + "$" + body;
}

/** Dollars with an explicit sign (P&L). */
export function usdSigned(v) {
  if (!isNum(v)) return DASH;
  const body = usd(Math.abs(v));
  if (body === "$0.00") return body;
  return (v < 0 ? MINUS : "+") + body;
}

/** $1.25M style, for tight cells only; callers keep the exact value reachable (title, aria). */
export function usdCompact(v) {
  if (!isNum(v)) return DASH;
  const abs = Math.abs(v);
  const sign = v < 0 ? MINUS : "";
  if (abs >= 1e9) return `${sign}$${nf2.format(abs / 1e9)}B`;
  if (abs >= 1e6) return `${sign}$${nf2.format(abs / 1e6)}M`;
  if (abs >= 1e4) return `${sign}$${nf0.format(abs / 1e3)}K`;
  return usd(v);
}

/** A share price, in dollars with cents. */
export function price(v) {
  return isNum(v) ? "$" + nf2.format(v) : DASH;
}

/** A prediction-market outcome price (0 to 1), three decimals as the briefs print it. */
export function outcomePrice(v) {
  return isNum(v) ? nfPrice.format(v) : DASH;
}

/** A disclosed amount range: $1,000,001–$5,000,000; open-ended ranges say so. */
export function range(min, max) {
  if (!isNum(min) && !isNum(max)) return DASH;
  if (!isNum(max)) return `${usd(min)} or more`;
  if (!isNum(min)) return `up to ${usd(max)}`;
  return `${usd(min)}${NDASH}${usd(max)}`;
}

export function pct(v) {
  return isNum(v) ? `${nf1.format(v)}%` : DASH;
}

export function pctSigned(v) {
  if (!isNum(v)) return DASH;
  const body = nf1.format(Math.abs(v));
  if (body === "0.0") return "0.0%";
  return `${v < 0 ? MINUS : "+"}${body}%`;
}

/** Share of a whole, one decimal; a dash when the whole is zero. */
export function share(part, whole) {
  return isNum(part) && isNum(whole) && whole > 0 ? pct((100 * part) / whole) : DASH;
}

export function score(v) {
  return isNum(v) ? String(Math.round(v)) : DASH;
}

/** Rubric points with their sign: +35, −10, 0. */
export function points(v) {
  if (!isNum(v)) return DASH;
  const r = Math.round(v * 10) / 10;
  if (r === 0) return "0";
  const body = Number.isInteger(r) ? String(Math.abs(r)) : nf1.format(Math.abs(r));
  return (r < 0 ? MINUS : "+") + body;
}

export function plural(n, one, many) {
  return `${int(n)} ${n === 1 ? one : many}`;
}

// --- times -----------------------------------------------------------------------------------
const etFormat = new Intl.DateTimeFormat("en-US", {
  timeZone: ET_ZONE,
  weekday: "short",
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hourCycle: "h23",
  timeZoneName: "short",
});

/** Parse an API timestamp (UTC ISO). Null when missing or unreadable. */
export function parseTs(value) {
  if (!isText(value)) return null;
  const d = new Date(value);
  return Number.isNaN(d.getTime()) ? null : d;
}

/** The parts of a moment in US Eastern time. */
export function etParts(d) {
  const out = {};
  for (const p of etFormat.formatToParts(d)) out[p.type] = p.value;
  if (out.hour === "24") out.hour = "00";
  return out;
}

export function etDate(d) {
  const p = etParts(d);
  return `${p.year}-${p.month}-${p.day}`;
}

/** "2026-12-13 05:21 EST" (with seconds on request). */
export function etStamp(value, { seconds = false } = {}) {
  const d = value instanceof Date ? value : parseTs(value);
  if (!d) return DASH;
  const p = etParts(d);
  const time = seconds ? `${p.hour}:${p.minute}:${p.second}` : `${p.hour}:${p.minute}`;
  return `${p.year}-${p.month}-${p.day} ${time} ${p.timeZoneName}`;
}

/** Time only when the moment falls on `today` (an Eastern date), else the full stamp. */
export function etShort(value, today) {
  const d = value instanceof Date ? value : parseTs(value);
  if (!d) return DASH;
  const p = etParts(d);
  const date = `${p.year}-${p.month}-${p.day}`;
  return date === today ? `${p.hour}:${p.minute}:${p.second}` : `${date} ${p.hour}:${p.minute}`;
}

/** A trade or event date. Plain dates (2026-12-03) stay as they are; timestamps become Eastern. */
export function eventDate(value) {
  if (!isText(value)) return DASH;
  if (/^\d{4}-\d{2}-\d{2}$/.test(value)) return value;
  return etStamp(value);
}

/** "4m ago", "3h ago", "2d ago" relative to `nowMs`. */
export function ago(value, nowMs) {
  const d = value instanceof Date ? value : parseTs(value);
  if (!d || !isNum(nowMs)) return DASH;
  const s = Math.round((nowMs - d.getTime()) / 1000);
  if (s < 0) return s > -60 ? "just now" : `in ${duration(-s)}`;
  if (s < 45) return "just now";
  return `${duration(s)} ago`;
}

/** A span of seconds in the largest sensible unit: 45s, 4m, 3h 05m, 2d 4h. */
export function duration(totalSeconds) {
  if (!isNum(totalSeconds)) return DASH;
  const s = Math.max(0, Math.round(totalSeconds));
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m`;
  const hrs = Math.floor(m / 60);
  if (hrs < 48) return m % 60 ? `${hrs}h ${String(m % 60).padStart(2, "0")}m` : `${hrs}h`;
  const days = Math.floor(hrs / 24);
  return hrs % 24 ? `${days}d ${hrs % 24}h` : `${days}d`;
}

/** A countdown: "in 2m 10s", "in 45s", "now". */
export function countdown(value, nowMs) {
  const d = value instanceof Date ? value : parseTs(value);
  if (!d || !isNum(nowMs)) return DASH;
  const s = Math.round((d.getTime() - nowMs) / 1000);
  if (s <= 0) return "due now";
  if (s < 60) return `in ${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `in ${m}m ${String(s % 60).padStart(2, "0")}s`;
  return `in ${duration(s)}`;
}

/** 0x1212121212121212121212121212121212121212 -> 0x1212…1212 */
export function shortAddress(addr) {
  if (!isText(addr)) return DASH;
  return /^0x[0-9a-fA-F]{12,}$/.test(addr) ? `${addr.slice(0, 6)}…${addr.slice(-4)}` : addr;
}

/** snake_case code -> "Snake case code" (only for codes the page has no word for). */
export function humanize(code) {
  if (!isText(code)) return DASH;
  const s = code.replace(/_/g, " ").trim();
  return s.charAt(0).toUpperCase() + s.slice(1);
}
