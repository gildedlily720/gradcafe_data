# insiderdesk

Five bots that watch free, official disclosure feeds and tell you when several independent pieces
of public evidence line up:

| Bot | Watches | Keeps |
|---|---|---|
| **FORM 4 WATCH** | SEC EDGAR, every Form 4 as it is accepted | only open-market cash purchases (code P) of at least $250K. Grants, option exercises, tax withholding, gifts, sales, 10b5-1 plan trades and offering purchases are killed, each with its reason |
| **CONGRESS RADAR** | House Clerk and Senate eFD periodic transaction reports as they publish | stock and option trades by sitting members, with the member's committees matched against the issuer's sector |
| **WHALE TRACKER** | the 50 most profitable Polymarket wallets that still trade and are not market makers | a market outcome that at least 3 of them were net buyers of inside 15 minutes |
| **CONVERGENCE** | every candidate the three bots keep | scores it 0-100 with a published rubric: cluster buying, role, size, committee jurisdiction, freshness, cross-source overlap. Anything under 80 dies |
| **BRIEF** | what CONVERGENCE passes | a five-line message to Discord (or the console): what, who, exact size and price, why, and the link to the official record |

Around them: a funnel that accounts for **every** record scanned (kept or killed, and why), a live
terminal in the browser, a paper ledger that tracks what a fixed stake on every delivered brief
would have done against SPY, and a command line.

insiderdesk only **reads public records**. It has no brokerage connection, no wallet and no trading
keys, and cannot place a trade. It does keep credentials, and they are worth protecting: the
Discord webhook URL (anyone who has it can post to your channel), the Polygon RPC address if you
set one (such addresses often carry an API key) and, once the Senate feed is on, the eFD session
cookie in the database.

## Read this first

This project was built from a viral post claiming five bots turned $100 into $864 overnight by
watching Congress trades, insider buys and whale wallets. The pipeline in that post is real and
useful, and this is a careful implementation of it. The result in that post is not something a
filing watcher can produce, and nothing here pretends otherwise:

- **Congress disclosures are old news by law.** Members have up to 45 days to report a trade. In
  the samples measured while building this, the median gap between a trade and its report was 28
  days in the Senate (158 transactions) and 35 days in the House (1,218 transactions; 25 without
  three reports that disclosed old trades in bulk). Neither sample was drawn at random, and the
  terminal measures the lag on what your own desk reads. A "Congress trade alert" is an alert
  about last month.
- **Insider filings are faster but not instant.** A Form 4 is due two business days after the
  trade, and EDGAR only accepts filings from 06:00 to 22:00 Eastern on business days. Nothing
  arrives "while you sleep" on a weekend.
- **Open-market insider buying is a studied, modest signal**, strongest for clusters of insiders
  and for smaller companies, measured over months. It does not multiply money overnight.
- **"The top 50 whales" are mostly asleep, and the awake ones are mostly market makers.** On
  Polymarket's all-time profit leaderboard as measured on 2026-12-13, 41 of the top 50 wallets had
  not traded for 30 days (12 of them not for two years), and 6 of the 9 that did trade earned
  under two cents per share traded, the profile of a market maker. In a 25-minute sample of every
  fill by those 50, exactly one outcome was bought by three of them, and all three were such
  accounts. WHALE TRACKER therefore tracks the most profitable wallets that are *active* and *not*
  market makers, and counts *net* buying. Expect real clusters to be rare.
- **From the United States, a whale alert is not a trade you can copy where the whales trade.**
  Polymarket's documentation, as read on 2026-12-14, lists the United States as close-only on
  polymarket.com: a US user can close positions there but not open new ones. Polymarket US is a
  separate, CFTC-regulated exchange, with its own sign-up checks and fees; the wallets WHALE TRACKER
  follows trade on polymarket.com.
- **A score is not a prediction.** The 0-100 rubric is a transparent way to rank evidence. Its
  weights are a judgement, not a backtest. See [docs/SCORING.md](docs/SCORING.md).
- **The paper ledger is how you find out.** It records a hypothetical fixed stake on every
  delivered brief, entered at the first close you could really have traded, next to the same
  dollars in SPY. Let it run for a few months before believing anything, including this tool.

Nothing in this repository is investment advice.

## Quick start

Requires Python 3.10 or newer. The Senate feed also needs a release whose `html.parser` has the
fixes of 2025: 3.10.20, 3.11.15, 3.12.13, 3.13.10, 3.14.1 or later, or a build with the same
fixes. On an older one that feed stays off and `insiderdesk doctor` says why
([docs/SENATE_AGREEMENT.md](docs/SENATE_AGREEMENT.md)).

```bash
cd insiderdesk
python3 -m venv .venv
.venv/bin/pip install -e .
```

See every panel of the terminal on clearly fictional sample records (no network, nothing is sent):

```bash
.venv/bin/insiderdesk demo
```

Then set it up for real:

```bash
cp .env.example .env
```

Open `.env` and set at least:

- `SEC_USER_AGENT` to your name and e-mail address, for example `Jane Doe jane@example.com`. SEC's
  fair-access policy asks every automated client to declare a contact, and refuses clients that do
  not. insiderdesk sends it to sec.gov hosts only, never logs it, and keeps FORM 4 WATCH switched
  off until it is set.
- `DISCORD_WEBHOOK_URL` if you want briefs in a Discord channel (Channel settings > Integrations >
  Webhooks > New Webhook > Copy Webhook URL). Without it, briefs print to the console. A value that
  is not a webhook address (a channel link, for example) keeps BRIEF off: nothing is posted to it,
  and `doctor` and the start-up banner say what is wrong with it, without showing it.

Check the setup, then open the desk:

```bash
.venv/bin/insiderdesk doctor
```

```bash
.venv/bin/insiderdesk run
```

The terminal is at <http://127.0.0.1:8765/>. Stop the desk with Ctrl-C; it resumes where it left
off, because everything is in one SQLite file (`var/insiderdesk.db`). After a longer stop, the Form 4
filings that the latest-filings feed no longer reaches are listed through EDGAR full-text search,
back to `FORM4_CLUSTER_DAYS` plus five days (19 by default); the run note names any older days left out.

On first start each bot loads recent history as **context** (so clusters can be recognised) and
marks it as such: history is shown in the tape but is never counted in the funnel and never
alerted. What makes a record history is its age, not the moment the desk opened: a Form 4 or a
congressional report published within `ALERT_MAX_AGE_HOURS` (48 hours; 72 for one stamped with a
date only) before the desk first reads it is news (a 4/A counts from the original it amends, so the
amendment of an older filing is history), so the first start can already brief recent filings. For
Polymarket, the fills the first poll of a wallet returns (also the first poll after a gap longer
than `WHALE_WINDOW_SECONDS`) are history. A fill a later poll returns is news unless it is older
than `WHALE_WINDOW_SECONDS`, even one made shortly before the previous poll (each poll reads back to
120 s before the previous one).

## What a brief looks like

```text
INSIDER BUY · EXMPL - Example Robotics Inc (fictional) · score 90/100
WHO: Sample, Jordan A. (Chief Executive Officer)
SIZE: $1,250,000 - 50,000 sh @ $25.00 avg (open market, code P); holding +50%
WHY: +25 buyer is Chief Executive Officer; +20 $1.25M paid ($1.00M+ tier); +5 holding increased 50% | traded 2026-12-10, filed 2026-12-11 21:31 ET (1 business day after)
FILING: https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=4
```

Every number is copied from the filing or computed from stored records, with one exception: in a
congressional brief, the "entry ref" close on the trade date and the latest price come from the
price helper (see Prices below), not from the report. Where a source does not disclose something,
the brief says so: congressional reports give an amount *range* and no price, so the brief shows
the range, and the words "entry price not disclosed" when no reference price was fetched. Print
the three formats with `insiderdesk test-brief`; add `--send` to post one, marked as a test, to
your webhook.

## The sources

| Source | Where it comes from | How fresh it can be |
|---|---|---|
| SEC Form 4 | EDGAR's latest-filings feed, then each filing's complete submission (one request per filing) | minutes after EDGAR accepts it; the trade itself is up to two business days older |
| House PTRs | the Clerk of the House's yearly disclosure index and the report PDFs it lists | the day the Clerk publishes; the trade is up to 45 days older. Reports filed on paper are scans and are counted as *unreadable*, not guessed at |
| Senate PTRs | the Senate's eFD search and report pages | as above. **Off by default**: see below |
| Polymarket | Polymarket's public profit leaderboard, trade history, market and order-book APIs; fills can be checked against the Polygon chain | about a minute |
| Committees | the public-domain `unitedstates/congress-legislators` roster, refreshed automatically (a new Congress convenes on 2027-01-03) | daily |
| Prices | Yahoo's keyless chart API, used by the paper ledger and by CONGRESS RADAR: a congressional brief shows the close on the trade date and the latest price, and a report row the price data lists as a fund or ETF is killed. Unofficial and optional: `PRICE_PROVIDER=none` turns all of it off | daily closes |

Per-source notes and formats are in [docs/sources/](docs/sources/); what has and has not been
checked against the live services is summed up [below](#what-was-checked-against-the-real-services).

**The Senate feed needs your own decision.** The Senate's site serves reports only after the
visitor accepts an agreement about the legal limits on obtaining and using them (5 U.S.C. app.
§ 105(c): among others, no commercial use other than by news media, and no use for credit rating
or solicitation). insiderdesk will not accept that for you. `insiderdesk senate-agreement` prints
the text as the site shows it today; if you accept it for your use, set
`SENATE_EFD_ACCEPT_AGREEMENT=true`. If the site ever changes the text, the feed switches itself
off until you have read the new one. Whether your use fits those limits is your call, and this
tool is not legal advice. See [docs/SENATE_AGREEMENT.md](docs/SENATE_AGREEMENT.md).

**The House reports come with the same limits, without the click.** The Clerk's search page
states them, and they apply to anyone who uses the reports:

> It is unlawful to use the information contained in these Financial Disclosure Statements for
> (A) any unlawful purpose, (B) any commercial purpose, other than by news and communications media
> for dissemination to the general public, (C) determining or establishing the credit rating of any
> individual, or (D) use, directly or indirectly, in the solicitation of money for any political,
> charitable, or other purpose. See 5 U.S.C. app. § 105(c)(1),(2).

Reading your own alerts is one thing; reselling a "Congress trades" feed is another. Which side of
that line your use is on is, again, your call.

insiderdesk is a polite client: it identifies itself, paces its requests well under each
service's published limits, uses conditional requests, backs off when a host refuses it, and never
works around a refusal.

## What was checked against the real services

Each source was explored live on 2026-12-13 before its parser was written, and every parser is
tested offline against the records captured then. How far the live checks went differs by source:

| Source | Checked live | Not checked live |
|---|---|---|
| SEC EDGAR | full-text search and the submissions API (`efts.sec.gov`, `data.sec.gov`) | `www.sec.gov`, which serves the latest-filings feed, each filing's text and the ticker list. It refuses automated clients that give no contact address, and none was set while this was built. Those parts follow SEC's published formats, and the client and the kill rules were checked against real filings copied from public mirrors of EDGAR (docs/sources/sec.md, section 0.3). With `SEC_USER_AGENT` set, `pytest -m live tests/test_edgar.py` checks them in a few seconds |
| House Clerk | the yearly index, the member search and the electronically filed reports; the parser reproduces, field for field, 15 reports that were read by eye | how long after filing a report becomes visible: the desk measures it as it runs |
| Senate eFD | the agreement page, the search and the report pages, in two capture sessions (the second after the owner accepted the agreement for testing); then the desk's own client, in its live test and in two passes of the desk | how long a session lasts; hours of polling; asset types and amount brackets the sample did not contain |
| Polymarket | the leaderboard, the wallet trade feeds, market data and order books; one trade traced to its on-chain record, every number agreeing | the new matching engine ("NEX") that Polymarket announced for 2026-12-14, the day after; the rate limiter, which never triggered |
| Polygon | a keyless public node, which served receipts and 718 fills that decode as expected | that node's rate limits and terms of use. On-chain confirmation is optional (`POLYGON_RPC_URL=none`) |
| Committee roster | the four data files and their conditional requests | |
| Prices | the shape of Yahoo's answer | the endpoint is unofficial and undocumented, and can change or stop without notice |
| Discord | | posting, because no webhook was set. Messages are tested offline against Discord's limits; `insiderdesk test-brief --send` posts one test to yours |

## Commands

Each command is `insiderdesk <command>`. With the virtual environment not activated, as in the quick
start, type `.venv/bin/insiderdesk <command>` in the project folder: `.venv/bin/insiderdesk doctor`,
for example. Messages that name a command to run next name it the way the desk was started.

| Command | What it does |
|---|---|
| `insiderdesk run` | open the desk: all bots plus the terminal (`--no-web`, `--bots form4,congress`, `--port`; `--stay-awake` keeps a Mac on its power adapter from sleeping while the desk runs). One desk per database: a second `run` or `once` on the same file, by any path or symbolic link to it, refuses to start (a hard link to the file is not recognised). A loop that fails is retried after a back-off; if one stops for good the process exits non-zero so systemd or Docker restarts it |
| `insiderdesk once` | one pass of every bot, then exit; for cron or CI (`--strict`, `--json`) |
| `insiderdesk serve` | the terminal only, as a read-only view of an existing desk's database (safe beside a running desk); a path with no database is refused, not created, and so is a database written by an earlier version, which serve cannot bring up to date: it says how to |
| `insiderdesk demo` | the terminal on fictional sample records; no network, nothing is sent |
| `insiderdesk doctor` | check settings, credentials and that every feed answers; also how each bot's last run ended and how the recent House and Senate polls went, as the desk recorded them. A feed whose latest poll failed, or whose last two or more reports asked for could not be read with none read in between, is reported as failing, not as on; a last poll more than three poll intervals old is pointed out. A refusal met by the check pauses that chamber as one met by the desk does (`--offline`: settings and those records only, no request) |
| `insiderdesk stats` | the funnel: scanned, killed and why, kept, briefed (`--window 24h`, `--json`) |
| `insiderdesk signals` | every candidate CONVERGENCE scored, with its fate (`--status`, `--kind`) |
| `insiderdesk explain <id>` | why one signal scored what it did, component by component |
| `insiderdesk alerts` | the briefs that were sent |
| `insiderdesk paper` | the paper ledger (`--refresh` fetches prices first) |
| `insiderdesk rubric` | the scoring rubric in effect |
| `insiderdesk config` | the settings in effect, secrets hidden (`--example` prints a `.env` template) |
| `insiderdesk test-brief` | example briefs; `--send` posts one to Discord, marked as a test |
| `insiderdesk senate-agreement` | the Senate eFD agreement text and its fingerprint; submits nothing |
| `insiderdesk service` | `install` sets the desk up to run in the background: a LaunchAgent on macOS (it starts at login and again whenever it stops, and keeps a Mac on its power adapter awake), a systemd user unit on Linux; `status`, the default, says whether it runs and shows the end of its log; `uninstall` stops and removes it and keeps the database. `--dry-run` shows what install or uninstall would change, and changes nothing |

Every command except `demo` and `version` takes `--db PATH` to use another database file; `demo`
builds its own throwaway database (`--keep PATH` keeps it in a new file).

## The terminal

`insiderdesk run` serves a read-only dashboard: the funnel for the window you choose, the state of
the five bots, a tape of every record scanned with its verdict, every scored signal with its full
reasoning, the briefs as sent, why things died, the measured disclosure lag of each source (trade
to publication, and how long a report takes to show up after its filing stamp), the paper ledger
and the tracked wallets. It has no login and binds to `127.0.0.1`; keep it there, or put your own
authenticating proxy in front of it. A proxy that passes on the name it is reached by needs that
name in `INSIDERDESK_ALLOWED_HOSTS`; any other Host header gets 400.

## The paper ledger

For every brief that was delivered the ledger records what `PAPER_STAKE_USD` (default $100) would
have done. The clock is the delivery, not the moment the brief was written: a brief is a call only
once it has reached you.

- a stock enters at the close of the first regular session you could still have traded after the
  brief was delivered (the same day if it was delivered by 15:45 Eastern, or by 12:45 on the
  exchange's 13:00 early-close days, otherwise the next session) and exits at the first close
  `PAPER_HOLD_DAYS` (default 90) calendar days later;
- the same dollars go into SPY at the same closes, so every return has a benchmark beside it (left
  blank, and out of the totals, until SPY's own close for those days has been read). An open
  position is compared with SPY at the moment of its own mark, a live quote with a live quote of
  the same session and a close with the close of the same day, or not at all;
- congressional sales, option trades and issuers without a ticker are recorded as skipped, with
  the reason;
- a position that cannot be priced stays pending with the reason, and is recorded as skipped only
  once its lookups have kept failing for more than ten days, counted from the first failure (one
  failure after the desk was off is not ten days of them);
- a price or a close that is not a number above zero is never an entry, a mark, an exit or an SPY
  value. A day of the price series that cannot be read is left out, and the log says so; a series
  of which no day can be read counts as a failed lookup;
- a prediction-market position enters at the best ask once the brief has been delivered, is marked
  at the best bid, and settles at the market's payout, stamped when the market resolved; one whose
  market turns out to have resolved before that entry (the resolution was reported late) is
  recorded as skipped, as nobody could have bought that ask;
- a brief that is still being retried gets its position when it is delivered; one given up (after
  failed deliveries, or because it was no longer news before it could be sent) is recorded as
  skipped with the reason; one withdrawn before it went out is not recorded at all.

No fees, no slippage, no leverage, equal stakes. It is a measuring stick, not a track record of
real trades, and it is the honest replacement for a screenshot of profits.

## Settings

All settings are environment variables, read from the real environment first and then from `.env`.
`insiderdesk config` shows what is in effect.

<!-- settings:start -->
**Identity and credentials**

| Setting | Default | What it does |
|---|---|---|
| `SEC_USER_AGENT` | *(empty)* | REQUIRED for Form 4 Watch. SEC fair-access policy: 'Name contact@email' declared as the User-Agent. Sent to sec.gov hosts only. Example: 'Jane Doe jane@example.com'. |
| `INSIDERDESK_USER_AGENT` | `insiderdesk/0.1.0 (public filings monitor)` | User-Agent for every non-SEC host (no personal details). |
| `DISCORD_WEBHOOK_URL` | *(empty)* | Discord webhook for briefs. Empty = briefs print to the console only. |
| `SENATE_EFD_ACCEPT_AGREEMENT` | `false` | Set to 'true' to enable the Senate feed. By doing so YOU accept the eFD site's agreement on the statutory limits on obtaining and using the reports (shown by `insiderdesk senate-agreement`). |
| `SENATE_EFD_AGREEMENT_SHA256` | `a28497d13861e886c61c800339d2956bc3cdcab9e3610e973f0c74952ba5a9d8` | Fingerprint of the agreement text your acceptance covers (default: the text as of 2026-12-13, printed in docs/SENATE_AGREEMENT.md). If the site changes its text the Senate feed switches itself off until you read the new text (`insiderdesk senate-agreement`) and set this to its fingerprint. |

**Bot 1 - FORM 4 WATCH**

| Setting | Default | What it does |
|---|---|---|
| `FORM4_MIN_USD` | `250000` | Keep only open-market purchases (code P) totalling at least this many dollars. |
| `FORM4_POLL_SECONDS` | `300` | How often to pull the EDGAR current-filings feed while EDGAR is open. At least 30, at most 604800 (7 days). |
| `FORM4_CLUSTER_DAYS` | `14` | Days either side of a purchase for counting distinct insiders buying the same issuer. At least 1, at most 36500 (100 years). |

**Bot 2 - CONGRESS RADAR**

| Setting | Default | What it does |
|---|---|---|
| `HOUSE_POLL_SECONDS` | `600` | How often to re-check the House Clerk disclosure index. At least 60, at most 604800 (7 days). |
| `SENATE_POLL_SECONDS` | `900` | How often to re-check the Senate eFD search. At least 120, at most 604800 (7 days). |
| `CONGRESS_MIN_USD` | `15001` | Ignore PTR rows whose amount range tops out below this (lowest bracket is $1,001-$15,000). |
| `CONGRESS_CLUSTER_DAYS` | `30` | Days either side of a trade for counting distinct members trading the same ticker the same way. At least 1, at most 36500 (100 years). |
| `CONGRESS_BACKFILL_DAYS` | `45` | Days of PTRs, by filing date, that each listing reads. On first start, reports in that window published more than ALERT_MAX_AGE_HOURS earlier (a day more for a date-only stamp) are loaded as context and never alerted; newer ones are news and can alert. At most 36500 (100 years). |

**Bot 3 - WHALE TRACKER**

| Setting | Default | What it does |
|---|---|---|
| `WHALE_TOP_N` | `50` | Track this many wallets, taken in rank order from the Polymarket profit leaderboard after the two filters below. |
| `WHALE_LEADERBOARD_PERIOD` | `all` | Which profit leaderboard ranks the wallets: 'all' (all-time), 'month', 'week' or 'day'. |
| `WHALE_ACTIVE_DAYS` | `30` | Track only wallets that traded within this many days (most all-time leaders are dormant). At most 36500 (100 years); 0 = no activity requirement. |
| `WHALE_MIN_PROFIT_RATIO` | `0.02` | Skip wallets that earned less than this many dollars of profit per share traded (leaderboard profit divided by leaderboard volume). Accounts far below it earn spreads on huge volume, which is market making, not betting with a view. A heuristic, not a margin. 0 = keep everyone. |
| `WHALE_POLL_SECONDS` | `60` | How often to pull recent trades for the tracked wallets. At least 30 (never more than two polling rounds a minute), at most 604800 (7 days). |
| `WHALE_WINDOW_SECONDS` | `900` | Cluster window: wallets must buy the same outcome within this many seconds. Must be longer than WHALE_POLL_SECONDS, or every poll starts cold and no live signal can appear. At most 1209600 (14 days). |
| `WHALE_MIN_WALLETS` | `3` | Fire when at least this many distinct tracked wallets buy the same outcome in the window. At most WHALE_TOP_N. |
| `WHALE_MIN_TRADE_USD` | `100` | A wallet counts toward a cluster when its net buying of the outcome inside the window is at least this many dollars. |
| `WHALE_LEADERBOARD_REFRESH_SECONDS` | `3600` | How often to rebuild the tracked wallet list. At least 300, at most 604800 (7 days). |

**Bot 4 - CONVERGENCE**

| Setting | Default | What it does |
|---|---|---|
| `CONVERGENCE_THRESHOLD` | `80` | Signals scoring below this (0-100) die and are never briefed. |
| `INSIDERDESK_SCORING` | *(empty)* | Path to a scoring.yaml overriding the packaged rubric. |

**Bot 5 - BRIEF**

| Setting | Default | What it does |
|---|---|---|
| `ALERT_MAX_AGE_HOURS` | `48` | Never brief a signal whose official publication is older than this (startup backlog protection). At most 876000 (100 years); 0 turns the limit off. |

**Optional helpers**

| Setting | Default | What it does |
|---|---|---|
| `PRICE_PROVIDER` | `yahoo` | 'yahoo' (keyless, unofficial quote API) or 'none'. Used by the paper ledger and by CONGRESS RADAR: a congressional brief shows the close on the trade date and the latest price, and a report row the price data lists as a fund or ETF is killed. 'none' turns all of it off. |
| `POLYGON_RPC_URL` | *(empty)* | Polygon JSON-RPC endpoint used to confirm whale fills on-chain before an alert. Empty = a keyless public endpoint; 'none' = no confirmation. Treated as a secret: such addresses usually contain an API key. |
| `PAPER_STAKE_USD` | `100` | Notional stake per delivered brief in the paper ledger (it never places a real order). 0 = ledger off. |
| `PAPER_HOLD_DAYS` | `90` | The paper ledger closes a stock position this many calendar days after entry. At most 36500 (100 years); 0 = never close. |

**Runtime**

| Setting | Default | What it does |
|---|---|---|
| `INSIDERDESK_DB` | *(empty)* | Path of the SQLite database (default: <project>/var/insiderdesk.db). |
| `INSIDERDESK_HOME` | *(empty)* | Folder holding a .env file with the variables above. |
| `INSIDERDESK_HOST` | `127.0.0.1` | Bind address of the terminal web UI. |
| `INSIDERDESK_PORT` | `8765` | Port of the terminal web UI. |
| `INSIDERDESK_ALLOWED_HOSTS` | *(empty)* | Comma-separated host names the terminal also answers to, besides 127.0.0.1, localhost, [::1] and INSIDERDESK_HOST: the name in the address bar when it is reached through your own proxy. Any other Host header gets 400, which keeps DNS rebinding out. |
| `INSIDERDESK_BOTS` | *(empty)* | Comma-separated subset of bots to run (form4,congress,whales,convergence,brief). Empty = all. |
| `INSIDERDESK_LOG_LEVEL` | `INFO` | Logging level. |
<!-- settings:end -->

## Running it all day

[docs/ALWAYS_ON.md](docs/ALWAYS_ON.md) walks through each way step by step: on your own Mac, on a
small rented server (with what one cost on 2026-12-14), and the alerts on your phone.

- **One command, on a Mac or on Linux**: `.venv/bin/insiderdesk service install`, run from the
  project folder. On macOS it writes a LaunchAgent, `~/Library/LaunchAgents/local.insiderdesk.plist`: the
  desk starts when you log in and again whenever it stops, and runs with `--stay-awake`, which keeps a
  Mac on its power adapter from going to sleep (`caffeinate -s`). A closed lid, or a Mac on battery,
  still sleeps: the desk pauses with it and carries on when it wakes. On Linux it writes a systemd
  user unit where your user's service manager reads them, normally
  `~/.config/systemd/user/insiderdesk.service`, which keeps running after you log out only once
  lingering is on for your user (`loginctl enable-linger`); install and status say which.
  Either way the service reads its settings from the `.env` files only, never from the shell that
  installed it, and its log is `desk.log` beside the database (`var/desk.log`).
  `.venv/bin/insiderdesk service status` says how it is doing;
  `.venv/bin/insiderdesk service uninstall` removes it and keeps the database; `--dry-run` shows the
  file and the commands and changes nothing.
- **Docker**: `docker compose -f deploy/docker-compose.yml up -d --build` (see the notes at the top
  of [deploy/docker-compose.yml](deploy/docker-compose.yml)).
- **systemd by hand**: [deploy/insiderdesk.service](deploy/insiderdesk.service) is a user unit with
  the install steps in its header, and a sandbox that `insiderdesk service` leaves out.
- **GitHub Actions**: [deploy/github-actions-desk.yml](deploy/github-actions-desk.yml) is an
  opt-in template that runs `insiderdesk once` every 15 minutes. It does nothing until you copy it
  into `.github/workflows/` and add your secrets. It suits FORM 4 WATCH and CONGRESS RADAR; WHALE
  TRACKER needs the minute-level polling of a real process. It keeps the Senate feed off: the
  database travels in the Actions cache, which a pull request can restore, so it must never hold
  the eFD session cookie.

`insiderdesk service` has been checked against stand-ins that answer as launchctl, systemctl and
loginctl do, and the unit it writes passes `systemd-analyze verify`, spaces in its paths included.
It has not yet been run on a Mac, nor under a running systemd user manager.

The Docker image was built and run on 2026-12-14 with Docker 29.9.3 and Compose 5.7.1; the build
had two lines added to trust the TLS-intercepting proxy of the sandbox it ran in. The health check
turned healthy; the desk ran as an unprivileged user whose data folder only it can read;
`docker compose -f deploy/docker-compose.yml run --rm insiderdesk doctor --offline` passed; the
desk stopped cleanly; and when its process ended, Docker had it running and answering again within
two seconds. A build receives none of `.env`, `var/` or `.venv/` (see `.dockerignore`). The bots'
live feeds were not reached from inside that container.

The hand-installed systemd unit and the Actions template have not been run as deployments. The
package they install has been checked: a wheel built from this directory and installed into an
empty environment passes `insiderdesk doctor --offline` and serves every page of the terminal, and
`systemd-analyze verify` accepts the unit file; its only complaint was the program path, which did
not exist on the machine that ran the check.

## How it is built

[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) describes the modules and the contracts between them.
In short: each source bot fetches official records, gives every one a verdict (kept, or killed with
a reason, or unreadable) and stores it; kept records become signals; CONVERGENCE scores signals
from stored evidence; BRIEF delivers; the ledger and the terminal read the same database.

There is **no language model anywhere in the pipeline**. The "bots" are ordinary programs: every
number in a brief is parsed by deterministic code from the official record it links to (except the
reference prices a congressional brief takes from the price helper), every verdict comes from a
written rule with a named reason, and the same input always gives the same output. A chat model
summarising these feeds can misread a filing; a parser that is tested against real filings either
reads the field or reports that it could not.

```bash
.venv/bin/pip install -e '.[dev]'
```

```bash
.venv/bin/python -m pytest
```

```bash
.venv/bin/ruff check . && .venv/bin/ruff format --check .
```

The default test run is offline. Tests that contact the real services are marked `live` and run
only when asked for (`pytest -m live`).

## Licence

MIT. The data belongs to its publishers and is subject to their terms; see the Senate note above.
