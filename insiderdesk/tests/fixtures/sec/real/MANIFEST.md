# Real EDGAR documents: manifest

Used by `tests/test_form4_real.py`, which checks `parse_form4`, the role and name helpers, the Form 4
kill rules (`evaluate`) and `parse_submission` against these files.

## Where these files come from

Every file in this folder was taken on 2026-12-13 from a public GitHub repository that keeps it as
test data, and is kept byte for byte as downloaded (size and SHA-256 below). Each one is believed to
be a copy of a document EDGAR published, verbatim except where the notes below say otherwise: the
complete submission files carry EDGAR's own SGML header (accession number, acceptance stamp, filer
blocks) around the ownership XML, and the bare XML files are complete `ownershipDocument`s with
issuer and owner CIKs, signatures and footnotes. Two files are containers, kept whole as their
repositories keep them: a gzip-compressed XML file, and a VCR cassette (YAML) in which another
project's test suite recorded two EDGAR responses. The tests take the document out of them.

**None of these files was fetched from sec.gov by this project, and none has been compared with
EDGAR yet.** `www.sec.gov` refuses automated clients that do not declare a contact in their
`User-Agent`, and no contact (`SEC_USER_AGENT`) was configured when the files were collected, so
no request was sent to any `sec.gov` host.

## How to check them against EDGAR

Once `SEC_USER_AGENT` is configured, each filing can be fetched from EDGAR's archive, from the
issuer CIK (without leading zeros) and the accession number (with and without dashes):

```
https://www.sec.gov/Archives/edgar/data/<issuer CIK>/<accession without dashes>/<accession>.txt
https://www.sec.gov/Archives/edgar/data/<issuer CIK>/<accession without dashes>/<accession>-index.htm
```

The first is the complete submission text file; the index page lists the documents of the filing,
among them the primary ownership XML.

- The 13 `*.txt` files are complete submission text files: compare them byte for byte with the
  first URL. Their accession number is their file name.
- The cassette holds one: it recorded the first URL under the reporting owner's folder,
  `https://www.sec.gov/Archives/edgar/data/1462356/000032019322000061/0000320193-22-000061.txt`
  (accession number `0000320193-22-000061`; issuer folder `320193`). Its second recording is the
  reporting owner's `https://data.sec.gov/submissions/CIK0001462356.json`, which has changed since.
- The `*.nc` file is the same filing in the dissemination format of EDGAR's daily feed archives
  (accession number `0001562180-25-000280`, issuer CIK 1860782). The archive serves the filing as
  a complete submission text file with a different header: compare the ownership XML inside.
- `AAPL_form4_levinson.xml.gz` is the ownership XML of accession number `0001214128-26-000004`
  (issuer CIK 320193), as stated by its repository's test `tests/parse_form4_xml_tests.rs`; the
  file itself does not name it. Compare the decompressed file with the primary document.
- `374WaterForm4.xml` and `form4.snow.xml`: accession number unknown. Find the filing in the
  issuer's filing list (`https://data.sec.gov/submissions/CIK<10-digit CIK>.json`) by period of
  report and reporting owner: 374Water Inc., issuer CIK 933972, period 2025-04-30, owner CIK
  2064133; Snowflake Inc., issuer CIK 1640147, period 2022-12-13, owner CIK 1402349.

## Files

Source repositories and their licences, as stated by each repository:

- `dgunning/edgartools`: MIT (`license = "MIT"` in its `pyproject.toml`). Commit
  `d0d6c0281752dad7a77f08f4b135824c3fb9e0de`.
- `jzombie/rust-sec-fetcher`: PolyForm-Noncommercial-1.0.0 (`license` in its `Cargo.toml`). That
  licence covers the repository's own work; the document itself is a public SEC filing. Commit
  `5e712743de39263f5605d9026bfe86df21b170df`.
- `mjpozz/form4lens`: MIT (its `LICENSE` file). Its tests describe these fixtures as "real EDGAR
  filings saved in tests/fixtures (fetched Nov 2026)". Downloaded from the `main` branch: the
  commit could not be resolved (see Notes).

Case numbers in the last column: 1 open-market purchase (code P); 2 sale (S), including Rule
10b5-1 plans; 3 grant or award (A); 4 exercise or conversion (M, C) with its derivative line, and
a sale that follows; 5 tax withholding (F); 6 gift (G); 7 several reporting owners; 8 a 10% owner
that is a company or fund; 9 amendment (4/A); 10 weighted-average price in a footnote, and a value
replaced by a footnote reference; 11 holding lines next to transactions; 12 schema versions; 13
unusual cases.

| File | Repository | Source URL (pinned to a commit unless noted) | Bytes | SHA-256 | Schema | Type | Period | What it shows |
|---|---|---|---|---|---|---|---|---|
| `edgartools/0001127602-25-001055.txt` | dgunning/edgartools (MIT) | https://raw.githubusercontent.com/dgunning/edgartools/d0d6c0281752dad7a77f08f4b135824c3fb9e0de/data/sgml/0001127602-25-001055.txt | 9555 | `06c615e698e56c348ef98b06770d914f5657f4879d82ba09221cd5be7d85e5a0` | X0508 | 4 | 2025-01-10 | Complete submission text file with an EX-24. An officer's sale at a weighted-average price (2, 10); 10b5-1 box present and 0 (12) |
| `edgartools/0001562180-25-000280.nc` | dgunning/edgartools (MIT) | https://raw.githubusercontent.com/dgunning/edgartools/d0d6c0281752dad7a77f08f4b135824c3fb9e0de/data/localstorage/filings/20250108/0001562180-25-000280.nc | 7099 | `57b245a7a90346c5625d0624ea377373e5074bed241da570858a3cfc3ba3bd09` | X0508 | 4 | 2025-01-06 | Dissemination format: `<SUBMISSION>`, no `<SEC-HEADER>`, lines after the first ended by a bare carriage return (13). Grant of units and options (3); flags written `true`/`false`, amounts with two decimals, officer title given in the remarks (13); date exercisable replaced by a footnote (10) |
| `edgartools/374WaterForm4.xml` | dgunning/edgartools (MIT) | https://raw.githubusercontent.com/dgunning/edgartools/d0d6c0281752dad7a77f08f4b135824c3fb9e0de/data/ownership/374WaterForm4.xml | 5396 | `6517d04a6984015e99fc021a042278b00818eefec04e1e191d4f65d21f1f14e6` | X0508 | 4 | 2025-04-30 | Bare ownership XML. Grant in both tables (3); the option line's amount owned afterwards (757,756) differs from its 757,576 granted, as filed (13); date exercisable replaced by a footnote (10) |
| `edgartools/form4.snow.xml` | dgunning/edgartools (MIT) | https://raw.githubusercontent.com/dgunning/edgartools/d0d6c0281752dad7a77f08f4b135824c3fb9e0de/data/form4.snow.xml | 21803 | `ce4e1d7e029402792cf56a963a6cde0267f083cca1955d441a8d7bb8d7634b63` | X0306 | 4 | 2022-12-13 | Bare ownership XML. Option exercise with its Table II line and five sales after it (4, 2); weighted-average prices (10); eight indirect holding lines (11); schema before the 10b5-1 box (12) |
| `edgartools/test_problem2_full_footnote_fallback_on_real_pre_checkbox_filing.yaml` | dgunning/edgartools (MIT) | https://raw.githubusercontent.com/dgunning/edgartools/d0d6c0281752dad7a77f08f4b135824c3fb9e0de/tests/cassettes/test_problem2_full_footnote_fallback_on_real_pre_checkbox_filing.yaml | 65735 | `da3e8c619fbab1ce8bf7927e17a30b336a709cd4da18b75d0c528f9ee5741877` | X0306 | 4 | 2022-05-04 | VCR cassette recorded on 2026-06-19 (response `Date` headers): the complete submission text file `0000320193-22-000061` and the owner's submissions API document. Seven officer sales under a Rule 10b5-1 plan stated only in a footnote (2, 12); weighted-average prices (10); the acceptance stamp next to the API's `acceptanceDateTime` (13) |
| `form4lens/0000882184-26-000174.txt` | mjpozz/form4lens (MIT) | https://raw.githubusercontent.com/mjpozz/form4lens/main/tests/fixtures/0000882184-26-000174.txt (branch, not pinned) | 6759 | `6da53f6b0ceab891a9a9e68ae54cb6c04e6128522af9809b167fc2c8f36b2d4a` | X0609 | 4 | 2026-11-20 | Units vest (M) into common stock, with the Table II line (4); the price of the common-stock line, and the conversion price and both dates of the unit line, hold only a footnote reference (10) |
| `form4lens/0001128928-26-000125.txt` | mjpozz/form4lens (MIT) | https://raw.githubusercontent.com/mjpozz/form4lens/main/tests/fixtures/0001128928-26-000125.txt (branch, not pinned) | 6710 | `85a5d75726fcdd4fc96362b93b878fadb7e878fbcff928ecc123d39ebc68fd93` | X0609 | 4/A | 2026-11-18 | Amendment with `dateOfOriginalSubmission` 2026-11-20, filed to add an EX-24 (9); a director's deferred-stock grant in Table II only (3); expiration date replaced by a footnote (10) |
| `form4lens/0001183010-26-000071.txt` | mjpozz/form4lens (MIT) | https://raw.githubusercontent.com/mjpozz/form4lens/main/tests/fixtures/0001183010-26-000071.txt (branch, not pinned) | 8849 | `4cc854956712c84fe73c92d22c475af2f121ab1f36fe5d641fb8a291e8d2a561` | X0609 | 4 | 2026-11-20 | Three purchases by a director and 10% owner, 149,627.60 dollars in all, with the 10b5-1 box ticked (1); weighted-average price footnote attached to the amount-owned column (10, 13); a holding line (11); box written `true` (12) |
| `form4lens/0001193125-26-475944.txt` | mjpozz/form4lens (MIT) | https://raw.githubusercontent.com/mjpozz/form4lens/main/tests/fixtures/0001193125-26-475944.txt (branch, not pinned) | 4716 | `32396e4fc33cc436acd9eb109457cd2bee8061ac65d3b278faa82aded26be039` | X0609 | 4 | 2026-11-20 | A fund manager (a company) as 10% owner and "other" (8); an "exit" Form 4: no longer subject to Section 16, no transaction and no holding at all (13) |
| `form4lens/0001193125-26-476417.txt` | mjpozz/form4lens (MIT) | https://raw.githubusercontent.com/mjpozz/form4lens/main/tests/fixtures/0001193125-26-476417.txt (branch, not pinned) | 27951 | `ce441d10c8a5c28446e817278a1a400a5372a145b643fe0ab0a92e5d78f4064d` | X0609 | 4 | 2026-11-20 | One purchase of 15,000,000 dollars, held indirectly (1); five reporting owners (7), all fund entities and 10% owners (8); trading symbol `NONE`, fractional share counts, no industry code in the header, an EX-99.1 (13) |
| `form4lens/0001213900-26-110428.txt` | mjpozz/form4lens (MIT) | https://raw.githubusercontent.com/mjpozz/form4lens/main/tests/fixtures/0001213900-26-110428.txt (branch, not pinned) | 10565 | `06b3228cfbfa2be6619a735631afff58b95ff9f4b75c93e7c70bc217d6b217e5` | X0609 | 4 | 2026-10-15 | The chief executive's units vest (M) with their Table II line, and shares are sold to cover the tax under a 10b5-1 plan, coded S (4, 2); price of the vesting line replaced by a footnote, weighted average on the sale (10); a holding line through a family trust (11) |
| `form4lens/0001493152-26-046736.txt` | mjpozz/form4lens (MIT) | https://raw.githubusercontent.com/mjpozz/form4lens/main/tests/fixtures/0001493152-26-046736.txt (branch, not pinned) | 6930 | `baf0fc9765125e2b9e7b4ceee5d09ad4025fb1bf5e5b08eb8bf56b1cc478e0b3` | X0609 | 4 | 2026-10-09 | Two small purchases by the chief executive, through his company, with the 10b5-1 box ticked (1); American depositary shares (13) |
| `form4lens/0001520262-26-000135.txt` | mjpozz/form4lens (MIT) | https://raw.githubusercontent.com/mjpozz/form4lens/main/tests/fixtures/0001520262-26-000135.txt (branch, not pinned) | 12652 | `f4d66ec99f4330a9390e788f0fb49d463e37be6cc43caa72a3f48b4b8bd84272` | X0609 | 4 | 2026-11-24 | Two option exercises with their Table II lines and the sale that follows (4); 10b5-1 box and footnotes (2); weighted-average price (10) |
| `form4lens/0001536588-26-000050.txt` | mjpozz/form4lens (MIT) | https://raw.githubusercontent.com/mjpozz/form4lens/main/tests/fixtures/0001536588-26-000050.txt (branch, not pinned) | 15613 | `1aa162f57a0bbcd9c4474d03a54c2a3c85c1425074c727f814212be242777f25` | X0609 | 4 | 2026-11-20 | Four small open-market purchases, 16,793.80 dollars in all (1); four reporting owners (7): a fund and its manager (8) and two people, all 10% owners; the ticker as security title, no footnotes, explanations in the remarks (13) |
| `form4lens/0001610717-26-000466.txt` | mjpozz/form4lens (MIT) | https://raw.githubusercontent.com/mjpozz/form4lens/main/tests/fixtures/0001610717-26-000466.txt (branch, not pinned) | 10036 | `9c1fb12cddeb8247a5c56840cf4cec027cf2400cbb7914511ec78f377255b47f` | X0609 | 4 | 2026-11-20 | A director's sales under a 10b5-1 plan, box and footnote (2); weighted-average prices (10) |
| `form4lens/0001823951-26-000011.txt` | mjpozz/form4lens (MIT) | https://raw.githubusercontent.com/mjpozz/form4lens/main/tests/fixtures/0001823951-26-000011.txt (branch, not pinned) | 69371 | `93e0d8ccaa55c34f6af10f4003c72c16b1532488b68742f5efb5aa0dda5a69dc` | X0609 | 4 | 2026-11-20 | Units vest (M) and Class B converts (C) into Class A, with seven Table II lines, then twenty sales to cover the tax under a 10b5-1 plan (4, 2) and a gift to charity (6); weighted-average prices; the prices of the conversion lines, the conversion prices and the dates of the Table II lines replaced by footnotes (10); code C, officer title in the remarks (13) |
| `form4lens/0001920996-26-000008.txt` | mjpozz/form4lens (MIT) | https://raw.githubusercontent.com/mjpozz/form4lens/main/tests/fixtures/0001920996-26-000008.txt (branch, not pinned) | 7996 | `f672d1f2823c71d6f838f9a5f6a3bd00043f035985cac85a2dd0bf4c3ad51033` | X0609 | 4 | 2026-11-23 | The chief financial officer's sales: one to cover the tax (coded S), one under a 10b5-1 plan stated only in a footnote while the box is 0 (2); average execution prices (10); a footnote on the amount owned afterwards (13) |
| `rust-sec-fetcher/AAPL_form4_levinson.xml.gz` | jzombie/rust-sec-fetcher (PolyForm-Noncommercial-1.0.0; the document itself is a public SEC filing) | https://raw.githubusercontent.com/jzombie/rust-sec-fetcher/5e712743de39263f5605d9026bfe86df21b170df/tests/fixtures/AAPL_form4_levinson.xml.gz | 1285 | `50d1ff82e6c6b27f9a42bbcf3de80c4883626ec8d88dfc0f487619f678b74662` | X0508 | 4 | 2026-02-24 | Gzip-compressed ownership XML (6,251 bytes, SHA-256 `fbf818238791408c563aa612c569b01336915624aa91c6b2ee209ab7f0fc55db` decompressed). A director's gift (6), an automatic unit grant in Table II (3), a holding line held by his spouse (11) |

## Notes

- **The form4lens files are not pinned to a commit.** They were downloaded from `main`-branch URLs.
  `api.github.com` and `github.com` each refused this project's first request with `403`, and by
  the rules of the collection neither was asked again, so the branch could not be resolved to a
  commit; web searches did not show one either (public listings give the repository as created on
  2026-11-28 and last pushed on 2026-12-02). The SHA-256 above pins the content, and each file's
  accession number pins the original on EDGAR. The branch URL may serve other bytes later.
- **Not covered by any file here:** case 5 (no code F line: the tax sales in these files are coded
  S); an open-market purchase by an officer or director without the 10b5-1 box (the two purchases
  by insiders, case 1, both have it ticked) and one above 250,000 dollars by an officer or
  director; schema `X0407`; codes J, K, X, V, W, I, U and D; timeliness `L`; an equity swap; a
  blank symbol (`NONE` is covered); XML namespaces; numbers with thousands separators. Nor, found
  by the second reading below: any open-market purchase that the default threshold keeps (the
  only purchase above it is the trust's subscription); a code P line reported as disposed, with
  price 0, or with its price only in a footnote; a footnote stating an offering, placement or plan
  purchase on a code P line; a 4/A repeating a purchase; several owners with different boxes; a
  deemed execution date, an amount owned given as a value, a derivative holding line, a line on
  Form 5 (`transactionFormType` 5), a date with a time-zone suffix; the 10b5-1 box missing from an
  X0508 or X0609 document (only the two X0306 files lack it).
- **A second, independent reading (2026-12-13).** Every document was read again with a separate
  regular-expression script that does not import insiderdesk, and every value the first reading
  had put in the test was derived again (2,593 values), sizes and hashes included: all agree. The
  signatures, added to the test since, were read the same way. One verdict needed a closer look:
  the purchase in `form4lens/0001193125-26-476417.txt` is a subscription for shares that have no
  market (symbol `NONE`, file number 000-56723, 585,480.0937 shares at 25.62 dollars making
  15,000,000.00 dollars), so a reader expects `f4_not_open_market`. The code agrees: rule e of
  `form4_rules` kills a purchase in an issuer whose document gives no trading symbol and for which
  no ticker is known (the test passes no ticker list; the bot asks EDGAR, and a ticker listed
  there would let the purchase past rule e). No verdict case of the test is marked `xfail`: its
  `CODE_DISAGREES` is empty. Doubts that only EDGAR can settle:
  - `edgartools/form4.snow.xml` is not byte for byte what EDGAR published: it has no XML
    declaration, and its footnotes are hard-wrapped near 120 columns with continuation
    indentation, as an editor leaves them. Its figures agree with each other (the five sales add
    up to the 200,000 shares exercised, the balances run down line by line, every price lies in
    its footnote's range); the option line's `A` for an exercise and its `200000.0` underlying
    shares cannot be checked.
  - `edgartools/0001562180-25-000280.nc`: after one line feed, all 211 lines end in a bare carriage
    return. EDGAR's feed archives are not known to be written that way; the storage of the
    repository is the likelier source. The content is coherent (film number 25519649, filed
    2025-01-08 for 2025-01-06).
  - `edgartools/374WaterForm4.xml`: the option line's 757,756 owned afterwards (the units line's
    number) against 757,576 granted reads like a slip of the filer; that EDGAR shows the same is
    not known.
  - `form4lens/0001183010-26-000071.txt` carries a second signature, for a trust that is not one of
    its reporting owners: unusual, not a sign of editing.
  - The twelve form4lens files are coherent inside (CIKs, names, dates, share arithmetic, the
    X0609 elements, Workiva file names whose Unix times fall 3 and 4 seconds before the acceptance
    stamps) but come from a young repository, on a branch that is not pinned.
- **Seen but not kept:**
  - `dgunning/edgartools` `tests/cassettes/test_current_filings_get_accession_number_not_found.yaml`
    at the same commit: real recordings of EDGAR's "latest filings" Atom feed (2025-12-12),
    3,427,320 bytes, over the size limit of 300 KB, and each feed page carries an e-mail address in
    its `author` element. No Atom feed sample is kept.
  - `bluetouff/13flow` `tests/fixtures/form4-alphabet-reporting-owner.xml` at commit
    `2be32c5aac7ff398c712383c675d06a54702d865`: an excerpt (the reporting-owner part), not a whole
    document.
- No file has been edited, recompressed or re-encoded, and the file names are those of the source
  repositories. None contains an e-mail address, a cookie or a token; the cassette recorded no
  cookie, authorization or user-agent header. `tests/test_form4_real.py` checks the sizes, the
  hashes and the absence of e-mail addresses.
