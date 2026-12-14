# How CONVERGENCE scores a signal

Every candidate that survives a source bot's hard filter is scored from 0 to 100. Anything under the
threshold (default **80**, `CONVERGENCE_THRESHOLD`) dies and is never briefed. The points, the
evidence behind each one, and the reason a signal died are stored and shown in the terminal, in
`insiderdesk explain <id>` and in the brief itself.

**What the score is.** A fixed, published rubric that says which *combinations* of public evidence
deserve a human's attention: who bought, how much, how many others did the same, how fresh the
disclosure is, whether a second source corroborates it.

**What the score is not.** It is not a prediction, a backtested edge, or advice. The weights are a
judgement, written down so they can be argued with and changed. Nothing here has been shown to make
money, and the paper ledger exists precisely so that claim can be checked over months instead of
assumed.

The rubric lives in [`src/insiderdesk/data/scoring.yaml`](../src/insiderdesk/data/scoring.yaml).
Print the one in effect with `insiderdesk rubric`; override it with `INSIDERDESK_SCORING=/path/to/your.yaml`.
The worked examples below are recomputed by the test suite (`tests/test_docs.py`), so this page
cannot drift from the code.

## The order of things

1. **A source bot applies a hard filter.** FORM 4 WATCH keeps only open-market cash purchases
   (code P) of at least `FORM4_MIN_USD` that are not 10b5-1 plan trades, offering or placement
   purchases; CONGRESS RADAR keeps stock and option trades by sitting members above the lowest
   amount bracket; WHALE TRACKER keeps a market outcome only when at least `WHALE_MIN_WALLETS`
   tracked wallets bought it inside `WHALE_WINDOW_SECONDS`. Everything else is *killed with a
   reason* and counted in the funnel.
2. **CONVERGENCE gathers evidence from the database at scoring time**: other insiders buying the
   same issuer, other members trading the same ticker, a congressional purchase next to an insider
   purchase. It reads stored records only; it never guesses. Only records a source bot kept count
   as evidence, with one exception: the insider cluster also counts open-market purchases killed
   only for being under `FORM4_MIN_USD`. A ticker is matched in every spelling of its share class
   (`BRK.B`, `BRK/B` and `BRK-B` are one): a Form 4 keeps the symbol as its filer typed it, a
   congressional report as it was printed.
3. **The rubric turns that evidence into points.** The total is clamped to 0-100.
4. **CONVERGENCE decides the signal's fate**, in this order:
   - it cannot be scored (a malformed record makes gathering the evidence or the arithmetic
     fail): killed (`score_error`), counted as an error of the pass and never briefed. It is
     scored again only when its bot refreshes it or new evidence flags it. BRIEF ends a passed
     signal the same way when it cannot format its brief, and the duplicates that signal held back
     are scored again;
   - published longer ago than `ALERT_MAX_AGE_HOURS` (48), or loaded as startup context: killed
     (`stale_at_first_sight`). Old filings are context for clusters, not news;
   - under the threshold, or vetoed (see the whale clusters below): killed
     (`score_below_threshold`);
   - the same subject was already briefed inside `alert_cooldown_hours` (24), unless this signal
     is at least `realert_min_gain` (10) points stronger than each of those briefs, sent or not
     (every one counts, not only the latest); or another signal on the subject, passing now or
     waiting for BRIEF, scores higher (the earlier one on a tie): suppressed
     (`duplicate_recent_alert`). The cool-down is counted from when the signal was first
     recorded, not from its latest scoring: a brief written up to 24 hours before the signal
     arrived, or at any time since, holds it back. A brief not sent yet counts at its signal's
     current score, the one it will go out with, and holds back a signal that does not score
     higher even when `realert_min_gain` is 0. A signal that beats every such brief by
     `realert_min_gain` supersedes the ones not sent yet: each is withdrawn before it is sent
     (superseded by a stronger signal) and its signal is suppressed as a duplicate, so one brief
     on the subject goes out, not two. A signal that one of those briefs still holds back
     supersedes none of them. That holds whichever arrived first: when a re-score lowers its own
     signal's score, the duplicates the brief held back are scored again in that pass. Each
     re-score of a signal whose brief has not gone out measures it again, as a newcomer would be,
     against the briefs inside its cool-down written before its own: when one of them holds it back
     now (its score fell, or the rubric changed), its brief is withdrawn before it is sent and the
     signal is suppressed as a duplicate. A brief written after its own does not hold it back:
     that brief's signal either had this brief inside its own cool-down and had to beat it, or
     arrived after this brief's cool-down had run out. A brief
     that was withdrawn or given up never went out, so it holds nothing back: the duplicates
     decided within the cool-down before its signal was first recorded, or since, are scored
     again (in the same pass when a re-score of its own signal withdraws it, otherwise in the
     next one), and one of them that is old news by then stays suppressed. A signal waiting for
     BRIEF holds its duplicates back the same way: when a re-score finds that it no longer
     passes, cannot score it, or scores it lower, or when it loses its subject to a stronger
     signal or to a brief that holds it back, they are scored again in that pass, and the
     strongest one that is still news can go out. A signal that passed and was then suppressed
     while it waited for BRIEF counts as decided when it was suppressed;
   - otherwise it passes, and BRIEF writes the five-line message once and delivers it. Delivery is
     at-least-once: a post that timed out may have arrived and is sent again.
5. **When new evidence arrives the signal is re-scored**, from either source: an insider purchase
   filed after a congressional buy of the same ticker sends that buy back to be scored, and the
   reverse. A re-score never briefs old news: a director's purchase that died alone stays killed
   once it is older than the age limit, but it still counts as cluster evidence, so two more
   insiders filing later can pass on it. Nor does a re-score brief a duplicate because the
   cool-down has run out since it was held back: it stays suppressed unless it now beats each
   brief inside its cool-down by `realert_min_gain`.

## Insider buys (FORM 4 WATCH)

| Component | Points | Fires when |
|---|---:|---|
| base | 35 | the row is an open-market cash purchase that survived the filter |
| size | 5 / 10 / 20 / 25 | dollars paid: $250K / $500K / $1M / $5M and up |
| role | 0 to 25 | CEO 25; CFO, chair, president, COO 20; other officer 14; director 10; 10% owner 5 |
| cluster | 15 / 25 / 30 | 2 / 3 / 4 or more distinct insiders bought the issuer within `FORM4_CLUSTER_DAYS` (14) either side; a co-buyer counts from $25K; joint filers of one purchase count once |
| conviction | 3 / 5 / 8 | the purchase raised the reported holding by 10% / 25% / 100%; a first reported position scores 8 |
| timely | 5 | every purchase on the form was filed within the two business days Section 16 allows |
| late | -10 | at least one purchase was filed later than that (each has its own deadline): the news is older than it looks. A purchase dated after the filing day, or more than ten years before it, is taken for a mistyped date: it never makes a filing late, the filing gets no timely points, and the brief names the date |
| congress overlap | 5 | a member of Congress disclosed buying the same ticker, traded between 45 days before the insider's purchase and the day the Form 4 was filed (Washington time). A report disclosed later counts once it arrives, and the signal is scored again; a put sold is not a purchase and does not count |
| congress committee overlap | 10 | ... and that member sits on a committee with jurisdiction over the issuer's sector (replaces the 5) |
| entity owner | -15 | the buyer is a fund or company rather than a person |
| footnote caution | -20 | footnotes mention an offering, placement or plan without saying this purchase was one |
| penny stock | -10 | paid under $1.00 a share |
| fund or shell | -15 | the issuer is a closed-end fund or blank-check company (SIC 6726, 6770) |

Worked examples:

- A CEO buys $1.2M, files on time, nobody else is buying: 35 + 20 + 25 + 5 = **85**, briefed. <!-- score:ceo_1m_alone=85 -->
- A director buys $300K, on time, alone: 35 + 5 + 10 + 5 = **55**, killed. <!-- score:director_300k_alone=55 -->
- The same director, but two more insiders bought that fortnight: 55 + 25 = **80**, briefed. <!-- score:director_300k_cluster3=80 -->
- A CFO buys $600K and files a week late: 35 + 10 + 20 - 10 = **55**, killed. <!-- score:cfo_600k_late=55 -->
- A fund that owns 10% buys $6M, on time: 35 + 25 + 5 + 5 - 15 = **55**, killed. <!-- score:fund_6m=55 -->
- A CEO buys $1.2M, on time, and a footnote mentions a concurrent offering: 85 - 20 = **65**, killed. <!-- score:ceo_1m_offering_hint=65 -->

## Congress trades (CONGRESS RADAR)

The amount is a range, exactly as disclosed; the rubric uses its lower bound. Size alone never
passes: it takes a committee with jurisdiction plus a fresh, sizeable trade, or several members
moving the same way.

| Component | Points | Fires when |
|---|---:|---|
| base | 20 / 10 | buy side / sell side of the stock by someone who was a member of Congress on the trade date, read from the official report. A put bought is on the sell side, a put sold on the buy side; the reason says what was done ("put option purchase (a bet on a fall)") |
| amount | 5 to 25 | lower bound of the range: $15,001 5; $50,001 10; $100,001 15; $250,001 20; $500,001 23; $1,000,001 25 |
| committee | 25 / 8 | the member sits on a committee whose jurisdiction covers the issuer's sector / only on an economy-wide committee |
| committee rank | 5 | ... and chairs that committee or is its ranking member |
| leadership | 8 | Speaker, floor leader or whip |
| cluster | 12 / 20 / 25 | 2 / 3 / 4 or more members were on the same side of the ticker within `CONGRESS_CLUSTER_DAYS` (30) either side (a put counts on the side it takes) |
| freshness | 15 / 10 / 5 / 0 | disclosed within 7 / 15 / 30 / 45 days of the trade |
| late | -5 | disclosed after the 45 days the STOCK Act allows |
| owner | 5 / 2 / 0 | the member / joint / spouse or dependent child |
| option | 5 | a call option bought: a leveraged bet on a rise (not a put, and not an option sold) |
| insider overlap | 10 | an insider of the issuer made an open-market purchase within 30 days that FORM 4 WATCH kept (at least `FORM4_MIN_USD` on the form, not a 10b5-1 plan or offering purchase); buy side only: a purchase, or a put sold |

Worked examples:

- A member buys $100,001-$250,000, no relevant committee, disclosed 28 days later: 20 + 15 + 5 + 5 = **45**, killed. <!-- score:member_100k_no_committee=45 -->
- A member on the committee with jurisdiction buys $250,001-$500,000 and discloses in 6 days: 20 + 20 + 25 + 15 + 5 = **85**, briefed. <!-- score:member_250k_committee_fresh=85 -->
- A spouse account buys $50,001-$100,000, the member sits on the committee, two other members bought too, disclosed in 20 days: 20 + 10 + 25 + 20 + 5 = **80**, briefed. <!-- score:member_50k_committee_cluster3=80 -->
- A committee member sells over $1,000,000, disclosed 40 days later: 10 + 25 + 25 + 0 + 5 = **65**, killed. <!-- score:member_sale_1m=65 -->

**Read every congressional signal with its lag.** The law gives members up to 45 days to report,
and the measured median on the Senate side is about four weeks. A brief about a congressional
trade is a brief about something that happened last month. The brief states the lag, and the
terminal has a panel for it.

## Whale clusters (WHALE TRACKER)

| Component | Points | Fires when |
|---|---:|---|
| base | 40 | at least `WHALE_MIN_WALLETS` (3) tracked wallets bought the same outcome inside the window |
| wallets | 10 / 18 / 25 | 4 / 5 / 6 or more distinct wallets |
| size | 3 / 8 / 14 / 20 | combined net buying in the window (each wallet's sells and its buys of the other outcome are subtracted first): $5K / $25K / $100K / $500K |
| rank | 5 / 10 | one / two or more of the wallets are among the 10 most profitable tracked wallets |
| price room | 8 | volume-weighted entry between 0.10 and 0.90: the outcome is still open |
| price room | -25 / -10 | entry above 0.97 (near-certain, no information) / below 0.03 (a long shot) |
| tight | 5 | the whole cluster formed inside five minutes |
| meaningful | 4 | every counted wallet's net buying is at least $1,000 |
| opposing | -8 each, floor -20 | tracked wallets sold this outcome or bought the other side in the window |
| thin market | -10 | the market has under $10,000 of liquidity |
| dissolved | -100, veto | wallets sold out (or hedged with the other outcome) while the window was still open, and fewer than `WHALE_MIN_WALLETS` net buyers are left. The signal stays on record and is killed |
| contradicted on chain | -100, veto | the signal was emitted before its fills could be checked on Polygon, and the chain later contradicted them (`details.onchain_verified` is `false`). The signal keeps the facts it was emitted with, stays on record and is killed; a brief already sent keeps its alert, one not sent yet is withdrawn |

A **veto** means the signal's claim no longer holds. It holds the total at 0, and the signal fails
whatever the threshold or the other components. The -100 alone would not be enough: a very strong
cluster sums to as much as 112 before the cap, which would leave 12 points, above a threshold set
that low.

Worked examples:

- Three wallets put $2,000 each into an outcome at 0.55 over ten minutes: 40 + 3 + 8 + 4 = **55**, killed. <!-- score:three_wallets_small=55 -->
- Five wallets, two of them among the ten most profitable tracked ones, buy $150,000 at 0.42 inside four minutes: 40 + 18 + 14 + 10 + 8 + 5 + 4 = **99**, briefed. <!-- score:five_wallets_150k=99 -->
- Six wallets buy $600,000 of an outcome already trading at 0.985: 40 + 25 + 20 - 25 + 4 = **64**, killed. <!-- score:six_wallets_near_certain=64 -->

A prediction-market wallet is a pseudonymous address. The tracked wallets are taken from
Polymarket's own profit leaderboard in rank order, leaving out wallets that have not traded for
`WHALE_ACTIVE_DAYS` days and accounts that earned less than `WHALE_MIN_PROFIT_RATIO` dollars per
share traded (the profile of a market maker, whose buying carries no view). Both tests are
heuristics: the API has no "market maker" field, and past profit on that board says nothing
certain about the next trade.

## Changing the rubric

Copy `scoring.yaml`, edit it, and point `INSIDERDESK_SCORING` at your copy. `insiderdesk doctor`
validates it, `insiderdesk rubric` prints what is in effect, and every stored score records the
rubric version it was computed with. Re-scoring happens on the next CONVERGENCE pass for signals
that receive new evidence; older scores keep the version they were scored under. A copy with
anything the desk cannot use is refused with the field or the YAML line named: a number left
empty or written as words, a value YAML cannot build (a date such as `2026-13-01`), a value JSON
cannot carry, even one the scorer does not read (binary data written with `!!binary`, `.nan` or
`.inf`, text with a lone surrogate such as `"\uD800"`, an integer of more than 4,300 digits, a list
or mapping that contains itself through an alias), a `version` that cannot be written as text, or
an `alert_cooldown_hours` over 876000 (100 years). `doctor` reports it, CONVERGENCE will not start
on it, and the terminal shows the problem where the rubric would be.
