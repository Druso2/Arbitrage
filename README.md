# Arbitrage Hunt

A Streamlit dashboard for spotting spot-market price differences across cryptocurrency exchanges using CCXT public market data.

## Features
- Compare common spot pairs across Binance, Kraken, Coinbase, OKX, KuCoin, Bybit, Bitget and Crypto.com Exchange.
- Walks the real order book for your trade size (buy and sell VWAP), not last-trade prices.
- Deducts configurable taker fees on both legs, plus an optional estimated transfer/withdrawal cost per trade.
- Shows profitable gaps separately from near-misses, so an empty result still tells you how close the market is.
- Profit in GBP and USD with the FX source labelled; per-exchange fetch status, pairs scanned and book-depth cover shown for transparency.
- Parallel order-book fetching, working auto-refresh (1/2/5 minutes), CSV export, and opt-in Telegram digest alerts for manual scans (tokens via Streamlit Secrets, never in code).
- No exchange API keys required for public market data. Read-only: does not place trades or move funds.

## Run locally
```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
streamlit run app.py
```

## Deploy
Deploy this repository from Streamlit Community Cloud with:
- Branch: `main`
- Main file path: `app.py`

Streamlit Community Cloud redeploys automatically when `main` changes.

## Important limitations
Displayed opportunities are estimates, not guaranteed profits. Fee defaults are unverified entry-level estimates — replace them with your own account rates. The scanner excludes withdrawal/deposit/network/transfer costs beyond any estimate you enter, transfer time, taxes, account-specific fee discounts and limits, latency, partial fills and market impact beyond the fetched order-book depth. A gap can close before funds arrive. Verify exchange availability and fees for your jurisdiction and account. This app is a monitoring tool, not an automated trading bot.
