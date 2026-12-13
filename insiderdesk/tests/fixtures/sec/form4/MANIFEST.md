# Form 4 fixtures

Every file in this folder is SYNTHETIC: it was written by hand for insiderdesk's tests, in the shape of
the SEC ownership XML (root `ownershipDocument`) as described by the published schema. None of them is
a real SEC filing and none was downloaded. Issuers, people, funds, CIKs (all in the 0000999xxx range),
tickers, prices and footnotes are invented. Each file says so in a comment right after the XML
declaration.

The files are read by `tests/test_form4_xml.py` (parser) and `tests/test_form4_rules.py` (kill rules).
Amounts are chosen against the 100,000 dollar threshold those tests pass to `evaluate`.

| File | Case it covers |
| --- | --- |
| `ceo_single_purchase.xml` | CEO and director, one open-market purchase over the threshold (10,000 x $25.50), full address block, empty `<value>` timeliness |
| `multi_row_weighted_average.xml` | CFO, three purchase rows on two days, each price footnoted as a weighted average; numbers written with thousands separators; encoding declaration |
| `purchase_below_threshold.xml` | Director, one purchase worth $9,000: a valid purchase that stays below the threshold |
| `grant_and_tax_withholding.xml` | Officer, a stock award (code A) and shares withheld for tax (code F); no purchase at all |
| `option_exercise_same_day_sale.xml` | Officer, option exercise (code M in both tables, one derivative-table row) and a same-day sale (code S) |
| `sale_10b5_1_box.xml` | CEO, two sales with the Rule 10b5-1 box checked; flags written as `true` / `false`; schema X0609 |
| `purchase_10b5_1_box.xml` | Director, a purchase over the threshold with the Rule 10b5-1 box checked |
| `purchase_private_placement_footnote.xml` | Director, a code-P row whose footnote says the shares were acquired in a private placement |
| `purchase_underwritten_offering_footnote.xml` | CEO, a code-P row whose footnote says the units were bought in the issuer's underwritten public offering |
| `purchase_footnote_negates_10b5_1.xml` | CFO, a purchase whose footnote says it was NOT made under a Rule 10b5-1 plan (must be kept, with a caution flag) |
| `gift.xml` | Director, a gift (code G) |
| `holdings_only.xml` | Holdings only: two non-derivative holdings and one derivative holding, no transaction rows |
| `amendment_repeats_purchase.xml` | Form 4/A repeating the purchase of `ceo_single_purchase.xml` and correcting only the amount owned afterwards |
| `amendment_adds_purchase.xml` | Form 4/A repeating that purchase and adding a new one made the next day |
| `joint_filers_entities.xml` | Three joint filers that are all entities (a fund, its general partner, its manager), each a ten percent owner |
| `director_indirect_trust.xml` | Director buying indirectly through a family trust, with a separate direct holding line |
| `code_p_disposed.xml` | A code-P row reported as disposed (D) instead of acquired |
| `old_schema_no_aff10b5.xml` | Schema X0306 document from 2019: no `aff10b5One`, no `notSubjectToSection16`, no footnotes or remarks elements |
| `purchase_footnote_only_price.xml` | A purchase whose price cell holds only a footnote reference (no number) |
| `ticker_none.xml` | Issuer whose trading symbol is the placeholder `NONE`; the CEO's first shares (nothing held before) |
| `officer_title_see_remarks.xml` | Officer whose title says "See Remarks", with the real title (Chief Financial Officer and Treasurer) in the remarks |
| `mixed_grant_and_purchase.xml` | One filing with a stock award (code A) and an open-market purchase (code P) |
