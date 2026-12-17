# Arbitrage Tracking

A Streamlit dashboard for monitoring spot-market price differences across cryptocurrency exchanges using CCXT public market data.

## Features
- Compare common spot pairs across multiple exchanges.
- Estimate buy and sell VWAP from visible order-book depth.
- Deduct configurable taker fees to estimate net spread.
- Export scan results to CSV.
- No exchange API keys required for public market data.
- Read-only: does not place trades or move funds.

## Run locally
```bash
python -m venv .venv
# Windows: .venv\\Scripts\\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
streamlit run app.py
```

## Deploy
Deploy this repository from Streamlit Community Cloud with:
- Branch: `main`
- Main file path: `app.py`

## Important limitations
Displayed opportunities are estimates, not guaranteed profits. The scanner excludes withdrawal/deposit/network/transfer costs, taxes, account-specific fee discounts, latency, partial fills and market impact beyond the fetched order-book depth. Verify exchange availability and fees for your jurisdiction and account. This app is a monitoring tool, not an automated trading bot.
