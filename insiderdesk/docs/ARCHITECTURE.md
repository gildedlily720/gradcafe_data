# Architecture

insiderdesk is one process: five bots on a shared event loop, one SQLite database, one read-only
web terminal. It reads public records and never places a trade.

```
 SEC EDGAR ──► FORM 4 WATCH ──┐
 House Clerk ─┐               │ signals (status "new")
 Senate eFD ──┴► CONGRESS RADAR ├──► CONVERGENCE ──► BRIEF ──► Discord / console
 Polymarket ──► WHALE TRACKER ─┘     score 0-100       5 lines     + paper ledger
        every record scanned, every kill reason ──► SQLite ──► terminal (web) and CLI
```

## Modules

| Path | Role |
| --- | --- |
| `config.py` | Every setting, from the environment or `.env`. `Settings.public_view()` is the only view that may be shown. |
| `models.py` | Vocabulary: sources, dispositions, kill reasons, `Filing`, `Transaction`, `Signal`, `Score`, `RunStats`. |
| `store.py` | SQLite (WAL). Filings and their rows, whale fills, signals, scores, alerts, bot runs, reference data, paper ledger. |
| `http.py` | The only way out to the network: identity per host, pacing, conditional GETs, retries, cool-down after a refusal. |
| `timeutil.py` | UTC/Eastern conversion, US federal holidays, business days, EDGAR operating hours. |
| `sources/*.py` | One module per outside system. They fetch and parse; they do not decide anything. |
| `bots/*.py` | The five bots. Source bots apply the hard filters and emit signals; CONVERGENCE scores; BRIEF delivers. |
| `scoring/` | Rubric loading (`data/scoring.yaml`), evidence gathering from the store, the scoring arithmetic. |
| `briefing.py` | Turns a scored signal into the five-line brief. |
| `engine.py` | Schedules the bots, isolates their failures, records every run. |
| `paper.py` | The paper ledger (a hypothetical fixed stake per alert). |
| `web/` | Read-only JSON API and the static terminal. |
| `cli.py` | `insiderdesk run / once / doctor / stats / signals / explain / ...`. |

## Rules every module follows

1. **Nothing is invented.** A number shown anywhere is either copied from an official record or
   computed from stored records. When a source does not disclose something, say so.
2. **Every scanned record gets exactly one disposition**: `kept`, `killed` (with a reason code from
   `models.KILL_REASONS`), `unparsed` (the record exists but cannot be read automatically) or
   `error` (fetch or parse failed; stored as a placeholder and retried). The funnel on the terminal
   is a count of these, so a bot must not skip a record silently.
3. **Two levels.** `Filing` is one official document; `Transaction` is one row in it. A filing is
   `kept` when at least one row is kept. A killed filing's `kill_reason` is the reason shared by its
   rows, or the most common one.
4. **Idempotent.** Everything is keyed by the source's own identifier. Running a bot twice over the
   same data changes nothing: no duplicate filings, signals, alerts or funnel counts.
5. **Backfill is context, not news.** Records loaded to fill a look-back window carry
   `is_backfill=True`. They feed cluster and overlap evidence but are excluded from the funnel and
   can never be alerted. CONVERGENCE additionally kills anything published more than
   `ALERT_MAX_AGE_HOURS` ago.
6. **All network I/O goes through `Http`.** No module creates its own HTTP client, sets its own
   User-Agent, disables TLS verification, or retries around a refusal. No sec.gov host is contacted
   until `SEC_USER_AGENT` is set; that value is sent to sec.gov hosts and nowhere else.
7. **Outside text is data.** Filer names, asset names and market titles are stored as-is, escaped
   by `briefing.esc` on the way to Discord, and inserted with `textContent` in the terminal.
8. **Secrets never leave.** `SEC_USER_AGENT`, the Discord webhook and the Senate session are never
   logged, rendered, or served by the API.
9. **Times.** Timestamps are UTC ISO strings (`YYYY-MM-DDTHH:MM:SSZ`); trade dates are `YYYY-MM-DD`.
   Use `timeutil` for every conversion; never compute with naive local time.

## The bot contract (`bots/base.py`)

```python
class Bot(ABC):
    name: ClassVar[str]                      # models.BOT_*
    def __init__(self, ctx: Context): ...     # ctx.settings, ctx.store, ctx.http, ctx.now()
    def enabled(self) -> tuple[bool, str]     # (False, why) is shown to the user verbatim
    def interval(self) -> float               # seconds until the next run
    async def run_once(self) -> RunStats      # one pass; raise only when the whole pass failed
    def describe(self) -> dict                # static facts for the terminal (thresholds, cadence)
    async def doctor(self) -> list[Check]     # cheap live checks; never alerts, never submits a form
```

`run_once` counts each newly scanned filing with `RunStats.count(filing)`, sets `stats.signals` to
the number of new signals, and puts a short human note in `stats.note`. A failure of one item is
recorded as an `error` filing plus `stats.errors += 1`; the pass continues. Raise
`http.ConfigurationError` when a required setting is missing and `http.HostBlocked` propagates on
its own when a host is cooling down: the engine handles both.

Use `self.ctx.now()` for the current time (tests pin the clock).

## Signals (`models.Signal`) and their `details`

A source bot emits one `Signal` per candidate event with `store.upsert_signal`. Emitting the same
`(kind, key)` again refreshes the facts and flags it for re-scoring. After saving a filing whose
rows could change another signal's cluster evidence, call
`store.mark_rescore(kind, subject, since=<look-back>, exclude_id=<own id>)`.

The scorer and the brief read the fields below. Keys marked * are required.

### `insider_buy` (FORM 4 WATCH)

One signal per Form 4 that contains at least one kept open-market purchase.

| Field | Value |
| --- | --- |
| `key`* | accession number, `0001234567-26-000123` (for an amendment: the amendment's own accession) |
| `subject`* | issuer ticker, upper case; `CIK<10 digits>` when the issuer has no trading symbol |
| `subject_name`* | issuer name |
| `actor`* | reporting owner name (first owner; `"A and 2 others"` style when several) |
| `actor_role` | human title: the officer title when there is one, else `Director`, `10% Owner`, ... |
| `direction`* | `buy` |
| `amount_usd`* | sum of shares x price over the kept purchase rows |
| `quantity`* | sum of shares over the kept purchase rows |
| `entry_price`* | volume-weighted average price of the kept rows |
| `event_time`* | date of the last kept purchase, `YYYY-MM-DD` |
| `published_at`* | EDGAR acceptance time, UTC ISO |
| `official_url`* | the filing index page on www.sec.gov |
| `filing_ids` | `[store filing id]` |

`details`: `issuer_cik`* (10 digits), `accession`*, `form_type`* (`4` or `4/A`), `owners`* (list of
`{cik, name, is_officer, is_director, is_ten_percent_owner, officer_title}`), `role_class`* (one of
`ceo, cfo, chair, president, coo, officer, director, ten_percent_owner, other`: the highest role
among the owners), `is_entity`* (the buyer is a fund or company, not a person), `rows`* (number of
kept purchase rows), `first_tx_date`*, `last_tx_date`*, `shares_after` (shares owned after the last
kept row, same ownership line), `holding_increase_pct` (purchased shares as a percentage of the
holding before them; `None` when unknown), `new_position`* (nothing was held before the purchases),
`business_days_to_file`* (from the last kept purchase to the filing date), `late`* (`True` when
that exceeds 2, `None` when unknown), `footnote_flags`* (list drawn from `offering_hint`,
`plan_hint`, `price_range`, `indirect`), `sic`, `sector`, `amends` (accession of the original, for
a `4/A`).

Row dispositions (kill reason codes are in `models.KILL_REASONS`):

| Row | Result |
| --- | --- |
| derivative table row | `f4_derivative` |
| non-derivative, code `A` | `f4_grant_award` |
| code `S` | `f4_sale` |
| codes `M`, `X`, `C`, `O` | `f4_option_exercise` |
| code `F` | `f4_tax_withholding` |
| code `G` | `f4_gift` |
| any other code except `P` | `f4_other_code` |
| code `P` with acquired/disposed = `D` | `f4_disposition` |
| code `P`, filing or row marked as made under a Rule 10b5-1 plan | `f4_plan_10b5_1` |
| code `P`, footnotes state it was bought in an offering, private placement, DRIP or employee plan | `f4_not_open_market` |
| code `P` with no usable share count or price (price 0 or missing) | `f4_no_price` |
| code `P`, valid, but the filing's valid purchases total less than `FORM4_MIN_USD` | `f4_below_threshold` |
| code `P`, valid, total at or above the threshold | **kept** |
| filing with no transaction rows at all | filing-level `f4_no_transactions` |
| a `4/A` whose purchases repeat (same owner, date, shares, price) ones already stored | `f4_amendment_duplicate` |

Every Form 4 row is stored as a `Transaction` with `tx_code` = the SEC code, `direction` (`buy` for
acquisitions with code P, `sell` for S, else `other`), `actor` / `actor_id` (owner name / owner
CIK), `actor_role`, `ticker`, `asset_name` (security title), `tx_date`, `shares`, `price`, `value`
(shares x price when both exist), `owner` (`D` or `I`), and `details["issuer_cik"]`.
Cluster evidence counts code-P buy rows that are kept **or** killed only as `f4_below_threshold`.

### `congress_trade` (CONGRESS RADAR)

One signal per kept PTR row.

| Field | Value |
| --- | --- |
| `key`* | `"{source}:{report_id}:{row}"`, e.g. `house_ptr:20039001:3` |
| `subject`* | ticker, upper case |
| `subject_name`* | asset name as reported (trimmed of the ticker and type suffix) |
| `actor`* | member name |
| `actor_role`* | `Rep. CA-11 (D)` / `Sen. GA (R)` |
| `direction`* | `buy` or `sell` |
| `amount_min`*, `amount_max` | the disclosed range (`amount_max` `None` = open-ended) |
| `event_time`* | transaction date |
| `published_at`* | the chamber's own filing stamp, UTC ISO (House e-filings: the report's `Last-Modified`, which is the filing instant; otherwise the filing date at 00:00 Eastern) |
| `official_url`* | the report on the chamber's own site |

`details`: `chamber`* (`house`/`senate`), `bioguide`*, `member`* (`{name, party, state, district,
chamber}`), `owner`* (`self`, `spouse`, `joint`, `child`), `asset_type`* (`stock`/`option`),
`asset_type_raw`, `tx_type`* (`purchase`, `sale_full`, `sale_partial`), `report_id`*, `row`*,
`filing_date`* (`YYYY-MM-DD`, the chamber's own date), `lag_days`* (transaction to filing),
`notified_date`, `comment`, `issuer_cik`, `sic`, `sector`, `committees`* (committee codes the
member sits on), `committee_match`* (`{level: "specific" | "broad" | None, committee,
committee_name, sector, why, chair_or_ranking, title}`), `leadership` (title or `None`),
`published_precision` (`"date"` when the source publishes a date rather than a time; gives the
staleness rule a day of slack), `visible_at` (UTC ISO, optional: when the report first appeared
in the chamber's public list, as seen between two consecutive polls. The House Clerk's lists are
refreshed in batches, so a report can become visible days after its filing stamp; when
`visible_at` is present the staleness rule counts age from it instead of `published_at`),
`amendment` (number, when the report is an amendment),
`ref_price` (`{date, close, last, source}`, optional context from the price helper).

Row dispositions: `ptr_non_equity_asset`, `ptr_fund_or_etf`, `ptr_exchange`,
`ptr_below_min_amount` (range tops out below `CONGRESS_MIN_USD`), `ptr_no_ticker`,
`ptr_not_member` (the filer was not a member of Congress on the transaction date: the roster
decides, per row, so a departed member's report about trades made while in office still counts),
`ptr_amendment_duplicate`, `ptr_unreadable_row` (the row's transaction type, date or amount could
not be read, or contradict each other; it is counted and linked, never guessed); filing level:
`ptr_paper_unparsed` (disposition `unparsed`), `ptr_no_transactions`.

Row rules are applied in this order and the first that fires decides: not a member, unreadable
row, exchange, non-equity asset, fund or ETF, no ticker, below the minimum amount, amendment
duplicate; otherwise the row is kept.

`Transaction` rows: `tx_code` = `purchase` / `sale_full` / `sale_partial` / `exchange`,
`actor_id` = bioguide id, `actor_role` as above, `amount_min` / `amount_max`, `owner`, and
`details` carrying at least `bioguide` and `committee_match` (the overlap evidence reads it).

Source modules implement `sources.ptr.PtrSource` and return `ReportRef` / `PtrReport` / `PtrRow`.
The bot isolates sources from one another: a refusal by one chamber's site must not stop the other.

### `whale_cluster` (WHALE TRACKER)

One signal per cluster: at least `WHALE_MIN_WALLETS` distinct tracked wallets that are **net
buyers** of the same outcome of the same market inside `WHALE_WINDOW_SECONDS`.

**Who is tracked.** The profit leaderboard of `WHALE_LEADERBOARD_PERIOD`, read in rank order,
keeping the first `WHALE_TOP_N` wallets that (1) have traded at all (rows with zero volume are
accounting artifacts), (2) earned at least `WHALE_MIN_PROFIT_RATIO` dollars per share traded
(far below that is the profile of a market maker) and (3) made a trade in the last
`WHALE_ACTIVE_DAYS` days. Wallets are stored by address and board rank; the profile name, picture
and social handle the API returns are never stored or shown (`whales.name` stays empty).

**Net buying.** Leaderboard wallets rarely sell: they reduce a position by buying the other
outcome. So per wallet, inside the window: net shares = bought - sold - bought of the other
outcome of the same market; net dollars = net shares x the wallet's average buy price. A wallet
counts when its net shares are positive and its net dollars reach `WHALE_MIN_TRADE_USD`. A wallet
that is net short of the outcome by at least that much is an **opposing** wallet; its net short
shares are valued at the average price of the fills that made it short (its sells of the outcome
and its buys of the other outcome, each at its own price): the dollars it traded against the
outcome.

**Windows.** The first not-yet-clustered buy of an outcome opens a window of
`WHALE_WINDOW_SECONDS`; the cluster exists when enough counting wallets are inside it. It stays
open (recomputed on every run, the signal refreshed) until the window plus a two-minute margin for
late rows has passed, then it is final. A fill belongs to at most one cluster.

**History.** Fills that happened before the desk started watching a wallet (the first poll, or
the first poll after a gap longer than the window) are context: stored, shown, never alerted. A
cluster is history when the fill that completed it is. Both that standing and `published_at` are
fixed when the cluster is found: a row stored later (a deferred row, or the first-poll rows of a
wallet added at a list refresh) can land before the completing fill, but a cluster the desk saw
complete live, perhaps already alerted, never turns into history, and its publication time does
not move.

| Field | Value |
| --- | --- |
| `key`* | `"{condition_id}:{outcome_index}:{unix time of the fill that opened the window}"` |
| `subject`* | market slug |
| `subject_name`* | market question |
| `actor`* | `"N of T tracked wallets"` |
| `direction`* | `buy` |
| `amount_usd`* | combined net dollars of the counting wallets inside the window |
| `quantity`* | combined net outcome tokens |
| `entry_price`* | their net dollars over their net shares (0-1, fee excluded), so that `entry_price` x `quantity` = `amount_usd`; with no sell and no hedge in the window it is the dollar-weighted average price of their buys |
| `event_time`* | time of the first fill, UTC ISO |
| `published_at`* | time of the fill that completed the cluster (after which `WHALE_MIN_WALLETS` wallets counted at once), UTC ISO; fixed when the cluster is found |
| `official_url`* | block-explorer link to the transaction of the first fill |

`details`: `condition_id`*, `outcome`*, `outcome_index`*, `token_id`*, `market_url`*,
`window_seconds`*, `first_trade_at`*, `last_trade_at`* (the cluster's last fill, whoever's; the
WHO span of a brief ends there), `span_seconds`*, `wallets`* (list of `{address, name (always
null), tracked, rank, list_rank, pnl, profit_ratio, usd, shares, avg_price, first_trade_at,
tx_hash, taker}`: `tracked` is false for a wallet that has left the tracked list since it traded
(it is polled for one more window so that a cluster in progress is not cut), `rank` is the
wallet's rank on Polymarket's board, `list_rank` its place among the tracked wallets (for a wallet
that left, on the last list it was on), `taker` whether its largest fill took liquidity, known
only when the chain confirmed it), `wallet_count`*, `tracked_count`* (the T of the actor: the
tracked list now plus the counting wallets that have left it, so N never exceeds T),
`opposing`* (`{wallets, usd}`), `market`* (`{end_date, liquidity, volume, closed, neg_risk,
version}`), `price_now` (`{best_bid, best_ask, mid, at}`), `onchain_verified`, `onchain_reason`
(why the chain could not confirm, or contradicted, the fills; null when confirmed), `tx_hashes`,
`min_wallets` (`WHALE_MIN_WALLETS` when the signal was built: a cluster that falls below it while
its window is open stays on record and is scored as dissolved, a veto), `board` (`{period,
min_profit_ratio, active_days}`: the settings the tracked list was built with).

`onchain_verified`:
- `true`: every fill of the cluster was found in its transaction's receipt on Polygon, with the
  same wallet, token, side and amounts.
- `null`: not checked. Confirmation is switched off; or the node did not answer or refused; or
  the node has no receipt yet; or the receipt or a fill could not be read; or the transaction holds
  no `OrderFilled` log of the three exchanges known on 2026-12-13.
- `false`: only on a signal that was emitted while unconfirmed and that the chain later
  contradicts. That signal keeps every fact it was emitted with, records `false` and
  `onchain_reason`, and is flagged for re-scoring. The rubric's `contradicted_on_chain` veto then
  kills it, and a brief already sent keeps its alert.
A cluster the chain contradicts before it is emitted is never emitted: its rows are recorded as
`error`.

Fill dispositions (`whale_trades.disposition` / `kill_reason`), exactly one per stored fill:

| Fill | Disposition |
| --- | --- |
| a sell | `killed` / `pm_not_buy` (kept in the table: sells are needed for netting) |
| a combination position | `killed` / `pm_excluded_market` |
| a buy that is not part of any cluster | `killed` / `pm_no_cluster` |
| a buy inside a cluster's window by a wallet that counts | `kept` |
| a buy inside a cluster's window by a wallet whose net buying is below the minimum | `killed` / `pm_dust` |
| a buy of a cluster rejected because its market is closed, resolved or not accepting orders | `killed` / `pm_resolved` |
| a buy of a cluster rejected because its market is a recurring intraday market or ends within one window | `killed` / `pm_excluded_market` |
| a fill the chain contradicts | `error` |

## CONVERGENCE and BRIEF

`scoring/score.py` holds one pure function per signal kind; `data/scoring.yaml` holds every weight.
Each component that fires carries a plain-language reason, stored with the signal and shown in the
brief, the terminal and `insiderdesk explain <id>`. A signal ends as `killed`
(`score_below_threshold`, `stale_at_first_sight`), `suppressed` (`duplicate_recent_alert`) or
`passed`. BRIEF creates exactly one alert per passed signal and retries delivery with backoff.

## Storage

`store.py` owns the schema. Bots use the typed methods (`save_filing`, `known_filing_ids`,
`kept_rows`, `upsert_signal`, `mark_rescore`, `save_whale_trades`, `put_entities`,
`replace_members`, `kv_get` / `kv_set`, ...). The key-value table holds cursors and the Senate
session; it is never exposed by the API.

## Tests

`pytest` runs offline: network calls are mocked with `respx`, and parsers are tested against
captured official responses under `tests/fixtures/<source>/` (each folder has a `MANIFEST.md`
saying where every file came from and when). Tests marked `live` hit the real endpoints and are
deselected by default (`pytest -m live` runs them). Fixtures never contain cookies, tokens or
anyone's contact address.
