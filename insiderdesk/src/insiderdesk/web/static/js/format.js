// Formatting. A missing value is always an em dash: the page never shows NaN, undefined or null,
// and an amount, price, count or percent of 1e15 or more (no real figure) reads as missing too.
// A negative number carries a true minus sign (U+2212), never a hyphen.
// Money: $1,250,000 (no cents from $1,000 up, cents below); ranges with an en dash. A share price
// has cents from $1 up, up to four decimals below $1 and two significant digits below a cent.
// Times: US Eastern with the zone abbreviation; dates as 2026-12-11. Percent to one decimal.

export const DASH = "—";
const MINUS = "−";
const NDASH = "–";
const ET_ZONE = "America/New_York";

const nf0 = new Intl.NumberFormat("en-US", { maximumFractionDigits: 0 });
const nf1 = new Intl.NumberFormat("en-US", { minimumFractionDigits: 1, maximumFractionDigits: 1 });
const nf2 = new Intl.NumberFormat("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const nfPrice = new Intl.NumberFormat("en-US", { minimumFractionDigits: 3, maximumFractionDigits: 3 });
const nfUpTo = new Map(); // at least two decimals and at most n, by n

/** At least two decimals and at most `places`: 0.45, 0.4567, 0.0045. */
function upTo(places) {
  if (!nfUpTo.has(places)) {
    nfUpTo.set(places, new Intl.NumberFormat("en-US", { minimumFractionDigits: 2, maximumFractionDigits: places }));
  }
  return nfUpTo.get(places);
}

// A figure this large is no real amount, price or count: it reads as missing, never as 16 digits.
const ABSURD = 1e15;

export const isNum = (v) => typeof v === "number" && Number.isFinite(v);
/** A number the page can show as an amount, a price, a count or a percent. */
const isFigure = (v) => isNum(v) && Math.abs(v) < ABSURD;
export const isText = (v) => typeof v === "string" && v.trim() !== "";
export const text = (v) => (isText(v) ? v : DASH);

/** A formatted number with a true minus sign (U+2212) when it is below zero: never a hyphen, never "−0". */
function signed(format, v) {
  const body = format.format(Math.abs(v));
  return v < 0 && /[1-9]/.test(body) ? `${MINUS}${body}` : body;
}

/** A count with thousands separators. */
export function int(v) {
  return isFigure(v) ? signed(nf0, Math.round(v)) : DASH;
}

/** A plain figure to one decimal, with thousands separators: 3.5, 1,204.0. */
export function decimal(v) {
  return isFigure(v) ? signed(nf1, v) : DASH;
}

/** A setting at the precision it was written with: 0.02, 900. */
export function figure(v) {
  return isNum(v) ? `${v < 0 ? MINUS : ""}${String(Math.abs(v))}` : DASH;
}

/** Dollars: no cents from $1,000 up, cents below. */
export function usd(v) {
  if (!isFigure(v)) return DASH;
  const abs = Math.abs(v);
  const body = abs >= 1000 ? nf0.format(Math.round(abs)) : nf2.format(abs);
  return (v < 0 && body !== "0.00" ? MINUS : "") + "$" + body;
}

/** Dollars with an explicit sign (P&L). */
export function usdSigned(v) {
  if (!isFigure(v)) return DASH;
  const body = usd(Math.abs(v));
  if (body === "$0.00") return body;
  return (v < 0 ? MINUS : "+") + body;
}

/** A share price as the briefs print it: $25.50 from $1 up, up to four decimals below $1 ($0.4567,
 * $0.45) and two significant digits below a cent ($0.0045, $0.005), so a sub-cent price never reads
 * $0.00. A negative one keeps a true minus sign before the $. */
export function price(v) {
  if (!isFigure(v)) return DASH;
  const abs = Math.abs(v);
  if (abs > 0 && abs < 1e-6) return DASH;
  const places = abs >= 1 || abs === 0 ? 2 : abs >= 0.01 ? 4 : 1 - Math.floor(Math.log10(abs));
  const body = (places === 2 ? nf2 : upTo(places)).format(abs);
  return (v < 0 && /[1-9]/.test(body) ? MINUS : "") + "$" + body;
}

/** A prediction-market outcome price (0 to 1), three decimals as the briefs print it. */
export function outcomePrice(v) {
  return isFigure(v) ? signed(nfPrice, v) : DASH;
}

/** A disclosed amount range: $1,000,001–$5,000,000; open-ended ranges say so. */
export function range(min, max) {
  if (!isFigure(min) && !isFigure(max)) return DASH;
  if (!isFigure(max)) return `${usd(min)} or more`;
  if (!isFigure(min)) return `up to ${usd(max)}`;
  return `${usd(min)}${NDASH}${usd(max)}`;
}

export function pct(v) {
  return isFigure(v) ? `${signed(nf1, v)}%` : DASH;
}

export function pctSigned(v) {
  if (!isFigure(v)) return DASH;
  const body = nf1.format(Math.abs(v));
  if (body === "0.0") return "0.0%";
  return `${v < 0 ? MINUS : "+"}${body}%`;
}

/** Share of a whole, one decimal; a dash when the whole is zero. */
export function share(part, whole) {
  return isNum(part) && isNum(whole) && whole > 0 ? pct((100 * part) / whole) : DASH;
}

/** A score as a whole number; a negative one (never expected) keeps a true minus sign. */
export function score(v) {
  if (!isNum(v)) return DASH;
  const r = Math.round(v);
  return r < 0 ? `${MINUS}${Math.abs(r)}` : String(Math.abs(r));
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

/** A table time cell as [time, date]; the date is empty when the moment falls on `today`. */
export function etCell(value, today) {
  const d = value instanceof Date ? value : parseTs(value);
  if (!d) return [DASH, ""];
  const p = etParts(d);
  const date = `${p.year}-${p.month}-${p.day}`;
  return date === today ? [`${p.hour}:${p.minute}:${p.second}`, ""] : [`${p.hour}:${p.minute}`, date];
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

/** A configured interval in words, for sentences: "5 minutes", "1 hour", "90 seconds". */
export function interval(totalSeconds) {
  if (!isNum(totalSeconds) || totalSeconds <= 0) return DASH;
  const s = Math.round(totalSeconds);
  const [n, word] =
    s % 86400 === 0 ? [s / 86400, "day"] : s % 3600 === 0 ? [s / 3600, "hour"] : s % 60 === 0 ? [s / 60, "minute"] : [s, "second"];
  return `${int(n)} ${n === 1 ? word : `${word}s`}`;
}

/** How often something repeats: "every minute", "every 5 minutes". */
export function every(totalSeconds) {
  const text = interval(totalSeconds);
  return text === DASH ? DASH : `every ${text.replace(/^1 /, "")}`;
}

/** Hours as the desk stores them (rounded to 0.1 h), with no more precision than that. */
export function hours(v) {
  if (!isNum(v) || v < 0) return DASH;
  if (v < 0.05) return "under 3 minutes";
  if (v < 48) return `${nf1.format(v)} h`;
  return `${nf1.format(v / 24)} days`;
}

/** A bot's next run as a countdown: "next run in 2m 10s", "next run in 45s", "next run due now".
 * A run more than two minutes late is called overdue: a working desk starts its runs on time. */
export function nextRun(value, nowMs) {
  const d = value instanceof Date ? value : parseTs(value);
  if (!d || !isNum(nowMs)) return DASH;
  const s = Math.round((d.getTime() - nowMs) / 1000);
  if (s < -120) return `next run overdue by ${duration(-s)}: check the desk's log`;
  if (s <= 0) return "next run due now";
  if (s < 60) return `next run in ${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `next run in ${m}m ${String(s % 60).padStart(2, "0")}s`;
  return `next run in ${duration(s)}`;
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
