# Fixtures: the roster of Congress

The four files of the public [unitedstates/congress-legislators](https://github.com/unitedstates/congress-legislators)
data set, read by `insiderdesk.sources.legislators` from its GitHub Pages site. Fetched once on
2026-12-13 by the recon step (User-Agent `insiderdesk-dev/0.1 (public filings research tool)`,
`Accept-Encoding: gzip`, one request per file; the request log is in the recon notes summarised in
`docs/sources/legislators.md`). Every response was HTTP 200 with `Last-Modified: Wed, 02 Dec 2026
19:24:0x GMT` and a weak `ETag`. The bodies are public data; they contain no cookies, tokens or
e-mail addresses (checked by `tests/test_legislators.py`).

## Data files

| File | URL | Fetched (UTC) | Original body | Committed size | sha256 of committed file | Trimming |
|---|---|---|---|---|---|---|
| `legislators-current.json` | https://unitedstates.github.io/congress-legislators/legislators-current.json | 2026-12-13T06:01:37Z | 1,470,654 bytes, sha256 `5e9fce0acb6c1a7cccd3ef23e739940d7bed149cde25c5dad149ae18fb017029` | 611,093 bytes | `eea8bfb3c709ad2a1cf06dad0e41f1208b12c66403cf3637ff313fce6f633b68` | all 539 records, each reduced by `slim_legislator` (see below) |
| `legislators-historical.json` | https://unitedstates.github.io/congress-legislators/legislators-historical.json | 2026-12-13T06:01:39Z | 13,484,000 bytes, sha256 `ed21f3d3362c957c980d330c43015e138a256fbe4a926bf192415c44c24f319f` | 211,615 bytes | `1b817ada1c6aca551e06f7f80ef4c0b4b0657d0d5df8f0638d9336e4aae4105a` | only the 175 of 12,232 records whose last term ended on or after 2023-01-03, each reduced by `slim_legislator` |
| `committees-current.json` | https://unitedstates.github.io/congress-legislators/committees-current.json | 2026-12-13T06:01:40Z | 74,732 bytes, sha256 `640ab5c262dd47b462f3a781d07dc417db8606a324f3b0a5422e7629c38e34ec` | 74,732 bytes | `640ab5c262dd47b462f3a781d07dc417db8606a324f3b0a5422e7629c38e34ec` | none: byte-for-byte copy (49 committees, 181 subcommittees) |
| `committee-membership-current.json` | https://unitedstates.github.io/congress-legislators/committee-membership-current.json | 2026-12-13T06:01:41Z | 482,605 bytes, sha256 `edfbe31115e92625a079fb35eeb9c65248bc604be82b804f9888eb267a1d69ba` | 482,605 bytes | `edfbe31115e92625a079fb35eeb9c65248bc604be82b804f9888eb267a1d69ba` | none: byte-for-byte copy (230 committee keys, 3,915 seats) |

### How the legislator files were slimmed

`insiderdesk.sources.legislators.slim_legislator(record)` keeps, in the data set's own layout, only
the fields the module reads, so a slimmed file is still a valid input in the upstream format:

- `id.bioguide` (the other ids are dropped);
- `name`: `first`, `middle`, `last`, `suffix`, `nickname`, `official_full` (when present);
- `other_names`: `first`, `middle`, `last` (when present);
- `terms`: `type`, `start`, `end`, `state`, `district`, `party` (addresses, phones, URLs, `class`,
  `how`, `end-type`, `party_affiliations` and `caucus` are dropped);
- `leadership_roles`: `title`, `chamber`, `start`, `end`.

`bio` and `family` are dropped. The historical file is additionally cut to legislators whose last
term ended on or after 2023-01-03 (the start of the 118th Congress), the same rule
`load_roster` applies (`departed_cutoff`: the start of the Congress before the one in session).
The files are written as JSON with two-space indentation and UTF-8 characters kept, like upstream.
The tests check that every committed record is unchanged by `slim_legislator`.

## Expected results (generated, then checked by hand)

| File | Size | sha256 | Content |
|---|---|---|---|
| `expected/house_index_matches.json` | 73,094 bytes | `ccf631fab0308850836ee15411491bb56c4267daa0afa1686327333d273288ec` | every PTR row (FilingType P) of `tests/fixtures/house/index/2025FD.zip` and `2026FD.zip`: DocID -> status, bioguide, rules, hand-check note |
| `expected/senate_search_matches.json` | 15,320 bytes | `3891e1457dbf8579ec1bc8327f09198aef6a14128194dbdc2c17657caebc3684` | every distinct reference of `tests/fixtures/senate/expected/search_*.json`: report id -> status, bioguide, rules, hand-check note |

Generated on 2026-12-13 by running `Roster.match` over the fixtures with the clock at
2026-12-13; the test recomputes every row. Each row that is not an exact seat-and-surname match
(30 House rows, 7 Senate rows), and each exact match whose printed first name differs from the
published one (24 House rows), carries a `note` with the hand check; the list and the reasons are in
`docs/sources/legislators.md`.
