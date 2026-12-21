# Crypto Arbitrage Bot

A Streamlit dashboard for spotting spot-market price differences across cryptocurrency exchanges using CCXT public market data.

## Features
- Compare common spot pairs across Binance, Kraken, Coinbase, OKX, KuCoin, Bybit, Bitget and Crypto.com Exchange (up to 100 pairs per scan; high values warn that scans get slower).
- Walks the real order book for your trade size (buy and sell VWAP), not last-trade prices.
- **Fee profiles:** per-exchange editable maker and taker fees with Entry / Discounted / Custom presets. Preset values are plausible estimates to verify against your own account tiers — not verified real rates. Scans use taker fees by default; an optional maker-assumption toggle uses maker fees, with a warning that maker fills aren't guaranteed.
- **Pre-funded mode:** if you already hold balances on both exchanges, both legs can execute simultaneously with no transfer wait. With pre-funded mode on, the estimated transfer cost is excluded from route profit and shown separately as an estimated rebalancing cost (including profit after rebalancing). Capital is tied up split across both exchanges. With it off, the transfer estimate is subtracted from every route's profit as before.
- **Minimum depth-cover filter:** a route only counts as a price gap (or Telegram alert) if visible order-book depth on both legs is at least X× your trade size (default 1×). Routes below the filter still appear as near-misses.
- **Withdrawal/network info:** on demand (button, top 5 routes), loads public CCXT currency data — withdrawal fee, minimum, active/withdrawal status and networks — for the buy exchange. Fetched lazily and cached, never during a scan; exchanges that don't publish it show "unavailable". No API keys needed.
- Shows profitable gaps separately from near-misses, so an empty result still tells you how close the market is.
- Profit in GBP and USD with the FX source labelled; per-exchange fetch status, pairs scanned and book-depth cover shown for transparency.
- **Scan history & stats:** each completed scan (manual or auto-refresh) is recorded once in session state with timestamp, settings summary, routes evaluated, profitable count and best route/profit. Includes stats (share of scans with a profitable gap, best/average best-route profit, most frequent pair/exchange combo) and a CSV download. History is **not permanent** — Streamlit Cloud session storage is lost when the session/app restarts; download the CSV to keep it.
- Parallel order-book fetching, working auto-refresh (1/2/5 minutes), CSV export, and opt-in Telegram digest alerts for manual scans only (auto-refresh never sends Telegram). Alerts only include routes clearing your threshold after all applicable costs (respecting pre-funded mode) and the depth filter, with exact buy/sell amounts, exchanges, pair, and estimated profit in £ and %. Tokens via Streamlit Secrets, never in code.
- No exchange API keys required for public market data. Read-only: does not place trades or move funds.

## Code layout
- `app.py` — Streamlit UI, CCXT fetching, Telegram sending.
- `arbitrage_logic.py` — pure, unit-testable maths/formatting (fee profiles, pre-funded vs transfer profit, depth filter, alert eligibility/message, history stats, withdrawal-info parsing). No network or Streamlit calls.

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

Streamlit Community Cloud redeploys automatically when `main` changes. `arbitrage_logic.py` must be deployed alongside `app.py` (it is, as part of the repo).

## Important limitations
Displayed opportunities are estimates, not guaranteed profits. Fee presets are unverified estimates — replace them with your own account rates, and remember maker-mode profits assume limit orders fill, which isn't guaranteed. The scanner excludes withdrawal/deposit/network/transfer costs beyond any estimate you enter (public withdrawal info, where available, may be stale or differ for your account), transfer time, taxes, account-specific fee discounts and limits, latency, partial fills and market impact beyond the fetched order-book depth. In pre-funded mode, capital sits split across exchanges and rebalancing later will cost extra. Scan history lives only in the current Streamlit session and is not stored permanently. A gap can close before funds arrive. Verify exchange availability and fees for your jurisdiction and account. This app is a monitoring tool, not an automated trading bot.
