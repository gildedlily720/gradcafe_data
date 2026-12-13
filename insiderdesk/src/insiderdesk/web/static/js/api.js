// The terminal's only way to the desk: same-origin GETs to the read-only JSON API.

const TIMEOUT_MS = 8000;

export class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

/** GET a JSON view. Resolves to { data, raw } so callers can skip work when nothing changed. */
export async function getView(path) {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), TIMEOUT_MS);
  try {
    let response;
    try {
      response = await fetch(path, {
        signal: controller.signal,
        cache: "no-store",
        credentials: "same-origin",
        headers: { Accept: "application/json" },
      });
    } catch (err) {
      const why = err && err.name === "AbortError" ? "the desk did not answer in time" : "the desk is unreachable";
      throw new ApiError(why, 0);
    }
    const raw = await response.text();
    if (!response.ok) throw new ApiError(errorText(raw, response.status), response.status);
    try {
      return { data: JSON.parse(raw), raw };
    } catch {
      throw new ApiError("the desk sent an unreadable answer", response.status);
    }
  } finally {
    window.clearTimeout(timer);
  }
}

function errorText(raw, status) {
  try {
    const body = JSON.parse(raw);
    if (body && typeof body.error === "string") return body.error;
    if (body && typeof body.detail === "string") return body.detail;
  } catch {
    // not JSON: fall through to the status line
  }
  return `the desk answered ${status}`;
}

export const paths = {
  state: () => "/api/state",
  overview: (window) => `/api/overview?window=${encodeURIComponent(window)}`,
  tape: (source) => `/api/tape?limit=500${source ? `&source=${encodeURIComponent(source)}` : ""}`,
  signals: (history) => `/api/signals?limit=500${history ? "&backfill=true" : ""}`,
  signal: (id) => `/api/signals/${encodeURIComponent(id)}`,
  alerts: () => "/api/alerts?limit=200",
  paper: () => "/api/paper",
  whales: () => "/api/whales",
  rubric: () => "/api/rubric",
};
