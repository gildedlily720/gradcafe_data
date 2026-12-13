# Price fixtures

| File | Source | Captured |
|---|---|---|
| `yahoo_chart_AAPL.json` | `GET https://query1.finance.yahoo.com/v8/finance/chart/AAPL?period1=1796083200&period2=1797206400&interval=1d` (200). Trimmed to the fields the parser reads: selected `meta` keys, `timestamp`, `indicators.quote[0].close`. Values unchanged. | 2026-12-13 |
| `yahoo_chart_unknown.json` | `GET .../chart/NOSUCHTICKERXYZ?range=5d&interval=1d` (404), body unchanged. | 2026-12-13 |
