# Weather market paper bot

Paper-trades backtested rules on Polymarket.com, Kalshi and Polymarket US daily temperature markets
(H1 highs 65-80c; L1 lows 50-80c; L2 "low already set" 50-90c). **It never places a trade**:
it only reads public prices and weather reports and records what it would have bought.

- Runs every 5 minutes on GitHub Actions (`.github/workflows/paper.yml`).
- Dashboard: GitHub Pages from the `docs` folder (`docs/index.html`, rebuilt on every run).
- Data: `data/paper_entries.csv` (signals), `data/paper_fills.csv` (paper buys), `data/paper_results.csv` (settlements).
