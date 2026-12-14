"""The paper ledger: an honest scoreboard for the alerts. It never places an order.

Every delivered brief gets one hypothetical position of ``PAPER_STAKE_USD``. The rules are fixed in
advance and are the same for every alert, so the result cannot be flattered after the fact:

* **The clock is the delivery.** A brief is a call only once it has reached a reader, so every
  rule below counts from when it was delivered, not from when it was written. A brief still being
  retried gets its position once it is delivered; one given up is recorded as ``skipped`` with
  the reason; a withdrawn one (its call taken back before it went out) is not recorded.
* **Stocks** (insider buys, congressional *purchases*): enter at the close of the first regular
  session a reader of the brief could still trade - the day it was delivered when that was at
  least 15 minutes before that day's close (by 15:45 ET, or by 12:45 ET on the NYSE's 13:00
  early-close days), otherwise the next session. The insider's own price, or the close on the day
  of the trade, is not a price anyone reading a filing could have got.
* **Exit** at the first close ``PAPER_HOLD_DAYS`` calendar days after entry (default 90). Until
  then the position is marked at the latest regular-session price.
* **Benchmark**: the same dollars put into SPY at the same closes. A closed position is compared
  with SPY's own close on its exit day; while that is unknown (SPY could not be read when the
  position closed) the comparison stays blank until a later refresh reads it. An open position is
  compared with SPY at the moment of its mark (a live quote with SPY's live quote of the same
  session, a close with SPY's close of the same day), otherwise not at all.
* **Congressional sales and option trades** are recorded as ``skipped``: the ledger is long-only
  and a PTR does not disclose strike or expiry.
* **Prediction markets**: enter at the best ask when the ledger first sees the delivered alert,
  mark at the best bid, settle at the market's payout, stamped when the market resolved (when the
  settlement hook says; otherwise when the ledger noticed). A market that turns out to have resolved
  before the entry is recorded as ``skipped``: nobody could have bought that ask.
* No fees, no dividends, no leverage, no compounding.

Prices come from the optional, unofficial quote helper (``PRICE_PROVIDER``); with it switched off
stock positions stay ``pending`` with that reason, and the give-up clock (``GIVE_UP_DAYS``) runs
only while prices are on, so they still enter at their own first close once prices are switched
on. Entry prices are re-read from the price series on every refresh, so a later stock split
cannot distort the result. A price or a close of zero or less is never an entry, a mark, an exit
or an SPY value. A bar of the series that cannot be read is left out, with a log line when the
count of such bars changes; a series of which no bar can be read is a failed lookup.

A pending position that cannot be priced keeps the reason and is recorded as ``skipped`` only
after its lookups have failed for more than ``GIVE_UP_DAYS`` in a row, counted from the first
failure of the run (kept in the store). A lookup that works ends the run, and so does a gap of
more than ``GIVE_UP_DAYS`` without any lookup: one failure after the desk was off is not ten days
of failures. A lookup that failed on a request or on an answer that is not JSON logs that cause;
any other error (a defect, say) is counted as an error of the round and gives nothing up.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import date, datetime, time, timedelta
from typing import Any

from .config import Settings
from .http import Http
from .models import DIR_BUY, KIND_CONGRESS_TRADE, KIND_INSIDER_BUY, KIND_WHALE_CLUSTER
from .sources import prices
from .store import ALERT_DELIVERED, ALERT_GIVEN_UP, ALERT_PENDING, Store
from .timeutil import iso, nyse_close_at, parse_date, parse_iso, to_eastern, utcnow

log = logging.getLogger("insiderdesk.paper")


def _for_log(value: Any) -> str:
    """``value`` for one log line: a line break or another unprintable character in it is written as
    an escape (``\\n``, ``\\x1b``), so a market's title or an error from a source cannot start a line
    of its own in the log (S08)."""
    return repr(str(value))[1:-1]


VENUE_EQUITY = "equity"
VENUE_POLYMARKET = "polymarket"
PENDING, OPEN, CLOSED, SKIPPED = "pending", "open", "closed", "skipped"

BENCHMARK = "SPY"
ENTRY_MARGIN = timedelta(minutes=15)  # an alert closer than this to a close enters at the next close
SETTLE_AFTER = time(16, 15)  # a daily bar counts as final from this time on
GIVE_UP_DAYS = 10  # a position that still cannot be priced after this long is recorded as skipped
NO_PRICE_SOURCE = "no price source (PRICE_PROVIDER=none)"
PRICES_ON_KEY = "paper_prices_on_since"  # store kv: when stock prices were last switched on
UNPRICED_KEY = "paper_unpriced:{id}"  # store kv: a pending position's run of failed lookups
REFRESH_SECONDS = 900.0
HISTORY_PAD_DAYS = 7

History = Callable[[Http, str, date, date], Awaitable[tuple[prices.Quote, list[prices.Bar]]]]
# (http, token_id) -> (best_bid, best_ask); either may be None when that side of the book is empty.
TokenTop = Callable[[Http, str], Awaitable[tuple[float | None, float | None]]]
# (http, condition_id, token_id) -> payout per token once the market has resolved, else None; or
# (payout, resolved_at) from a hook that knows when the market resolved.
Settlement = Callable[[Http, str, str], Awaitable[float | tuple[float, str | None] | None]]


# --- calendar rules ---------------------------------------------------------------------------------
def entry_session(alerted_at: datetime) -> date:
    """The first calendar day whose regular session a reader of the alert could still trade."""
    local = to_eastern(alerted_at)
    day = local.date()
    return day if local <= nyse_close_at(day) - ENTRY_MARGIN else day + timedelta(days=1)


def is_final(day: str, now: datetime) -> bool:
    """A daily bar is final once its session has closed (plus a settling margin).

    Early-close days wait for 16:15 too: that is after any close, so a bar is never taken as final
    while its session may still be trading."""
    d = date.fromisoformat(day)
    local = to_eastern(now)
    return d < local.date() or (d == local.date() and local.time() >= SETTLE_AFTER)


def close_stamp(day: str) -> str:
    """UTC timestamp of the close of ``day`` (16:00 ET, or 13:00 ET on an early-close day)."""
    return iso(nyse_close_at(date.fromisoformat(day)))


def session_day(stamp: str | None) -> str | None:
    dt = parse_iso(stamp)
    return to_eastern(dt).date().isoformat() if dt else None


# --- what to hold for an alert ----------------------------------------------------------------------
def plan(alert: dict[str, Any]) -> tuple[str, str, str, str | None]:
    """``(venue, instrument, label, skip_reason)`` for an alert row joined with its signal."""
    kind = alert["kind"]
    details = alert.get("details") or {}
    subject = str(alert.get("subject") or "")
    name = str(alert.get("subject_name") or subject)
    if kind == KIND_WHALE_CLUSTER:
        token = str(details.get("token_id") or "")
        label = f"{details.get('outcome') or '?'} - {name}"
        if not token or not details.get("condition_id"):
            return VENUE_POLYMARKET, token or subject, label, "the alert carries no outcome token to price"
        return VENUE_POLYMARKET, token, label, None
    label = f"{subject} - {name}" if name and name != subject else subject
    if kind == KIND_CONGRESS_TRADE:
        if alert.get("direction") != DIR_BUY:
            return VENUE_EQUITY, subject, label, "sale disclosure: the ledger is long-only"
        if details.get("asset_type") == "option":
            return VENUE_EQUITY, subject, label, "option trade: a PTR does not disclose strike or expiry"
    elif kind != KIND_INSIDER_BUY:
        return VENUE_EQUITY, subject, label, f"no ledger rule for {kind}"
    if not subject or subject.upper().startswith("CIK"):
        return VENUE_EQUITY, subject, label, "the issuer has no exchange ticker"
    return VENUE_EQUITY, subject.upper(), label, None


# --- reporting --------------------------------------------------------------------------------------
def position_view(p: dict[str, Any]) -> dict[str, Any]:
    """A stored position plus the numbers derived from it (value, P&L, benchmark)."""
    out = dict(p)
    stake = float(p.get("stake_usd") or 0.0)
    price = p.get("exit_price") if p.get("status") == CLOSED else p.get("last_price")
    value = pnl = ret = bench_ret = None
    if p.get("status") in (OPEN, CLOSED) and p.get("quantity") is not None and price is not None:
        value = round(float(p["quantity"]) * float(price), 2)
        pnl = round(value - stake, 2)
        ret = round(100.0 * pnl / stake, 2) if stake else None
        # For a closed position benchmark_last is SPY's close on the exit day, or None until known.
        if p.get("benchmark_entry") and p.get("benchmark_last") is not None:
            bench_ret = round(100.0 * (float(p["benchmark_last"]) / float(p["benchmark_entry"]) - 1.0), 2)
    out.update(
        value_usd=value,
        pnl_usd=pnl,
        return_pct=ret,
        benchmark_return_pct=bench_ret,
        excess_return_pct=round(ret - bench_ret, 2) if ret is not None and bench_ret is not None else None,
    )
    return out


def summarize(positions: list[dict[str, Any]]) -> dict[str, Any]:
    """Totals over the ledger. Only positions with an entry price count towards money figures."""
    views = [position_view(p) for p in positions]
    counts = {s: sum(1 for v in views if v.get("status") == s) for s in (PENDING, OPEN, CLOSED, SKIPPED)}
    priced = [v for v in views if v["value_usd"] is not None]
    staked = round(sum(float(v["stake_usd"]) for v in priced), 2)
    value = round(sum(v["value_usd"] for v in priced), 2)
    benched = [v for v in priced if v["benchmark_return_pct"] is not None]
    bench_staked = round(sum(float(v["stake_usd"]) for v in benched), 2)
    bench_pnl = round(sum(float(v["stake_usd"]) * v["benchmark_return_pct"] / 100.0 for v in benched), 2)
    same_pnl = round(sum(v["pnl_usd"] for v in benched), 2)
    by_venue: dict[str, dict[str, Any]] = {}
    for v in priced:
        b = by_venue.setdefault(v["venue"], {"positions": 0, "staked_usd": 0.0, "value_usd": 0.0})
        b["positions"] += 1
        b["staked_usd"] = round(b["staked_usd"] + float(v["stake_usd"]), 2)
        b["value_usd"] = round(b["value_usd"] + v["value_usd"], 2)
    for b in by_venue.values():
        b["pnl_usd"] = round(b["value_usd"] - b["staked_usd"], 2)
    return {
        "positions": len(views),
        **counts,
        "priced": len(priced),
        "staked_usd": staked,
        "value_usd": value,
        "pnl_usd": round(value - staked, 2),
        "return_pct": round(100.0 * (value - staked) / staked, 2) if staked else None,
        "winners": sum(1 for v in priced if v["pnl_usd"] > 0),
        "losers": sum(1 for v in priced if v["pnl_usd"] < 0),
        # Benchmark comparison covers stock positions only (prediction markets have no SPY twin).
        "benchmark": {
            "symbol": BENCHMARK,
            "positions": len(benched),
            "staked_usd": bench_staked,
            "pnl_usd": same_pnl,
            "benchmark_pnl_usd": bench_pnl,
            "excess_pnl_usd": round(same_pnl - bench_pnl, 2),
        },
        "by_venue": by_venue,
    }


# --- the ledger -------------------------------------------------------------------------------------
class Ledger:
    def __init__(
        self,
        settings: Settings,
        store: Store,
        http: Http,
        *,
        now: Callable[[], datetime] = utcnow,
        history: History | None = None,
        token_top: TokenTop | None = None,
        settlement: Settlement | None = None,
    ):
        self.settings = settings
        self.store = store
        self.http = http
        self.now = now
        self._history = history or prices.history
        self._token_top = token_top
        self._settlement = settlement
        self._unread: dict[str, int] = {}  # per ticker: bars of its last series that could not be read

    def enabled(self) -> tuple[bool, str]:
        if self.settings.paper_stake_usd <= 0:
            return False, "PAPER_STAKE_USD is 0"
        return True, ""

    # -- opening -------------------------------------------------------------------------------------
    def open_new(self) -> int:
        """Create a ledger row for every delivered brief that does not have one yet. A brief is a
        call only once it has reached a reader: one still being retried gets its row when it is
        delivered, one given up gets a skipped row with the reason, a withdrawn one (its call taken
        back) gets none. No network."""
        # Rows an earlier version booked before the brief went out: booked again on delivery.
        self.store.execute(
            "DELETE FROM paper_positions WHERE id IN (SELECT p.id FROM paper_positions p "
            "JOIN alerts a ON a.id = p.alert_id WHERE a.status = ? OR (a.status = ? AND p.status != ?))",
            (ALERT_PENDING, ALERT_GIVEN_UP, SKIPPED),
        )
        rows = self.store.query(
            "SELECT a.id AS alert_id, a.kind, a.subject, a.status AS alert_status, a.status_reason, "
            "s.subject_name, s.direction, s.details FROM alerts a JOIN signals s ON s.id = a.signal_id "
            "LEFT JOIN paper_positions p ON p.alert_id = a.id WHERE p.id IS NULL AND a.status IN (?, ?) "
            "ORDER BY a.id",
            (ALERT_DELIVERED, ALERT_GIVEN_UP),
        )
        opened = 0
        for alert in rows:
            venue, instrument, label, skip = plan(alert)
            if alert["alert_status"] == ALERT_GIVEN_UP:
                skip = f"never delivered: {alert['status_reason'] or 'given up'}"[:300]
            position_id, created = self.store.create_paper_position(
                alert["alert_id"],
                venue=venue,
                instrument=instrument,
                label=label[:200],
                stake_usd=float(self.settings.paper_stake_usd),
                note=skip or "",
            )
            if not created:
                continue
            opened += 1
            if skip:
                self.store.update_paper_position(position_id, status=SKIPPED)
        return opened

    # -- pricing -------------------------------------------------------------------------------------
    async def refresh(self) -> dict[str, int]:
        """Open rows for new alerts, then enter, mark and close positions. Returns what changed."""
        out = {"opened": self.open_new(), "entered": 0, "marked": 0, "closed": 0, "benchmarked": 0,
               "skipped": 0, "errors": 0}  # fmt: skip
        prices_on = self._prices_on_since()
        live = self.store.paper_positions(status=(PENDING, OPEN))
        equities = [p for p in live if p["venue"] == VENUE_EQUITY]
        await self._refresh_equities(equities, self._closed_without_benchmark(), prices_on, out)
        await self._refresh_markets([p for p in live if p["venue"] == VENUE_POLYMARKET], out)
        return out

    def _prices_on_since(self) -> datetime | None:
        """Since when stock prices have been on (kept in the store), or None while they are off."""
        if self.settings.price_provider == "none":
            if self.store.kv_get(PRICES_ON_KEY) is not None:
                self.store.kv_delete(PRICES_ON_KEY)
            return None
        stored = self.store.kv_get(PRICES_ON_KEY)
        since = parse_iso(stored) if isinstance(stored, str) else None
        if since is None:
            # Prices have just been switched on: "no price source" no longer applies to any position.
            # An earlier version also gave stock positions up after ten days without one; they wait
            # for their own entry close again, like any pending position.
            self.store.execute(
                "UPDATE paper_positions SET note = '' WHERE venue = ? AND status IN (?, ?) AND note = ?",
                (VENUE_EQUITY, PENDING, OPEN, NO_PRICE_SOURCE),
            )
            self.store.execute(
                "UPDATE paper_positions SET status = ?, note = '' WHERE status = ? AND venue = ? AND note = ?",
                (PENDING, SKIPPED, VENUE_EQUITY, f"never priced: {NO_PRICE_SOURCE}"),
            )
            since = self.now()
            self.store.kv_set(PRICES_ON_KEY, iso(since))
        return since

    def _closed_without_benchmark(self) -> list[dict[str, Any]]:
        """Closed stock positions still missing SPY's entry or exit close (SPY could not be read when
        they closed). Only their SPY twin is completed later; the stock leg stays as it closed."""
        return self.store.query(
            "SELECT p.*, COALESCE(a.delivered_at, a.created_at) AS alerted_at FROM paper_positions p "
            "JOIN alerts a ON a.id = p.alert_id "
            "WHERE p.status = ? AND p.venue = ? AND p.entry_at IS NOT NULL AND p.exit_at IS NOT NULL "
            "AND (p.benchmark_entry IS NULL OR p.benchmark_last IS NULL) ORDER BY p.id",
            (CLOSED, VENUE_EQUITY),
        )

    def _note(self, p: dict[str, Any], why: str) -> None:
        if (p.get("note") or "") != why[:300]:
            self.store.update_paper_position(p["id"], note=why[:300])

    def _give_up(
        self, p: dict[str, Any], why: str, out: dict[str, int], clock_from: datetime | None = None
    ) -> None:
        """A pending position that cannot be priced: note why, and skip it once it is hopeless.

        The clock runs from the first failed lookup of the current run, kept in the store, or from
        ``clock_from`` when that is later (stock prices were off until then, and a position cannot
        be priced without a source). A gap of more than GIVE_UP_DAYS since the last failed lookup
        (the desk was off) starts a new run, and so does a lookup that works (:meth:`_priced`)."""
        if p["status"] != PENDING:
            self._note(p, why)
            return
        now = self.now()
        key = UNPRICED_KEY.format(id=p["id"])
        seen = self.store.kv_get(key)
        first = parse_iso(seen.get("first")) if isinstance(seen, dict) else None
        last = parse_iso(seen.get("last")) if isinstance(seen, dict) else None
        if first is None or last is None or now - last > timedelta(days=GIVE_UP_DAYS):
            first = now
        start = max(first, clock_from) if clock_from is not None else first
        if now - start > timedelta(days=GIVE_UP_DAYS):
            self.store.update_paper_position(p["id"], status=SKIPPED, note=f"never priced: {why}"[:300])
            self.store.kv_delete(key)
            out["skipped"] += 1
        else:
            self.store.kv_set(key, {"first": iso(first), "last": iso(now)})
            self._note(p, why)

    def _priced(self, p: dict[str, Any]) -> None:
        """A lookup for ``p`` worked: a later failure starts the give-up clock again."""
        key = UNPRICED_KEY.format(id=p["id"])
        if self.store.kv_get(key) is not None:
            self.store.kv_delete(key)

    async def _refresh_equities(
        self,
        positions: list[dict[str, Any]],
        unbenched: list[dict[str, Any]],
        prices_on: datetime | None,
        out: dict[str, int],
    ) -> None:
        if not positions and not unbenched:
            return
        if self.settings.price_provider == "none":
            # No price source, so no give-up clock: pending positions wait and open ones keep their
            # last mark, each with the reason.
            for p in positions:
                self._note(p, NO_PRICE_SOURCE)
            return
        now = self.now()
        today = to_eastern(now).date()

        def start_of(group: list[dict[str, Any]]) -> date:
            days = [parse_date(p.get("alerted_at")) or today for p in group]
            return min(days) - timedelta(days=HISTORY_PAD_DAYS)

        bench_quote: prices.Quote | None = None
        bench_bars: list[prices.Bar] = []
        try:
            start = start_of(positions + unbenched)
            bench_quote, bars = await self._history(self.http, BENCHMARK, start, today)
            self._report_unread(BENCHMARK, bench_quote)
            bench_bars = [b for b in bars if b.close > 0 and is_final(b.day, now)]
        except Exception as exc:  # the comparison is optional: keep pricing the positions
            log.warning("paper ledger: no %s benchmark this round: %s", BENCHMARK, _for_log(exc))
        for p in unbenched:
            self._fill_benchmark(p, bench_bars, out)

        by_ticker: dict[str, list[dict[str, Any]]] = {}
        for p in positions:
            by_ticker.setdefault(p["instrument"], []).append(p)
        for ticker, group in by_ticker.items():
            try:
                quote, bars = await self._history(self.http, ticker, start_of(group), today)
            except prices.PriceError as exc:
                cause = exc.__cause__  # a failed request or an answer that is not JSON: say what failed
                if cause is not None:
                    log.warning(
                        "paper ledger: no price for %s: %s (%s: %s)",
                        _for_log(ticker),
                        _for_log(exc),
                        type(cause).__name__,
                        _for_log(cause),
                    )
                for p in group:
                    self._give_up(p, str(exc), out, clock_from=prices_on)
                continue
            except Exception as exc:
                out["errors"] += 1
                log.warning("paper ledger: price lookup failed for %s: %s", _for_log(ticker), _for_log(exc))
                continue
            self._report_unread(ticker, quote)
            final = [b for b in bars if b.close > 0 and is_final(b.day, now)]  # 0 or less is no price
            for p in group:
                self._priced(p)
                try:
                    self._update_equity(p, quote, final, bench_quote, bench_bars, out)
                except Exception:
                    out["errors"] += 1
                    log.exception("paper ledger: could not update position %s", p.get("id"))

    def _report_unread(self, ticker: str, quote: prices.Quote) -> None:
        """Log once, not at every round, that bars of a series could not be read and are left out."""
        unread = quote.unread_bars
        if unread != self._unread.get(ticker, 0):
            self._unread[ticker] = unread
            if unread:
                what = "1 bar" if unread == 1 else f"{unread} bars"
                log.warning(
                    "paper ledger: %s of the price series for %s could not be read: left out",
                    what,
                    _for_log(ticker),
                )

    def _fill_benchmark(self, p: dict[str, Any], bench_bars: list[prices.Bar], out: dict[str, int]) -> None:
        """Complete a closed position's SPY twin from SPY's own closes on its entry and exit days."""
        closes = {b.day: b.close for b in bench_bars}
        found = {
            "benchmark_entry": closes.get(session_day(p.get("entry_at")) or ""),
            "benchmark_last": closes.get(session_day(p.get("exit_at")) or ""),
        }
        fields = {k: v for k, v in found.items() if v is not None and v != p.get(k)}
        if not fields:
            return
        self.store.update_paper_position(p["id"], **fields)
        if all(fields.get(k, p.get(k)) is not None for k in found):
            out["benchmarked"] += 1

    def _update_equity(
        self,
        p: dict[str, Any],
        quote: prices.Quote,
        final: list[prices.Bar],
        bench_quote: prices.Quote | None,
        bench_bars: list[prices.Bar],
        out: dict[str, int],
    ) -> None:
        stake = float(p["stake_usd"])
        # The lookup worked: the reason an earlier one failed no longer holds, whatever comes next.
        fields: dict[str, Any] = {"note": ""} if p.get("note") else {}
        if p["status"] == PENDING:
            alerted = parse_iso(p.get("alerted_at")) or self.now()
            bar = prices.close_on_or_after(final, entry_session(alerted).isoformat())
        else:
            entry_day = session_day(p.get("entry_at"))
            bar = next((b for b in final if b.day == entry_day), None)
        if bar is None or bar.close <= 0:
            # Not entered yet (the entry session has not closed), or the entry session fell out of
            # the series: keep what is stored, less the note of a failed lookup.
            if fields:
                self.store.update_paper_position(p["id"], **fields)
            return
        if p["status"] == PENDING:
            fields.update(status=OPEN, entry_at=close_stamp(bar.day), note="")
            out["entered"] += 1
        # Re-read the entry close every time: a later split rewrites the whole series consistently.
        if p.get("entry_price") is None or abs(float(p["entry_price"]) - bar.close) > 1e-6:
            fields.update(entry_price=bar.close, quantity=round(stake / bar.close, 8))
        bench_entry = next((b for b in bench_bars if b.day == bar.day), None)
        if bench_entry is not None:
            fields["benchmark_entry"] = bench_entry.close

        exit_bar = None
        if self.settings.paper_hold_days > 0:
            target = date.fromisoformat(bar.day) + timedelta(days=self.settings.paper_hold_days)
            exit_bar = prices.close_on_or_after(final, target.isoformat())
        if exit_bar is not None:
            stamp = close_stamp(exit_bar.day)
            fields.update(status=CLOSED, exit_price=exit_bar.close, exit_at=stamp, last_price=exit_bar.close, last_at=stamp)  # fmt: skip
            # SPY's own close on the exit day, or unknown until a later refresh reads it
            # (_fill_benchmark): an earlier SPY mark never stands in for it.
            bench_exit = next((b for b in bench_bars if b.day == exit_bar.day), None)
            fields["benchmark_last"] = bench_exit.close if bench_exit is not None else None
            out["closed"] += 1
        else:
            # SPY is marked like the stock, or not at all: its live quote beside the stock's live
            # quote (same session), its close beside the stock's close of the same day. An SPY price
            # of another moment would compare different days.
            last = final[-1] if final else None
            if (quote.price or 0) > 0 and quote.at:  # a price of 0 or less is no price
                fields.update(last_price=quote.price, last_at=quote.at)
                same = (
                    bench_quote is not None
                    and (bench_quote.price or 0) > 0
                    and bool(bench_quote.at)
                    and session_day(bench_quote.at) == session_day(quote.at)
                )
                fields["benchmark_last"] = bench_quote.price if same and bench_quote is not None else None
            elif last is not None:
                fields.update(last_price=last.close, last_at=close_stamp(last.day))
                fields["benchmark_last"] = next((b.close for b in bench_bars if b.day == last.day), None)
            out["marked"] += 1
        self.store.update_paper_position(p["id"], **fields)

    def _market_functions(self) -> tuple[TokenTop | None, Settlement | None]:
        if self._token_top is not None and self._settlement is not None:
            return self._token_top, self._settlement
        try:
            from .sources import polymarket
        except ImportError:
            return self._token_top, self._settlement
        return (
            self._token_top or getattr(polymarket, "ledger_token_top", None),
            self._settlement
            or getattr(polymarket, "ledger_resolution", None)
            or getattr(polymarket, "ledger_settlement", None),
        )

    async def _refresh_markets(self, positions: list[dict[str, Any]], out: dict[str, int]) -> None:
        if not positions:
            return
        token_top, settlement = self._market_functions()
        if token_top is None or settlement is None:
            for p in positions:
                self._give_up(p, "prediction-market prices are not available in this build", out)
            return
        for p in positions:
            try:
                await self._update_market(p, token_top, settlement, out)
            except Exception as exc:
                out["errors"] += 1
                log.warning("paper ledger: could not price %s: %s", _for_log(p.get("label")), _for_log(exc))

    async def _update_market(
        self, p: dict[str, Any], token_top: TokenTop, settlement: Settlement, out: dict[str, int]
    ) -> None:
        row = self.store.query_one(
            "SELECT s.details FROM alerts a JOIN signals s ON s.id = a.signal_id WHERE a.id = ?",
            (p["alert_id"],),
        )
        condition_id = str(((row or {}).get("details") or {}).get("condition_id") or "")
        token = p["instrument"]
        now = iso(self.now())
        settled = await settlement(self.http, condition_id, token) if condition_id else None
        if settled is not None:
            payout, resolved = settled if isinstance(settled, tuple) else (settled, None)
            if p["status"] == PENDING:
                self.store.update_paper_position(
                    p["id"], status=SKIPPED, note="the market resolved before the ledger could enter"
                )
                self._priced(p)
                out["skipped"] += 1
                return
            # Stamped when the market resolved, not when this refresh noticed (the desk may have
            # been down); never after now. One that resolved before the entry (the route lagged)
            # had stopped trading: nobody could have bought that ask, so there is no position.
            stamp = parse_iso(resolved)
            entry = parse_iso(p.get("entry_at"))
            if stamp is not None and entry is not None and stamp < entry:
                self.store.update_paper_position(
                    p["id"], status=SKIPPED, note="the market resolved before the ledger could enter",
                    entry_price=None, entry_at=None, quantity=None, last_price=None, last_at=None,
                )  # fmt: skip
                out["skipped"] += 1
                return
            exit_at = now if stamp is None else iso(min(stamp, self.now()))
            self.store.update_paper_position(
                p["id"],
                status=CLOSED,
                exit_price=float(payout),
                exit_at=exit_at,
                last_price=float(payout),
                last_at=exit_at,
            )
            out["closed"] += 1
            return
        bid, ask = await token_top(self.http, token)
        fields: dict[str, Any] = {}
        if p["status"] == PENDING:
            if ask is None or not 0 < ask < 1:
                self._give_up(p, "no ask on the order book", out)
                return
            self._priced(p)
            fields.update(
                status=OPEN,
                entry_price=ask,
                entry_at=now,
                quantity=round(float(p["stake_usd"]) / ask, 6),
                note="",
            )
            out["entered"] += 1
        if bid is not None:
            fields.update(last_price=bid, last_at=now)
            out["marked"] += 1
        if fields:
            self.store.update_paper_position(p["id"], **fields)
