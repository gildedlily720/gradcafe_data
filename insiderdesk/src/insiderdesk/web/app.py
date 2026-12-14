"""Read-only JSON API and static files for the terminal.

Every number served here is computed from stored records. Nothing is estimated, and nothing here
can change the desk's state: there are only GET endpoints. Settings are exposed through
``Settings.public_view()`` (secrets reduced to booleans); the key-value table, which holds the
Senate session, is never served.

The view functions are plain functions of ``(store, settings, ...)`` so they can be tested without
an HTTP server.
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware

from .. import __version__
from ..briefing import plain
from ..config import STATIC_DIR, Settings
from ..models import (
    BOT_TITLES,
    BOTS,
    KILL_REASONS,
    KIND_CONGRESS_TRADE,
    SOURCE_LABELS,
    SOURCES,
    SRC_FORM4,
    SRC_HOUSE,
    SRC_POLYMARKET,
    SRC_SENATE,
    kill_label,
    ptr_trade,
)
from ..paper import BENCHMARK, CLOSED, OPEN, SKIPPED, position_view, summarize
from ..scoring import load_rubric
from ..scoring.rubric import RubricError
from ..scoring.score import VETO_CODES
from ..store import KV_SAMPLE_DESK, Store
from ..timeutil import iso, utcnow

if TYPE_CHECKING:
    from ..engine import Engine

log = logging.getLogger("insiderdesk.web")

KIND_LABELS = {
    "insider_buy": "Insider buy",
    "congress_trade": "Congress trade",
    "whale_cluster": "Whale cluster",
}
WINDOWS = {"session": None, "24h": 24, "7d": 24 * 7, "30d": 24 * 30, "all": None}
SOURCE_BOT = {SRC_FORM4: "form4", SRC_HOUSE: "congress", SRC_SENATE: "congress", SRC_POLYMARKET: "whales"}
LAG_SOURCES = (SRC_FORM4, SRC_HOUSE, SRC_SENATE)
LAG_LIMIT_DAYS = {SRC_HOUSE: 45, SRC_SENATE: 45}  # the STOCK Act's outer limit for a PTR
EXPLORER_TX = "https://polygonscan.com/tx/"

CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; connect-src 'self'; "
    "base-uri 'none'; frame-ancestors 'none'; require-trusted-types-for 'script'; trusted-types 'none'"
)  # the Trusted Types directives repeat the page's own meta tag, so the header alone also enforces them
LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1")  # always answered to, whatever the bind address


# --- helpers --------------------------------------------------------------------------------------
def window_since(store: Store, key: str) -> tuple[str | None, str]:
    """Resolve a window key to ``(since_iso, label)``."""
    if key not in WINDOWS:
        raise ValueError(f"unknown window {key!r}; choose from {', '.join(WINDOWS)}")
    if key == "session":
        started = store.kv_get("session_started_at")
        return started, "since the desk opened" if started else "since the desk opened (not started yet)"
    if key == "all":
        return None, "all time"
    hours = WINDOWS[key]
    return iso(utcnow() - timedelta(hours=hours)), f"last {key}"


def _reasons(reasons: dict[str, int], limit: int | None = None) -> list[dict[str, Any]]:
    rows = [{"code": code, "label": kill_label(code), "n": n} for code, n in reasons.items()]
    rows.sort(key=lambda r: -r["n"])
    return rows[:limit] if limit else rows


def _pct(part: int, whole: int) -> float | None:
    return round(100.0 * part / whole, 1) if whole else None


def _trade(row: dict[str, Any]) -> str | None:
    """What a member of Congress did, as the report says it ("bought", "sold puts", ...): a put
    bought takes the sell side of the stock, so ``direction`` alone would call it a sale."""
    if row["kind"] != KIND_CONGRESS_TRADE:
        return None
    bought, instrument, _bet = ptr_trade(row.get("details") or {}, row["direction"])
    verb = "bought" if bought else "sold"
    return f"{verb} {instrument.split()[0]}s" if instrument in ("call option", "put option") else verb


def _veto(detail: dict[str, Any]) -> str | None:
    """Why a veto failed the signal whatever else it scored (dissolved, contradicted on chain)."""
    if detail.get("vetoed") is not True:
        return None
    parts = (c for c in detail.get("components") or [] if isinstance(c, dict))
    return next((str(c.get("reason") or c["code"]) for c in parts if c.get("code") in VETO_CODES), None)


def _signal_view(row: dict[str, Any], *, full: bool = False) -> dict[str, Any]:
    detail = row.get("score_detail") or {}
    out = {
        "id": row["id"],
        "kind": row["kind"],
        "kind_label": KIND_LABELS.get(row["kind"], row["kind"]),
        "bot": row["bot"],
        "subject": row["subject"],
        "subject_name": row["subject_name"],
        "actor": row["actor"],
        "actor_role": row["actor_role"],
        "direction": row["direction"],
        "trade": _trade(row),
        "amount_usd": row["amount_usd"],
        "amount_min": row["amount_min"],
        "amount_max": row["amount_max"],
        "quantity": row["quantity"],
        "entry_price": row["entry_price"],
        "event_time": row["event_time"],
        "published_at": row["published_at"],
        "official_url": row["official_url"],
        "status": row["status"],
        "kill_reason": row["kill_reason"],
        "kill_reason_label": kill_label(row["kill_reason"]),
        "score": row["score"],
        "threshold": detail.get("threshold"),
        "components": detail.get("components") or [],
        "veto": _veto(detail),
        "is_backfill": bool(row["is_backfill"]),
        "created_at": row["created_at"],
        "scored_at": row["scored_at"],
    }
    if full:
        out["details"] = row.get("details") or {}
        out["evidence"] = detail.get("evidence") or {}
        out["rubric_version"] = detail.get("rubric_version")
    return out


# --- views ----------------------------------------------------------------------------------------
def all_time_stats(store: Store) -> dict[str, dict[str, Any]]:
    """Disclosure lag and visibility for each dated source, over every stored filing."""
    return {
        key: {
            "lag_days": store.lag_stats(key, limit_days=LAG_LIMIT_DAYS.get(key)),
            # Filing stamp -> first sighting by this desk, for reports seen to appear between polls.
            "visibility": store.visibility_stats(key),
        }
        for key in LAG_SOURCES
    }


class AllTimeStats:
    """:func:`all_time_stats` for the terminal, computed again only when filings changed.

    Those figures cover every stored filing, so computing them reads all of that history: a second
    or two once a year of Form 4 volume is stored. Storing or replacing a filing gives it a new id,
    so the figures are kept until the newest filing id changes. The first request computes them
    (requests arriving meanwhile wait for it); after that, figures made stale by a new filing are
    computed again on a background thread, one pass at a time (a request that finds a pass ended since
    it read the figures serves that pass's figures rather than starting another), and every request
    gets the figures already computed without waiting.
    """

    def __init__(self, store: Store):
        self.store = store
        self._lock = threading.Lock()  # held while a pass runs
        self._cached: tuple[int, dict[str, dict[str, Any]]] | None = None  # (newest filing id, figures)

    def get(self) -> dict[str, dict[str, Any]]:
        cached = self._cached
        if cached is not None:
            newest = self._newest_filing()
            if cached[0] != newest and self._lock.acquire(blocking=False):
                current = self._cached  # a pass may have ended since this request read the cache
                if current is not cached:  # then serve what it made; the next request judges it
                    self._lock.release()
                    return current[1]
                try:
                    threading.Thread(
                        target=self._recompute, args=(newest,), name="all-time figures", daemon=True
                    ).start()
                except BaseException:
                    self._lock.release()
                    raise
            return cached[1]
        with self._lock:  # the first figures: wait for whoever computes them
            if self._cached is None:
                newest = self._newest_filing()
                self._cached = (newest, all_time_stats(self.store))
            return self._cached[1]

    def _recompute(self, newest: int) -> None:
        try:
            self._cached = (newest, all_time_stats(self.store))
        except Exception as exc:  # the store closing under it, or a database error: try at the next request
            log.warning("the all-time lag figures were not updated (%s: %s)", type(exc).__name__, exc)
        finally:
            self._lock.release()

    def _newest_filing(self) -> int:
        return int(self.store.scalar("SELECT COALESCE(MAX(id), 0) FROM filings"))


def overview(
    store: Store,
    settings: Settings,
    engine: Engine | None = None,
    window: str = "session",
    *,
    demo: bool = False,
    all_time: AllTimeStats | None = None,
) -> dict[str, Any]:
    since, label = window_since(store, window)
    funnel = store.funnel(since)
    history = store.history_counts()
    # What the funnel leaves out of this window as history, by the funnel's own clocks.
    window_history = store.history_counts(since) if since else history
    runs = store.bot_status(since)
    live = engine.status() if engine is not None else {}
    dated = all_time.get() if all_time is not None else all_time_stats(store)

    sources = []
    for key in SOURCES:
        b = funnel["by_source"].get(key, {})
        scanned = int(b.get("scanned", 0))
        killed = int(b.get("killed", 0))
        sources.append(
            {
                "key": key,
                "label": SOURCE_LABELS[key],
                "bot": SOURCE_BOT[key],
                "scanned": scanned,
                "kept": int(b.get("kept", 0)),
                "killed": killed,
                "unparsed": int(b.get("unparsed", 0)),
                "errors": int(b.get("error", 0)),
                "noise_killed_pct": _pct(killed, scanned),
                "reasons": _reasons(b.get("reasons", {}), 6),
                "history": int(history["by_source"].get(key, 0)),
                "lag_days": dated[key]["lag_days"] if key in dated else None,
                "visibility": dated[key]["visibility"] if key in dated else None,
            }
        )

    bots = []
    for name in BOTS:
        state = dict(live.get(name) or {})
        recorded = runs.get(name) or {}
        bots.append(
            {
                "name": name,
                "title": BOT_TITLES[name],
                "selected": bool(live) and name in (engine.bots if engine else {}),
                "enabled": state.get("enabled"),
                "reason": state.get("reason") or "",
                "running": bool(state.get("running")),
                "next_run_at": state.get("next_run_at"),
                "about": state.get("about") or {},
                "last_run": recorded.get("last_run"),
                "last_ok": recorded.get("last_ok"),
                "totals": recorded.get("totals") or {},
                # Of those totals, the history: a source bot's candidates (``signals``) that are
                # history, or the history signals CONVERGENCE's scorings (``scanned``) scored.
                "history": int(recorded.get("history") or 0),
            }
        )

    try:
        rubric = load_rubric(settings)
        threshold, rubric_version, rubric_error = rubric.threshold, rubric.version, None
    except RubricError as exc:
        threshold, rubric_version, rubric_error = settings.convergence_threshold, None, str(exc)

    return {
        "now": iso(utcnow()),
        "version": __version__,
        "window": {"key": window, "since": since, "label": label},
        "session_started_at": store.kv_get("session_started_at"),
        "engine_attached": engine is not None,
        "demo": demo,
        "funnel": {
            "scanned": funnel["scanned"],
            "killed": funnel["killed"],
            "kept": funnel["kept"],
            "unparsed": funnel["unparsed"],
            "errors": funnel["errors"],
            "noise_killed_pct": funnel["noise_killed_pct"],
            "signals": funnel["signals"],
            "signals_by_kind": funnel["signals_by_kind"],
            "alerts": funnel["alerts"],
        },
        "history": {"records": history["records"], "signals": history["signals"]},  # all time
        # The window's history: older records first observed in it, and the signals made from
        # history first recorded in it, by status. None of it is counted in the funnel.
        "window_history": {
            "records": window_history["records"],
            "by_source": window_history["by_source"],
            "signals": {"total": window_history["signals"], **window_history["signals_by_status"]},
        },
        "sources": sources,
        "kill_reasons": _reasons(funnel["kill_reasons"]),
        "bots": bots,
        "threshold": threshold,
        "rubric_version": rubric_version,
        "rubric_error": rubric_error,
        "config": settings.public_view(),
        "http": engine.http.snapshot() if engine is not None else None,
    }


def tape(store: Store, limit: int = 80, source: str | None = None) -> dict[str, Any]:
    """The newest scanned records across every source, kept or killed, newest first."""
    limit = max(1, min(int(limit), 500))
    items: list[dict[str, Any]] = []
    if source in (None, SRC_FORM4, SRC_HOUSE, SRC_SENATE):
        for f in store.recent_filings(source=source, limit=limit):
            items.append(
                {
                    "id": f"f{f['id']}",
                    "at": f["observed_at"],
                    "published_at": f["published_at"],
                    "source": f["source"],
                    "source_label": SOURCE_LABELS.get(f["source"], f["source"]),
                    "actor": f["actor"],
                    "subject": f["subject"],
                    "subject_name": f["subject_name"],
                    "form_type": f["form_type"],
                    "disposition": f["disposition"],
                    "reason": f["kill_reason"],
                    "reason_label": kill_label(f["kill_reason"]),
                    "rows": f["n_rows"],
                    "kept_rows": f["n_kept"],
                    "url": f["url"],
                    "is_backfill": bool(f["is_backfill"]),
                }
            )
    if source in (None, SRC_POLYMARKET):
        names = {w["address"]: w for w in store.query("SELECT address, name, rank FROM whales")}
        for t in store.query(
            "SELECT * FROM whale_trades ORDER BY observed_at DESC, id DESC LIMIT ?", (limit,)
        ):
            who = names.get(t["address"]) or {}
            items.append(
                {
                    "id": f"w{t['id']}",
                    "at": t["observed_at"],
                    "published_at": t["traded_at"],
                    "source": SRC_POLYMARKET,
                    "source_label": SOURCE_LABELS[SRC_POLYMARKET],
                    "actor": who.get("name") or t["address"],
                    "actor_rank": who.get("rank"),
                    "subject": t["market_slug"] or t["condition_id"],
                    "subject_name": t["title"],
                    "form_type": t["side"],
                    "outcome": t["outcome"],
                    "usd": t["usd"],
                    "price": t["price"],
                    "disposition": t["disposition"],
                    "reason": t["kill_reason"],
                    "reason_label": kill_label(t["kill_reason"]),
                    "url": EXPLORER_TX + t["tx_hash"] if t["tx_hash"] else None,
                    "is_backfill": bool(t["is_backfill"]),
                }
            )
    items.sort(key=lambda i: (i["at"] or "", i["id"]), reverse=True)
    return {"items": items[:limit]}


def signals(store: Store, *, status: str | None = None, kind: str | None = None, limit: int = 60,
            include_backfill: bool = False) -> dict[str, Any]:  # fmt: skip
    statuses = [s for s in (status or "").split(",") if s] or None
    rows = store.signals(status=statuses, kind=kind or None, include_backfill=include_backfill,
                         limit=max(1, min(int(limit), 500)))  # fmt: skip
    return {"items": [_signal_view(r) for r in rows]}


def _row_number(details: Any) -> str | None:
    """A row's own number in its report, as the signal's key and its "row N" give it: a congressional
    report numbers its rows, and the listing order (``seq``) can run the other way."""
    row = details.get("row") if isinstance(details, dict) else None
    return None if row is None or isinstance(row, (dict, list)) else str(row)


def signal_detail(store: Store, signal_id: int) -> dict[str, Any] | None:
    row = store.get_signal(signal_id)
    if row is None:
        return None
    out = _signal_view(row, full=True)
    alert = store.query_one("SELECT * FROM alerts WHERE signal_id = ?", (signal_id,))
    out["alert"] = _alert_view(alert) if alert else None
    filings = []
    for fid in row.get("filing_ids") or []:
        f = store.get_filing(int(fid))
        if f is None:
            continue
        filings.append(
            {
                "id": f["id"],
                "source": f["source"],
                "ext_id": f["ext_id"],
                "url": f["url"],
                "published_at": f["published_at"],
                "rows": [
                    {
                        "seq": t["seq"],
                        "row": _row_number(t["details"]),
                        "tx_code": t["tx_code"],
                        "direction": t["direction"],
                        "disposition": t["disposition"],
                        "kill_reason": t["kill_reason"],
                        "kill_reason_label": kill_label(t["kill_reason"]),
                        "actor": t["actor"],
                        "ticker": t["ticker"],
                        "asset_name": t["asset_name"],
                        "tx_date": t["tx_date"],
                        "shares": t["shares"],
                        "price": t["price"],
                        "value": t["value"],
                        "amount_min": t["amount_min"],
                        "amount_max": t["amount_max"],
                        "owner": t["owner"],
                    }
                    for t in store.filing_rows(f["id"])
                ],
            }
        )
    out["filings"] = filings
    return out


def _alert_view(a: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": a["id"],
        "signal_id": a["signal_id"],
        "kind": a["kind"],
        "kind_label": KIND_LABELS.get(a["kind"], a["kind"]),
        "subject": a["subject"],
        "score": a["score"],
        "lines": plain(a["brief"]).split("\n"),
        "created_at": a["created_at"],
        "delivered_at": a["delivered_at"],
        "channel": a["channel"],
        "delivery_error": a["delivery_error"],
        "attempts": a["attempts"],
        # pending (still being tried), delivered, withdrawn or given_up (never sent), and why
        "status": a.get("status"),
        "status_reason": a.get("status_reason"),
        "official_url": a.get("official_url"),
    }


def alerts(store: Store, limit: int = 30) -> dict[str, Any]:
    return {"items": [_alert_view(a) for a in store.recent_alerts(limit=max(1, min(int(limit), 200)))]}


def paper(store: Store, settings: Settings, engine: Engine | None = None) -> dict[str, Any]:
    positions = store.paper_positions()
    return {
        "stake_usd": settings.paper_stake_usd,
        "hold_days": settings.paper_hold_days,
        "benchmark": BENCHMARK,
        "summary": summarize(positions),
        "positions": [position_view(p) for p in positions],
        "ledger": dict(engine.ledger_state) if engine is not None else None,
    }


def whales(store: Store) -> dict[str, Any]:
    rows = store.tracked_whales()
    return {
        "tracked": [
            {
                "rank": w["rank"],
                "address": w["address"],
                "name": w["name"],
                "pnl": w["pnl"],
                "volume": w["volume"],
            }
            for w in rows
        ],
        "updated_at": max((w["updated_at"] for w in rows), default=None),
    }


def rubric_view(settings: Settings) -> dict[str, Any]:
    r = load_rubric(settings)
    return {
        "version": r.version,
        "threshold": r.threshold,
        "alert_cooldown_hours": r.alert_cooldown_hours,
        "realert_min_gain": r.realert_min_gain,
        "insider_buy": r.insider_buy,
        "congress_trade": r.congress_trade,
        "whale_cluster": r.whale_cluster,
        "kill_reasons": KILL_REASONS,
    }


def state_token(store: Store) -> dict[str, Any]:
    """A cheap fingerprint of everything the terminal shows; it changes whenever a refresh is due."""
    parts = [
        store.scalar("SELECT COALESCE(MAX(id), 0) FROM filings"),
        store.scalar("SELECT COALESCE(MAX(id), 0) FROM whale_trades"),
        store.scalar("SELECT COALESCE(MAX(id), 0) FROM bot_runs"),
        store.scalar("SELECT COUNT(*) FROM bot_runs WHERE finished_at IS NULL"),  # a run ending changes it
        store.scalar("SELECT COALESCE(MAX(COALESCE(scored_at, updated_at)), '') FROM signals"),
        store.scalar("SELECT COALESCE(MAX(id), 0) || ':' || COUNT(delivered_at) FROM alerts"),
        # Every ledger change shows: a market closed at its resolution can be stamped before the
        # latest mark, and a note can go without anything else changing.
        store.scalar(
            "SELECT COUNT(*) || ':' || TOTAL(status = ?) || ':' || TOTAL(status = ?) || ':' || TOTAL(status = ?) "
            "|| ':' || TOTAL(entry_price) || ':' || TOTAL(last_price) || ':' || COUNT(benchmark_entry) || ':' "
            "|| COUNT(benchmark_last) || ':' || TOTAL(LENGTH(note)) || ':' "
            "|| COALESCE(MAX(COALESCE(last_at, created_at)), '') FROM paper_positions",
            (OPEN, CLOSED, SKIPPED),
        ),
    ]
    return {"token": "|".join(str(p) for p in parts)}


# --- app ------------------------------------------------------------------------------------------
def _is_port(text: str) -> bool:
    """ASCII digits only: ``str.isdigit`` alone also passes '²', which no port is."""
    return text.isascii() and text.isdigit()


def host_name(header: str | None) -> str | None:
    """The name in a Host header (``name``, ``name:port``, ``[v6]`` or ``[v6]:port``), lower-cased and
    without brackets; None when the header is missing or cannot be read."""
    value = (header or "").strip().lower()
    if value.startswith("["):
        name, closed, rest = value[1:].partition("]")
        port_ok = not rest or (rest[0] == ":" and _is_port(rest[1:]))
        return name if closed and port_ok and name else None
    name, colon, port = value.partition(":")
    return name if name and (not colon or _is_port(port)) else None


def allowed_hosts(settings: Settings) -> frozenset[str]:
    """The names the terminal answers to: 127.0.0.1, localhost, [::1], the address it is bound to and
    ``INSIDERDESK_ALLOWED_HOSTS``. A port in a configured name is ignored, brackets are optional."""
    names = set(LOCAL_HOSTS)
    for configured in (settings.host, *settings.allowed_hosts):
        value = configured.strip().lower()
        name = value if value.count(":") > 1 and not value.startswith("[") else host_name(value)  # bare IPv6
        if name:
            names.add(name)
    return frozenset(names)


class _Headers(BaseHTTPMiddleware):
    def __init__(self, app: Any, allowed: frozenset[str]) -> None:
        super().__init__(app)
        self.allowed = allowed

    async def dispatch(self, request, call_next):
        if host_name(request.headers.get("host")) in self.allowed:
            response = await call_next(request)
        else:
            # DNS rebinding: a page on another site can make the browser send its requests here under
            # a name that site controls, and read the answers as its own. Such a request carries that
            # name in its Host header, so it is refused before any route runs.
            response = PlainTextResponse("Invalid host header", status_code=400)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Content-Security-Policy", CSP)
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response


def create_app(
    settings: Settings, store: Store | None = None, engine: Engine | None = None, *, demo: bool = False
) -> FastAPI:
    """Build the terminal app. Pass the running ``engine`` to show live bot state; without it the
    app still serves everything recorded in the database (``insiderdesk serve``). ``demo`` marks a
    database of fictional sample records (``insiderdesk demo``) so the page can say so. A request
    under a host name outside :func:`allowed_hosts` gets 400."""
    store = store or (engine.store if engine is not None else Store(settings.db_path, readonly=True))
    all_time = AllTimeStats(store)
    demo = demo or store.kv_get(KV_SAMPLE_DESK) is not None  # a sample kept with demo --keep, served
    app = FastAPI(title="insiderdesk", version=__version__, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(_Headers, allowed=allowed_hosts(settings))

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {"ok": True, "version": __version__}

    @app.get("/api/state")
    def api_state() -> dict[str, Any]:
        return state_token(store)

    @app.get("/api/overview")
    def api_overview(window: str = Query("session")) -> dict[str, Any]:
        if window not in WINDOWS:
            raise HTTPException(400, f"window must be one of: {', '.join(WINDOWS)}")
        return overview(store, settings, engine, window, demo=demo, all_time=all_time)

    @app.get("/api/tape")
    def api_tape(limit: int = Query(80, ge=1, le=500), source: str | None = None) -> dict[str, Any]:
        if source is not None and source not in SOURCES:
            raise HTTPException(400, f"source must be one of: {', '.join(SOURCES)}")
        return tape(store, limit, source)

    @app.get("/api/signals")
    def api_signals(
        status: str | None = None,
        kind: str | None = None,
        limit: int = Query(60, ge=1, le=500),
        backfill: bool = False,
    ) -> dict[str, Any]:
        return signals(store, status=status, kind=kind, limit=limit, include_backfill=backfill)

    @app.get("/api/signals/{signal_id}")
    def api_signal(signal_id: int) -> dict[str, Any]:
        found = signal_detail(store, signal_id)
        if found is None:
            raise HTTPException(404, "no such signal")
        return found

    @app.get("/api/alerts")
    def api_alerts(limit: int = Query(30, ge=1, le=200)) -> dict[str, Any]:
        return alerts(store, limit)

    @app.get("/api/paper")
    def api_paper() -> dict[str, Any]:
        return paper(store, settings, engine)

    @app.get("/api/whales")
    def api_whales() -> dict[str, Any]:
        return whales(store)

    @app.get("/api/rubric")
    def api_rubric() -> Any:
        try:
            view = rubric_view(settings)
        except RubricError as exc:  # the desk answers; its rubric setting is what is wrong, and says why
            return {"error": str(exc)}
        try:  # load_rubric refuses what JSON cannot carry; anything that still slips by is said, not a 500
            body = json.dumps(
                jsonable_encoder(view), ensure_ascii=False, allow_nan=False, separators=(",", ":")
            ).encode("utf-8")  # here, not in Response(): a lone surrogate fails only at this step
        except (TypeError, ValueError, RecursionError) as exc:
            log.warning("the scoring rubric loaded but cannot be served: %s: %s", type(exc).__name__, exc)
            return {
                "error": f"the scoring rubric loaded but cannot be served as JSON ({type(exc).__name__}: {exc})"
            }
        return Response(body, media_type="application/json")

    index = STATIC_DIR / "index.html"

    @app.get("/", include_in_schema=False)
    def root() -> Any:
        if not index.exists():
            return JSONResponse(
                {"error": "terminal files are missing from this installation"}, status_code=500
            )
        return FileResponse(index, headers={"Cache-Control": "no-cache"})

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app
