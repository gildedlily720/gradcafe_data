# FORM 4 WATCH bot fixtures

Every file in this folder is SYNTHETIC: written by hand for `tests/test_form4_bot.py`, in the shape of
the SEC ownership XML, like the files in `../form4/` (see the manifest there). None is a real SEC filing
and none was downloaded. The issuer is the invented Example Robotics Inc of `../form4/`; the person,
the CIK (in the 0000999xxx range), the prices and the dates are invented. Each file says so in a comment
right after the XML declaration.

The bot tests do not use canned feed pages or submission files: `tests/sec_helpers.py` builds the Atom
feed pages, the complete submission text files, the submissions-API documents and the EFTS pages from
these ownership documents and the ones in `../form4/`.

| File | Case it covers |
| --- | --- |
| `director_cobuy.xml` | A director of Example Robotics Inc (EXRB) buying 2,000 shares at $25.40 ($50,800) on 2026-12-08: a valid open-market purchase under the $250,000 threshold that, with the CEO's purchase in `../form4/ceo_single_purchase.xml`, makes a cluster of two insiders |
