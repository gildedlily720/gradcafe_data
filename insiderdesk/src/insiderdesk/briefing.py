"""Turn a scored signal into the five-line brief.

Line 1 what and score · line 2 who · line 3 exact size and entry price · line 4 why and when ·
line 5 the official record. Nothing here is generated prose: every number is copied from the
filing (or the chain), and where a source does not disclose something the brief says so.
"""

from __future__ import annotations

import math
import re
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from .models import KIND_CONGRESS_TRADE, KIND_INSIDER_BUY, KIND_WHALE_CLUSTER, ptr_trade
from .timeutil import parse_iso, to_eastern

MAX_LINE = 330
MAX_BRIEF = 1900  # Discord rejects message content over 2000 characters
_MD_SPECIAL = re.compile(r"([\\*_~`|<\[\]])")
ZWSP = "\u200b"  # zero-width space: breaks a mention or an auto-link without changing how the text reads
# The bidirectional controls, as the inside of a regex character class: the Unicode embedding, override
# and isolate controls (a right-to-left override inside a market title would make everything after it
# on the line, the amount included, display reversed) and the invisible direction marks U+200E, U+200F,
# U+061C and U+070F (S09: a right-to-left mark at the end of an officer title made "+20 $1.25M paid"
# after it display as "$1.25 20+ ;M paid" in a browser; the Syriac abbreviation mark U+070F does the
# same, R3X-01). Apart from the left-to-right mark these are all the format characters (Unicode
# category Cf) whose bidi class is right-to-left, embedding, override or isolate. The console's filter
# (cli) is built from this; the terminal's dom.js and its browser check (tests/e2e/terminal.mjs) carry
# the same class, and tests/test_briefing.py checks both claims.
BIDI_CONTROLS = r"\u202a-\u202e\u2066-\u2069\u200e\u200f\u061c\u070f"
# Never carried from outside text into a brief, the console or the terminal: C0 and C1 control characters
# (an escape sequence could restyle or rewrite the reader's terminal) and the controls above.
UNSAFE_CHARS = re.compile(rf"[\x00-\x1f\x7f-\x9f{BIDI_CONTROLS}]")


def esc(text: Any) -> str:
    """Neutralise Discord markup in text that came from a filing or a market title.

    Outside text must not be able to format the message, ping anyone, or plant a clickable link:
    markdown characters and ``<`` (mentions, channels, custom emoji, timestamps) are escaped,
    ``@`` and ``://`` are split with a zero-width space, and control and bidirectional-override
    characters (:data:`UNSAFE_CHARS`, newlines included) become spaces.
    """
    value = "" if text is None else str(text)
    value = UNSAFE_CHARS.sub(" ", value)
    value = value.replace(ZWSP, "").replace("@", "@" + ZWSP).replace("://", ":" + ZWSP + "//")
    return _MD_SPECIAL.sub(r"\\\1", value).strip()


# A figure this large is no real amount, price or count. It reads as missing, like a value that is
# not a finite number: a corrupt source must never print as "$inf" or "nan", or stop a brief.
ABSURD = 1e15


def number(value: Any) -> float | None:
    """``value`` as a float; None when it is missing, not a number, not finite or absurdly large."""
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return out if math.isfinite(out) and abs(out) < ABSURD else None


def usd(value: float | None, *, cents: bool = False) -> str:
    amount = number(value)
    if amount is None:
        return "n/a"
    return f"${amount:,.2f}" if cents else f"${amount:,.0f}"


def share_price(value: Any) -> str:
    """A share price: cents from $1 up ($25.50), up to four decimals below $1 ($0.4567, $0.45) and
    two significant digits below a cent ($0.0045, $0.005), so a sub-cent price never reads $0.00."""
    amount = number(value)
    if amount is None or 0 < abs(amount) < 1e-6:
        return "n/a"
    size = abs(amount)
    places = 2 if size >= 1 or size == 0 else 4 if size >= 0.01 else 1 - math.floor(math.log10(size))
    # Half away from zero on the number's shortest decimal form, as the terminal's Intl.NumberFormat
    # rounds: $1.005 and $0.00125 read $1.01 and $0.0013 in a brief and on the page alike.
    rounded = Decimal(repr(size)).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    sign = "-" if amount < 0 and rounded else ""
    if places == 2:
        return f"${sign}{rounded:,.2f}"
    whole, _, fraction = f"{rounded:.{places}f}".rstrip("0").partition(".")
    return f"${sign}{whole}.{fraction.ljust(2, '0')}"


def odds(value: Any, *, rounding: str | None = None) -> str:
    """A prediction-market price (0 to 1) to three decimals. ``rounding`` (a :mod:`decimal` mode)
    rounds toward the side of a boundary the price was compared with: 0.9704 is above 0.97, so it
    reads 0.971 rounded up, not 0.970."""
    amount = number(value)
    if amount is None:
        return "n/a"
    if rounding is None:
        return f"{amount:.3f}"
    return str(Decimal(repr(amount)).quantize(Decimal("0.001"), rounding=rounding))


def percent(value: Any) -> str:
    """A whole percent, cut rather than rounded, so 99.6 reads 99% and never reaches a tier at 100%."""
    amount = number(value)
    return "n/a" if amount is None else f"{math.trunc(amount):,}%"


def qty(value: float | None) -> str:
    amount = number(value)
    if amount is None:
        return "n/a"
    return f"{amount:,.0f}" if abs(amount - round(amount)) < 1e-6 else f"{amount:,.2f}"


def amount_range(low: float | None, high: float | None) -> str:
    if low is None:
        return "amount not disclosed"
    if high is None:
        return f"over {usd(low - 1)}" if low > 1 else f"{usd(low)}+"
    return f"{usd(low)} - {usd(high)}"


def eastern_stamp(stamp: str | None) -> str:
    dt = parse_iso(stamp)
    if dt is None:
        return stamp or "n/a"
    return to_eastern(dt).strftime("%Y-%m-%d %H:%M ET")


def utc_stamp(stamp: str | None) -> str:
    dt = parse_iso(stamp)
    if dt is None:
        return stamp or "n/a"
    return dt.strftime("%Y-%m-%d %H:%M:%S UTC")


def short_address(address: str | None) -> str:
    if not address:
        return "?"
    return address if len(address) <= 12 else f"{address[:6]}...{address[-4:]}"


def duration(seconds: float | None) -> str:
    value = number(seconds)
    if value is None:
        return "n/a"
    seconds = int(round(value))
    minutes, secs = divmod(seconds, 60)
    return f"{minutes}m {secs:02d}s" if minutes else f"{secs}s"


def top_reasons(score_detail: dict[str, Any] | None, limit: int = 3) -> str:
    """The strongest scoring components after the base, as '+25 buyer is CEO'-style fragments."""
    components = [c for c in (score_detail or {}).get("components", []) if c.get("code") != "base"]
    components.sort(key=lambda c: -abs(float(c.get("points", 0))))
    parts = []
    for c in components[:limit]:
        points = float(c["points"])
        parts.append(f"{points:+g} {esc(c.get('reason', c.get('code', '')))}")
    return "; ".join(parts) if parts else "base score only"


def _clip(line: str) -> str:
    return line if len(line) <= MAX_LINE else line[: MAX_LINE - 3].rstrip() + "..."


def _link(url: str | None) -> str:
    return f"<{url}>" if url else "n/a"  # angle brackets stop Discord from unfurling a preview


def _score(signal: dict[str, Any]) -> str:
    score = signal.get("score")
    return "n/a" if score is None else f"{float(score):g}"


# --- per-kind builders ------------------------------------------------------------------------------
def brief_insider_buy(s: dict[str, Any]) -> list[str]:
    d = s.get("details") or {}
    evidence = (s.get("score_detail") or {}).get("evidence") or {}
    cluster = evidence.get("cluster") or []
    who = esc(s["actor"])
    if s.get("actor_role"):
        who += f" ({esc(s['actor_role'])})"
    if len(cluster) >= 2:
        who += (
            f" - one of {len(cluster)} insiders buying within {evidence.get('cluster_window_days', '?')} days"
        )
    if d.get("new_position"):
        stake = "new position"
    elif number(d.get("holding_increase_pct")) is not None:
        stake = f"holding +{percent(d['holding_increase_pct'])}"
    else:
        stake = ""
    size = f"{usd(s.get('amount_usd'))} - {qty(s.get('quantity'))} sh @ {share_price(s.get('entry_price'))} avg (open market, code P)"
    if stake:
        size += f"; {stake}"
    titles = [str(t) for t in d.get("security_titles") or [] if t]
    if any("common" not in t.lower() for t in titles):
        # Table I can carry preferred stock, units or notes: say what was bought rather than let
        # the ticker suggest the common stock.
        size += f"; bought: {esc('; '.join(titles))}"
    if d.get("equity_swap"):
        size += "; an equity swap was involved"
    lag = d.get("business_days_to_file")
    traded = s.get("event_time") or "n/a"
    first = d.get("first_tx_date")
    several = bool(first) and first != s.get("event_time")
    if several:
        # Several purchase dates: show both ends; the filing lag counts from the first one, or from
        # a later one when the first was reported early (marked E), which is then named.
        traded = f"{first} to {traded}"
    start = d.get("counted_from") or first
    after = (" the first trade" if start == first else f" the purchase of {start}") if several else ""
    lag_txt = "" if lag is None else f" ({lag} business day{'s' if lag != 1 else ''} after{after})"
    # A purchase dated after the filing day, or decades before it, is a mistyped date: say so rather
    # than pass it on as when the trade happened.
    odd = [str(day) for day in d.get("date_problems") or [] if day]
    odd_txt = (
        f"; date{'s' if len(odd) > 1 else ''} as filed cannot be right: {esc(', '.join(odd))}" if odd else ""
    )
    return [
        f"**INSIDER BUY · {esc(s['subject'])}** - {esc(s['subject_name'])} · score **{_score(s)}**/100",
        f"WHO: {who}",
        f"SIZE: {size}",
        f"WHY: {top_reasons(s.get('score_detail'))} | traded {traded}, filed {eastern_stamp(s.get('published_at'))}{lag_txt}{odd_txt}",
        f"FILING: {_link(s.get('official_url'))}",
    ]


def brief_congress_trade(s: dict[str, Any]) -> list[str]:
    d = s.get("details") or {}
    # What the member did, as the report says it: a put bought is "BUY PUTS", although its
    # direction (the side it takes on the stock) is a sell.
    bought, instrument, bet = ptr_trade(d, s.get("direction"))
    verb = "BUY" if bought else "SELL"
    if instrument in ("call option", "put option"):
        verb += f" {instrument.split()[0].upper()}S"
    who = esc(s["actor"])
    if s.get("actor_role"):
        who += f" ({esc(s['actor_role'])})"
    match = d.get("committee_match") or {}
    if match.get("level") == "specific":
        who += f" - {esc(match.get('committee_name') or match.get('committee'))}, jurisdiction over {esc(match.get('sector') or 'the sector')}"
    if d.get("owner"):
        who += f"; owner: {esc(d['owner'])}"
    size = amount_range(s.get("amount_min"), s.get("amount_max")) + " (range as disclosed)"
    ref = d.get("ref_price") or {}
    if ref.get("close") is not None:
        size += f"; entry ref {share_price(ref['close'])} close on {ref.get('date', s.get('event_time'))}"
        close, last = number(ref["close"]), number(ref.get("last"))
        if close is not None and last is not None and close > 0:
            size += f", last {share_price(last)} ({(last / close - 1.0) * 100.0:+.1f}%)"
    else:
        size += "; entry price not disclosed in PTRs"
    if instrument.endswith("option"):
        size += f"; {instrument}" + (f", {bet}" if bet else "")
    lag = d.get("lag_days")
    if d.get("date_problem"):
        # The report's own dates do not add up (a trade dated after the filing, say). The brief
        # repeats them as written and says so instead of printing a lag that cannot be right.
        lag_txt = f" (dates as written; {esc(str(d['date_problem']))[:120]})"
    elif lag is None:
        lag_txt = ""
    else:
        lag_txt = f" ({lag} day{'s' if lag != 1 else ''} after)"
    filed = d.get("filing_date") or (s.get("published_at") or "")[:10] or "n/a"
    if d.get("amendment"):
        filed += " in an amended report"
    elif d.get("filing_status"):
        # The House prints "Amended" under a row without numbering an amendment: copied as printed.
        filed += f" (row marked {esc(str(d['filing_status']))[:40]})"
    return [
        f"**CONGRESS {verb} · {esc(s['subject'])}** - {esc(s['subject_name'])} · score **{_score(s)}**/100",
        f"WHO: {who}",
        f"SIZE: {size}",
        f"WHY: {top_reasons(s.get('score_detail'))} | traded {s.get('event_time') or 'n/a'}, disclosed {filed}{lag_txt}",
        f"FILING: {_link(s.get('official_url'))}",
    ]


def brief_whale_cluster(s: dict[str, Any]) -> list[str]:
    d = s.get("details") or {}
    wallets = d.get("wallets") or []
    n = int(d.get("wallet_count") or len(wallets))
    # Wallets are named by leaderboard rank and address only: profile names are never shown.
    shown = [
        f"#{w.get('rank', '?')} {short_address(w.get('address'))}"
        for w in sorted(wallets, key=lambda w: w.get("rank") or 10**9)[:5]
    ]
    more = n - len(shown)
    roster = ", ".join(shown) + (f" +{more} more" if more > 0 else "")
    tracked = d.get("tracked_count")
    who = f"{n} of the {int(tracked)} tracked wallets" if tracked else f"{n} tracked wallets"
    who += f" in {duration(d.get('span_seconds'))}: {roster}"
    against = d.get("opposing") or {}
    if against.get("wallets"):
        k = int(against["wallets"])
        who += f" | {k} other tracked wallet{'' if k == 1 else 's'} went the other way ({usd(against.get('usd'))})"
    size = (
        f"{usd(s.get('amount_usd'))} net buying - {qty(s.get('quantity'))} shares @ {odds(s['entry_price'])} avg"
        if number(s.get("entry_price")) is not None
        else f"{usd(s.get('amount_usd'))} net buying"
    )
    now = d.get("price_now") or {}
    if number(now.get("best_bid")) is not None and number(now.get("best_ask")) is not None:
        size += f"; now {odds(now['best_bid'])} bid / {odds(now['best_ask'])} ask"
    outcome = esc(d.get("outcome") or "?")
    verified = d.get("onchain_verified")
    if verified is True:
        checked = "fills confirmed on chain"
    elif verified is False:  # the chain contradicted the cluster after it was emitted
        checked = "the chain contradicts these fills"
    else:
        checked = "fills not confirmed on chain"
    verify = f"{_link(s.get('official_url'))} ({checked})"
    if d.get("market_url"):
        verify += f" · market {_link(d['market_url'])}"
    # The WHO span runs from the first fill to the cluster's last fill (details.last_trade_at);
    # published_at is the fill that completed the cluster, which can be earlier.
    if d.get("last_trade_at"):
        when = f"first fill {utc_stamp(s.get('event_time'))}, last {utc_stamp(d['last_trade_at'])}"
    else:
        when = f"first fill {utc_stamp(s.get('event_time'))}, completed {utc_stamp(s.get('published_at'))}"
    return [
        f"**WHALE CLUSTER · BUY {outcome}** - {esc(s['subject_name'])} · score **{_score(s)}**/100",
        f"WHO: {who}",
        f"SIZE: {size}",
        f"WHY: {top_reasons(s.get('score_detail'))} | {when}",
        f"VERIFY: {verify}",
    ]


BUILDERS = {
    KIND_INSIDER_BUY: brief_insider_buy,
    KIND_CONGRESS_TRADE: brief_congress_trade,
    KIND_WHALE_CLUSTER: brief_whale_cluster,
}


def build_brief(signal: dict[str, Any]) -> str:
    """Five lines for a scored signal row (as returned by ``Store.get_signal``)."""
    try:
        builder = BUILDERS[signal["kind"]]
    except KeyError as exc:
        raise ValueError(f"no brief format for signal kind {signal.get('kind')!r}") from exc
    lines = [_clip(line) for line in builder(signal)]
    assert len(lines) == 5, "a brief is exactly five lines"
    text = "\n".join(lines)
    return text if len(text) <= MAX_BRIEF else text[: MAX_BRIEF - 3] + "..."


def plain(brief: str) -> str:
    """The brief without Discord markup, for the console and the terminal UI."""
    text = brief.replace("**", "").replace(ZWSP, "")
    text = re.sub(r"(?<!\\)<(https?://[^>\s]+)>", r"\1", text)
    return re.sub(r"\\([\\*_~`|<\[\]])", r"\1", text)
