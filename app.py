"""Crypto Arbitrage Bot — cross-exchange spot price-gap scanner.

Reads public order books via CCXT (no API keys), walks the book for the
chosen trade size, and subtracts configured trading fees on both legs.
Estimates only: withdrawal/transfer/network costs, transfer time, account
limits and slippage beyond the fetched depth are not included unless the
user enters an estimated transfer cost. In pre-funded mode that cost is
reported separately as estimated rebalancing cost instead of reducing
route profit. Pure maths/formatting lives in arbitrage_logic.py.
"""

import html
import json
import math
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

import ccxt
import pandas as pd
import streamlit as st

from arbitrage_logic import (
    FEE_PROFILE_NAMES,
    build_telegram_message,
    effective_fees,
    fee_profile,
    format_money,
    format_pct,
    history_stats,
    is_eligible_gap,
    is_profitable,
    make_history_entry,
    parse_currency_info,
    passes_depth_filter,
    profit_colour,
    profit_sign,
    profit_style,
    route_profit,
    summarise_currency_info,
)

EXCHANGES = {
    "Binance": "binance",
    "Kraken": "kraken",
    "Coinbase": "coinbaseexchange",
    "OKX": "okx",
    "KuCoin": "kucoin",
    "Bybit": "bybit",
    "Bitget": "bitget",
    "Crypto.com Exchange": "cryptocom",
    "MEXC": "mexc",
    "Gate.io": "gateio",
}
EXCHANGE_LABELS = {v: k for k, v in EXCHANGES.items()}
QUOTES = ["USDT", "USDC", "USD", "GBP", "EUR"]
# Fee presets (Entry / Discounted / Custom, maker + taker) live in
# arbitrage_logic.FEE_PROFILES_PERCENT. They are labelled estimates only,
# never verified account tiers.

FALLBACK_FX_TO_USD = {"USD": 1.0, "USDT": 1.0, "USDC": 1.0, "GBP": 1.27, "EUR": 1.08}


# ---------------------------------------------------------------------- FX
@st.cache_data(ttl=300, show_spinner=False)
def get_fx_to_usd():
    """Return ({ccy: USD value of 1 unit}, source label).

    Frankfurter reference rates, base GBP: GBP->USD and GBP->EUR.
    1 GBP = gbp_usd USD; 1 EUR = gbp_usd / gbp_eur USD.
    """
    rates = dict(FALLBACK_FX_TO_USD)
    source = "fallback estimate (FX service unreachable)"
    try:
        url = "https://api.frankfurter.dev/v2/rates?base=GBP&quotes=USD,EUR"
        with urllib.request.urlopen(url, timeout=5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        rows = payload if isinstance(payload, list) else [payload]
        gbp_usd = gbp_eur = None
        for row in rows:
            if not isinstance(row, dict):
                continue
            quote = str(row.get("quote", "")).upper()
            try:
                rate = float(row.get("rate"))
            except (TypeError, ValueError):
                continue
            # Only finite, positive reference rates are usable; anything
            # else keeps the labelled fallback instead of inverting or
            # zeroing every conversion.
            if not math.isfinite(rate) or rate <= 0:
                continue
            if quote == "USD":
                gbp_usd = rate
            elif quote == "EUR":
                gbp_eur = rate
        if gbp_usd:
            rates["GBP"] = gbp_usd
            if gbp_eur:
                rates["EUR"] = gbp_usd / gbp_eur
            source = f"Frankfurter reference rates (GBP/USD {gbp_usd:.4f})"
    except Exception:
        pass
    return rates, source


def _finite_number(value, default=0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _usable_rate(rates, ccy) -> float:
    """USD value of 1 unit of ccy; 1.0 when missing/invalid (never 0)."""
    try:
        rate = float((rates or {}).get(ccy, 1.0))
    except (TypeError, ValueError, AttributeError):
        return 1.0
    return rate if math.isfinite(rate) and rate > 0 else 1.0


def convert(amount, from_ccy, to_ccy, rates) -> float:
    # rates[ccy] = USD value of 1 unit, so GBP->USD multiplies by the
    # GBP rate (~1.27) and USD->GBP divides by it.
    try:
        value = float(amount)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(value):
        return 0.0
    f = str(from_ccy or "USD").upper()
    t = str(to_ccy or "GBP").upper()
    if f == t:
        return value
    return value * _usable_rate(rates, f) / _usable_rate(rates, t)


# ------------------------------------------------------------------ telegram
def send_telegram_message(message):
    """Send a Telegram message only when explicitly requested by the user."""
    try:
        token = st.secrets["TELEGRAM_BOT_TOKEN"]
        chat_id = st.secrets["TELEGRAM_CHAT_ID"]
        if not token or not chat_id:
            raise KeyError("empty Telegram secret")
    except Exception:
        st.error(
            "Telegram is not configured. Add TELEGRAM_BOT_TOKEN and "
            "TELEGRAM_CHAT_ID in Streamlit Secrets."
        )
        return False
    payload = json.dumps({"chat_id": chat_id, "text": message}).encode("utf-8")
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            result = json.loads(response.read().decode("utf-8"))
        return result.get("ok") is True
    except Exception as exc:
        st.error(f"Telegram message failed ({type(exc).__name__}).")
        return False


def send_telegram_opportunity_alerts(rows, threshold_pct, min_depth_cover=0.0,
                                     pre_funded=False):
    """Send one digest for qualifying rows in the current MANUAL scan only.

    A row qualifies only if it is profitable after all applicable costs
    (pre-funded mode already excludes transfer cost from its profit),
    clears the threshold, and passes the depth-cover filter.
    Auto-refresh never calls this.
    """
    message, qualifying = build_telegram_message(
        rows, threshold_pct, min_depth_cover, pre_funded=pre_funded)
    if not qualifying:
        return 0
    # None = qualifying routes existed but sending failed (error already
    # shown); the caller must not report that as "none met the threshold".
    return 1 if send_telegram_message(message) else None


# ----------------------------------------------------------------- exchanges
@st.cache_resource
def get_exchange(exchange_id: str):
    exchange_class = getattr(ccxt, exchange_id)
    return exchange_class({"enableRateLimit": True, "timeout": 10000})


@st.cache_data(ttl=300, show_spinner=False)
def load_markets(exchange_id: str):
    """Spot symbols for the supported quote currencies (cached 5 minutes)."""
    markets = get_exchange(exchange_id).load_markets()
    return [
        symbol
        for symbol, market in (markets or {}).items()
        if isinstance(market, dict)
        and isinstance(symbol, str) and "/" in symbol
        and market.get("spot")
        and market.get("active", True)
        and market.get("quote") in QUOTES
        and market.get("base")
    ]


@st.cache_data(ttl=3600, show_spinner=False)
def fetch_currency_info(exchange_id: str, code: str):
    """Public CCXT currency data (withdrawal fee/minimum/active/networks).

    Called lazily, only when the user asks for withdrawal info on the
    displayed top routes — never during a scan, so scans stay fast.
    No API keys. Returns a summary string, or "unavailable" on any
    failure (unsupported endpoint, geo-block, network error, ...).
    """
    try:
        exchange = get_exchange(exchange_id)
        currencies = None
        if isinstance(exchange.has, dict) and exchange.has.get("fetchCurrencies"):
            currencies = exchange.fetch_currencies()
        if not currencies:
            exchange.load_markets()
            currencies = getattr(exchange, "currencies", None)
        info = parse_currency_info(currencies, code)
        return summarise_currency_info(info)
    except Exception:
        return "unavailable"


def _valid_book(book) -> bool:
    return bool(isinstance(book, dict) and book.get("asks") and book.get("bids"))


def fetch_exchange_books(exchange_id: str, symbols: list[str], workers: int = 4):
    """Fetch one exchange's order books.

    Uses the exchange's batch endpoint when CCXT reports support, otherwise
    a small thread pool. Returns (books, status dict, error strings).
    """
    label = EXCHANGE_LABELS.get(exchange_id, exchange_id)
    started = time.time()
    books, errors = {}, []
    exchange = get_exchange(exchange_id)
    remaining = list(symbols)

    if isinstance(exchange.has, dict) and exchange.has.get("fetchOrderBooks"):
        try:
            for i in range(0, len(remaining), 20):
                chunk = remaining[i : i + 20]
                fetched = exchange.fetch_order_books(chunk, limit=20)
                for symbol, book in (fetched or {}).items():
                    if _valid_book(book):
                        books[symbol] = book
            remaining = [s for s in symbols if s not in books]
        except Exception:
            remaining = [s for s in symbols if s not in books]

    if remaining:
        def fetch_one(symbol):
            return symbol, exchange.fetch_order_book(symbol, limit=20)

        with ThreadPoolExecutor(max_workers=max(1, min(workers, len(remaining)))) as pool:
            futures = {pool.submit(fetch_one, s): s for s in remaining}
            for future in as_completed(futures):
                symbol = futures[future]
                try:
                    _, book = future.result()
                    if _valid_book(book):
                        books[symbol] = book
                except Exception as exc:
                    errors.append(f"{label} {symbol}: {type(exc).__name__}: {exc}")

    status = {
        "Exchange": label,
        "Pairs requested": len(symbols),
        "Books fetched": len(books),
        "Failed": len(symbols) - len(books),
        "Seconds": round(time.time() - started, 1),
    }
    return books, status, errors


# ---------------------------------------------------------------- order book
def _levels(book_side):
    for level in book_side or []:
        if not isinstance(level, (list, tuple)) or len(level) < 2:
            continue
        try:
            price, amount = float(level[0]), float(level[1])
        except (TypeError, ValueError):
            continue
        if math.isfinite(price) and math.isfinite(amount) and price > 0 and amount > 0:
            yield price, amount


def buy_vwap(asks, quote_budget: float):
    """Walk asks spending quote_budget. Returns (base, spent, depth_quote)."""
    try:
        budget = float(quote_budget)
    except (TypeError, ValueError):
        budget = 0.0
    remaining = budget if math.isfinite(budget) and budget > 0 else 0.0
    base_bought, spent, depth = 0.0, 0.0, 0.0
    for price, amount in _levels(asks):
        depth += price * amount
        if remaining > 1e-10:
            take = min(amount, remaining / price)
            base_bought += take
            spent += take * price
            remaining -= take * price
    if remaining > 1e-8:
        return 0.0, 0.0, depth
    return base_bought, spent, depth


def sell_vwap(bids, base_amount: float):
    """Walk bids selling base_amount. Returns (quote_received, depth_quote)."""
    try:
        amount = float(base_amount)
    except (TypeError, ValueError):
        amount = 0.0
    remaining = amount if math.isfinite(amount) and amount > 0 else 0.0
    received, depth = 0.0, 0.0
    for price, amount in _levels(bids):
        depth += price * amount
        if remaining > 1e-10:
            take = min(amount, remaining)
            received += take * price
            remaining -= take
    if remaining > 1e-8:
        return 0.0, depth
    return received, depth


def evaluate_route(symbol, buy_id, buy_book, sell_id, sell_book,
                   trade_size, fees, transfer_cost_quote, pre_funded=False):
    bought, spent, buy_depth = buy_vwap(
        buy_book.get("asks") if isinstance(buy_book, dict) else None, trade_size)
    if bought <= 0:
        return None
    gross_received, sell_depth = sell_vwap(
        sell_book.get("bids") if isinstance(sell_book, dict) else None, bought)
    if gross_received <= 0:
        return None

    def fee_fraction(eid):
        try:
            pct = float((fees or {}).get(eid, 0.1))
        except (TypeError, ValueError, AttributeError):
            pct = 0.1
        if not math.isfinite(pct):
            pct = 0.1
        return min(100.0, max(0.0, pct)) / 100

    buy_fee = fee_fraction(buy_id)
    sell_fee = fee_fraction(sell_id)
    net_cost = spent * (1 + buy_fee)
    net_proceeds = gross_received * (1 - sell_fee)
    # Pre-funded: transfer cost excluded from profit, reported separately
    # as estimated rebalancing cost. Otherwise subtracted as before.
    profit, rebalancing = route_profit(net_proceeds, net_cost,
                                       transfer_cost_quote, pre_funded)
    net_pct = (profit / net_cost) * 100 if net_cost else 0.0
    if not math.isfinite(net_pct):
        net_pct = 0.0
    # Keep the exact cover for the depth filter: rounding here (e.g.
    # 2.46x -> 2.5x) would let routes pass a filter they do not meet.
    # Display rounding happens in the table column format instead.
    try:
        size = float(trade_size)
    except (TypeError, ValueError):
        size = 0.0
    depth_cover = (min(buy_depth, sell_depth) / size
                   if math.isfinite(size) and size > 0 else 0.0)
    if not math.isfinite(depth_cover):
        depth_cover = 0.0
    return {
        "Pair": symbol,
        "Quote": symbol.split("/")[-1].split(":")[0],
        "Buy on": EXCHANGE_LABELS.get(buy_id, buy_id),
        "Sell on": EXCHANGE_LABELS.get(sell_id, sell_id),
        "Avg. buy price": spent / bought,
        "Avg. sell price": gross_received / bought,
        "Size (base)": bought,
        "Buy fee (quote)": spent * buy_fee,
        "Sell fee (quote)": gross_received * sell_fee,
        "Transfer fee (quote)": 0.0 if pre_funded else max(0.0, transfer_cost_quote or 0.0),
        "Total cost (with fees)": net_cost,
        "Money back (after fees)": net_proceeds,
        "Est. profit": profit,
        "Profit after fees (%)": net_pct,
        "Depth cover (× trade)": depth_cover,
        "Rebalancing cost est. (quote)": rebalancing,
        "Profit after rebalancing (quote)": profit - rebalancing,
    }


def scan(exchange_names, quote_assets, trade_size, fees, max_pairs,
         transfer_cost_gbp=0.0, pre_funded=False):
    """Scan all routes. Returns dict with every evaluated route (sorted by
    profit %), per-exchange status, errors and the pairs scanned. Filtering
    to profitable gaps happens in the UI so near-misses are always visible.
    """
    ids = []
    for name in exchange_names or []:
        eid = EXCHANGES.get(name)
        if eid and eid not in ids:
            ids.append(eid)
    rates, fx_source = get_fx_to_usd()
    if len(ids) < 2:
        return {"rows": [],
                "errors": ["At least two exchanges must be selected."],
                "statuses": [], "symbols": [], "fx_source": fx_source}
    try:
        trade_size = float(trade_size)
    except (TypeError, ValueError):
        trade_size = 0.0
    if not math.isfinite(trade_size) or trade_size <= 0:
        return {"rows": [], "errors": ["Trade size must be a positive amount."],
                "statuses": [], "symbols": [], "fx_source": fx_source}
    try:
        max_pairs = max(0, int(max_pairs))
    except (TypeError, ValueError):
        max_pairs = 0
    quote_assets = set(quote_assets or [])
    market_sets, errors, statuses = {}, [], []

    with ThreadPoolExecutor(max_workers=min(8, len(ids))) as pool:
        futures = {pool.submit(load_markets, eid): eid for eid in ids}
        for future in as_completed(futures):
            eid = futures[future]
            try:
                market_sets[eid] = set(future.result())
            except Exception as exc:
                label = EXCHANGE_LABELS.get(eid, eid)
                errors.append(f"{label} markets: {type(exc).__name__}: {exc}")
                statuses.append({"Exchange": label, "Pairs requested": 0,
                                 "Books fetched": 0, "Failed": 0, "Seconds": 0.0})

    if len(market_sets) < 2:
        return {"rows": [], "errors": errors + ["At least two exchanges must load successfully."],
                "statuses": statuses, "symbols": [], "fx_source": fx_source}

    counts = {}
    for listed in market_sets.values():
        for symbol in listed:
            counts[symbol] = counts.get(symbol, 0) + 1
    common = {
        s for s, count in counts.items()
        if count >= 2 and s.split("/")[-1].split(":")[0] in quote_assets
    }
    # Most-traded first: curated liquidity order (Dec 2026), then A-Z.
    _order = ["BTC","ETH","SOL","XRP","BNB","DOGE","ADA","TRX","LINK","AVAX",
              "XLM","SUI","HBAR","LTC","DOT","BCH","NEAR","UNI","PEPE","SHIB",
              "APT","ICP","ETC","ARB","OP","INJ","FIL","ATOM","VET","WLD",
              "AAVE","ENA","TAO","FET","SEI","TIA","ONDO","JUP","PYTH","RENDER",
              "GRT","ALGO","SAND","MANA","AXS","THETA","XTZ","EOS","IOTA","NEO",
              "USDC","USDT","DAI","WBTC","STETH"]
    priority = {base: i for i, base in enumerate(_order)}
    symbols = sorted(
        common, key=lambda s: (priority.get(s.split("/")[0].upper(), 999), s)
    )[:max_pairs]
    if not symbols:
        return {"rows": [], "errors": errors + ["No common spot markets for the selected quotes."],
                "statuses": statuses, "symbols": [], "fx_source": fx_source}

    jobs = {eid: [s for s in symbols if s in listed]
            for eid, listed in market_sets.items()}
    inner_workers = 4 if len(jobs) <= 3 else 2
    books = {}
    progress = st.progress(0, text="Fetching live order books…")
    done = 0
    with ThreadPoolExecutor(max_workers=min(8, len(jobs))) as pool:
        futures = {
            pool.submit(fetch_exchange_books, eid, syms, inner_workers): eid
            for eid, syms in jobs.items()
        }
        for future in as_completed(futures):
            done += 1
            eid = futures[future]
            try:
                exchange_books, status, exchange_errors = future.result()
                for symbol, book in exchange_books.items():
                    books[(eid, symbol)] = book
                statuses.append(status)
                errors.extend(exchange_errors[:10])
                if len(exchange_errors) > 10:
                    errors.append(
                        f"{EXCHANGE_LABELS.get(eid, eid)}: "
                        f"{len(exchange_errors) - 10} further errors omitted."
                    )
            except Exception as exc:
                errors.append(f"{EXCHANGE_LABELS.get(eid, eid)} order books: {exc}")
            progress.progress(done / max(1, len(futures)),
                              text=f"Completed {done:,} of {len(futures):,} exchanges")
    progress.empty()

    rows = []
    for symbol in symbols:
        quote = symbol.split("/")[-1].split(":")[0]
        transfer_quote = convert(transfer_cost_gbp, "GBP", quote, rates)
        available = [(eid, books[(eid, symbol)])
                     for eid in market_sets if (eid, symbol) in books]
        for buy_id, buy_book in available:
            for sell_id, sell_book in available:
                if buy_id == sell_id:
                    continue
                row = evaluate_route(symbol, buy_id, buy_book, sell_id, sell_book,
                                     trade_size, fees, transfer_quote,
                                     pre_funded=pre_funded)
                if row:
                    row["Profit (GBP)"] = round(convert(row["Est. profit"], quote, "GBP", rates), 2)
                    row["Profit (USD)"] = round(convert(row["Est. profit"], quote, "USD", rates), 2)
                    row["Rebalancing cost est. (GBP)"] = round(
                        convert(row["Rebalancing cost est. (quote)"], quote, "GBP", rates), 2)
                    row["Profit after rebalancing (GBP)"] = round(
                        convert(row["Profit after rebalancing (quote)"], quote, "GBP", rates), 2)
                    rows.append(row)

    rows.sort(key=lambda r: r["Profit after fees (%)"], reverse=True)
    statuses.sort(key=lambda s: s["Exchange"])
    return {"rows": rows, "errors": errors, "statuses": statuses,
            "symbols": symbols, "fx_source": fx_source}


# ------------------------------------------------------------------------ UI
st.set_page_config(page_title="Crypto Arbitrage Bot", page_icon="📊", layout="wide",
                   initial_sidebar_state="expanded")
st.markdown(
    """
    <style>
      .block-container { padding: 2.6rem 1rem 3rem; max-width: 1200px; }
      [data-testid="stSidebar"] { border-right: 1px solid rgba(148,163,184,.18); min-width:260px; max-width:88vw; }
      .app-header { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:flex-start;
        gap:1rem; padding-bottom:1rem; border-bottom:1px solid rgba(148,163,184,.18);
        margin-bottom:1.15rem; }
      .app-eyebrow { font-size:.72rem; letter-spacing:.14em; text-transform:uppercase; color:#475569; font-weight:650; }
      .app-title { font-size:clamp(1.45rem,5vw,1.9rem); overflow-wrap:anywhere; font-weight:750; letter-spacing:-.03em; margin:0; line-height:1.15; }
      .app-subtitle { margin:.3rem 0 0; font-size:.92rem; color:#334155; max-width:44rem; }
      .status-pill { white-space:normal; overflow-wrap:anywhere; margin-top:.35rem; padding:.35rem .75rem;
        border-radius:999px; font-size:.78rem; font-weight:600;
        border:1px solid rgba(21,128,61,.45); background:rgba(34,197,94,.14); color:#166534; }
      .spotlight-card { padding:1rem 1.25rem; border-radius:14px; margin:.5rem 0 1.15rem; }
      .spotlight-good { border:1px solid rgba(34,197,94,.35);
        background:linear-gradient(90deg, rgba(34,197,94,.12), rgba(148,163,184,.05)); }
      .spotlight-bad { border:1px solid rgba(239,68,68,.35);
        background:linear-gradient(90deg, rgba(239,68,68,.10), rgba(148,163,184,.05)); }
      .spotlight-neutral { border:1px solid rgba(100,116,139,.35);
        background:linear-gradient(90deg, rgba(100,116,139,.10), rgba(148,163,184,.05)); }
      .profit-pos { color:#14532d; background:#dcfce7; font-weight:700;
        border-radius:6px; padding:.05rem .4rem; }
      .profit-neg { color:#7f1d1d; background:#fee2e2; font-weight:700;
        border-radius:6px; padding:.05rem .4rem; }
      .profit-neutral { color:#334155; background:#f1f5f9; font-weight:700;
        border-radius:6px; padding:.05rem .4rem; }
      .metric-card { background:#ffffff; border:1px solid rgba(148,163,184,.18);
        padding:.95rem 1.1rem; border-radius:14px; }
      .metric-label { font-size:.82rem; color:#475569; overflow-wrap:anywhere; }
      .metric-value { font-size:clamp(1.05rem,3.5vw,1.6rem); font-weight:650;
        overflow-wrap:anywhere; margin-top:.15rem; }
      .spotlight-label { font-size:.75rem; text-transform:uppercase; letter-spacing:.06em;
        color:#475569; font-weight:650; margin-bottom:.25rem; }
      .spotlight-main { font-size:clamp(1rem,3.5vw,1.15rem); font-weight:700; overflow-wrap:anywhere; }
      [data-testid="stMetric"] { background:#ffffff;
        border:1px solid rgba(148,163,184,.18); padding:.95rem 1.1rem; border-radius:14px; }
      div.stButton > button[kind="primary"] { min-height:2.9rem; border-radius:10px; font-weight:650; }
      /* Fit the screen: columns wrap instead of squeezing/sliding */
      [data-testid="stHorizontalBlock"] { flex-wrap:wrap; }
      [data-testid="stColumn"] { flex:1 1 150px; min-width:140px; }
      [data-testid="stMetricValue"] { font-size:clamp(1.05rem,3.5vw,1.6rem); overflow-wrap:anywhere; }
      [data-testid="stMetricLabel"] { overflow-wrap:anywhere; }
      [data-testid="stDataFrame"], [data-testid="stDataFrame"] > div { max-width:100%; }
      [data-baseweb="tab-list"] { flex-wrap:wrap; }
      @media (max-width:640px) {
        .block-container { padding-left:.65rem; padding-right:.65rem; }
        [data-testid="stColumn"] { flex-basis:42%; }
        [data-testid="stMetric"] { padding:.7rem .8rem; }
      }
    </style>
    <div class="app-header">
      <div>
        <div class="app-eyebrow">Crypto · Cross-exchange</div>
        <h1 class="app-title">Crypto Arbitrage Bot</h1>
        <p class="app-subtitle">Spot coins priced cheaper on one exchange than another.
        We walk the real order book for your trade size and subtract trading fees,
        so the profit shown is closer to what you'd actually keep.</p>
      </div>
      <div class="status-pill">View-only · No API keys</div>
    </div>
    """,
    unsafe_allow_html=True,
)

with st.sidebar:
    st.header("Scan setup")
    selected = st.multiselect("Exchanges", list(EXCHANGES),
                              default=["Kraken", "Coinbase", "Crypto.com Exchange"])
    quotes = st.multiselect("Pay with / priced in", QUOTES, default=["USDT", "USD", "GBP"])
    max_pairs = st.slider("Market pairs to check (most traded first)",
                          min_value=10, max_value=100, value=50, step=5,
                          help="A pair is one coin in one quote currency, e.g. BTC/USD and BTC/USDT count separately.")
    if max_pairs > 60:
        st.warning("Checking more than 60 pairs can be slow — many more order "
                   "books to fetch, and smaller coins often have thin books.")
    trade_size = st.number_input("Amount to spend per route (pair's quote currency)",
                                 min_value=10.0, max_value=100000.0, value=500.0, step=50.0)
    min_net = st.number_input("Only show profit at least (%)", min_value=0.0,
                              max_value=20.0, value=0.20, step=0.05,
                              help="Routes below this still appear as near-misses so you can see how close the market is.")
    min_depth_cover = st.number_input(
        "Minimum depth cover (× trade size, both legs)", min_value=0.0,
        max_value=20.0, value=1.0, step=0.5,
        help="A route only counts as a price gap (or Telegram alert) if the "
             "visible order-book depth on BOTH legs is at least this many "
             "times your trade size. 1× means the book can just fill you; "
             "higher is safer against the book moving. Routes below this "
             "still show as near-misses.")
    pre_funded = st.toggle(
        "Pre-funded mode (balances already on both exchanges)", value=False,
        help="ON: both legs execute at the same time from money/coins you "
             "already hold on each exchange — no transfer wait. The "
             "transfer cost below is NOT subtracted from route profit; it "
             "is shown separately as an estimated rebalancing cost for "
             "later. Capital is tied up on both exchanges. OFF: the "
             "transfer cost is subtracted from every route's profit.")
    if pre_funded:
        st.caption("Pre-funded: buy and sell happen simultaneously from "
                   "pre-positioned balances, so there's no transfer delay — "
                   "but your capital sits split across both exchanges, and "
                   "you'll eventually pay to rebalance.")
    transfer_cost_gbp = st.number_input(
        "Estimated transfer/withdrawal cost per trade (£)" if not pre_funded
        else "Estimated rebalancing cost per trade (£)",
        min_value=0.0, max_value=1000.0, value=1.00, step=0.50,
        # Stable key: the label changes with pre-funded mode, and without
        # a key Streamlit would treat it as a new widget and reset to 0.
        key="transfer_cost_gbp",
        help="Flat fee per withdrawal (not a %): typically ~£0.10-£4 depending "
             "on coin/network (Crypto.com BTC/ETH much more). Default £1. "
             "In normal mode it is subtracted from every "
             "route's profit; in pre-funded mode it is shown separately and "
             "not subtracted.")
    run_scan = st.button("Find price gaps", type="primary", width="stretch")

    fee_inputs = {}
    with st.expander("Trading fees (%) — maker & taker profiles"):
        fee_preset = st.selectbox(
            "Fee profile preset", FEE_PROFILE_NAMES,
            help="Entry / Discounted are plausible ESTIMATES for illustration, "
                 "not verified account tiers. Custom starts from Entry values "
                 "for you to overwrite. Always verify against the fee tier "
                 "shown in your own account before trusting a gap.")
        st.caption("Preset values are estimates to verify against your own "
                   "account tiers — not claimed real rates. Edit any value; "
                   "edits are kept per preset for this session.")
        use_maker = st.toggle(
            "Assume maker fees (limit orders)", value=False,
            help="OFF (default): taker fees, i.e. immediate fills. ON: maker "
                 "fees — but maker fills are NOT guaranteed: a limit order "
                 "may never fill, or fill after the gap has closed. Treat "
                 "maker-mode profits as optimistic.")
        if use_maker:
            st.warning("Maker assumption on: fills aren't guaranteed and the "
                       "gap may close while your limit order waits.")
        preset_values = fee_profile(fee_preset, [EXCHANGES[l] for l in selected])
        # Streamlit prunes widget state for inputs that stop rendering
        # (preset switched, exchange deselected), so keep edits in our
        # own session dict and restore them when the input reappears.
        fee_edits = st.session_state.setdefault("fee_edits", {})
        for label in selected:
            eid = EXCHANGES[label]
            c_maker, c_taker = st.columns(2)
            values = {}
            for kind, column in (("maker", c_maker), ("taker", c_taker)):
                widget_key = f"fee_{fee_preset}_{eid}_{kind}"
                edit_key = (fee_preset, eid, kind)
                default = fee_edits.get(edit_key, preset_values[eid][kind])
                values[kind] = column.number_input(
                    f"{label} {kind} %", min_value=0.0, max_value=2.0,
                    value=min(2.0, max(0.0, default)), step=0.01,
                    key=widget_key)
                fee_edits[edit_key] = values[kind]
            fee_inputs[eid] = values
    fees = effective_fees(fee_inputs, use_maker=use_maker)

    refresh_sec = st.selectbox(
        "Auto-refresh", [0, 60, 120, 300],
        format_func=lambda s: "Off" if s == 0 else f"Every {s // 60} min" if s < 120 else f"Every {s // 60} mins",
        help="Re-runs the last scan with the same settings. Telegram alerts are never sent by auto-refresh.")

    st.divider()
    st.subheader("Telegram alerts")
    telegram_enabled = st.checkbox(
        "Send Telegram alerts for this scan only", value=False,
        help="Sent only after you manually click Find price gaps — never by "
             "auto-refresh. Only routes clearing the threshold after all "
             "applicable costs AND the depth-cover filter are included.")
    telegram_threshold = st.number_input(
        "Alert when estimated profit is at least (%)", min_value=0.0, max_value=20.0,
        value=0.50, step=0.05, disabled=not telegram_enabled)
    test_telegram = st.button("Send test Telegram message",
                              disabled=not telegram_enabled, width="stretch")

with st.expander("What is and isn't included"):
    st.write(
        "**Included:** live public order-book pricing walked for your trade size, "
        "trading fees on both buy and sell legs (taker by default; maker only if "
        "you opt in — maker fills aren't guaranteed), any transfer cost you "
        "entered (or, in pre-funded mode, shown separately as estimated "
        "rebalancing cost), a minimum depth-cover filter, and profit converted "
        "to GBP/USD. Fee presets are standard (non-VIP) rates researched 21 Dec 2026 — verify against your account "
        "tiers, not verified rates.\n\n"
        "**Not included:** withdrawal/transfer/network fees beyond your estimate "
        "(public withdrawal info can be loaded for top routes, but exchanges "
        "may not publish it), time to move coins between exchanges, FX "
        "conversion fees, account limits, tax, and slippage beyond the order "
        "book shown. In pre-funded mode capital is tied up on both exchanges. "
        "Prices move fast — a gap can close before funds arrive. Estimates "
        "only, not guaranteed profit."
    )

if test_telegram:
    if send_telegram_message(
        "Crypto Arbitrage Bot test message. Alerts are sent only when you manually request them."
    ):
        st.success("Test Telegram message sent.")


def execute_scan(params, settings):
    """Run one scan and record it in session history exactly once.

    History is appended here — i.e. once per completed scan — never on a
    plain rerun, so auto-refresh ticks and widget interactions cannot
    double-count. (Each auto-refresh scan is a real new scan and does get
    its own entry.)
    """
    started = time.time()
    with st.spinner("Loading markets and checking order books…"):
        result = scan(**params)
    now = datetime.now(timezone.utc)
    st.session_state["scan_result"] = result
    st.session_state["scan_params"] = params
    st.session_state["scan_settings"] = settings
    st.session_state["scan_min_net"] = settings["min_net"]
    st.session_state["scan_min_depth"] = settings["min_depth_cover"]
    st.session_state["scan_pre_funded"] = settings["pre_funded"]
    st.session_state["scan_epoch"] = time.time()
    st.session_state["scan_time"] = now.strftime("%H:%M:%S UTC")
    st.session_state["scan_duration"] = time.time() - started
    st.session_state.pop("withdrawal_info", None)  # stale for a new scan
    scan_id = st.session_state.get("scan_counter", 0) + 1
    st.session_state["scan_counter"] = scan_id
    history = st.session_state.setdefault("scan_history", [])
    if not history or history[-1].get("Scan #") != scan_id:
        entry = make_history_entry(
            now.strftime("%Y-%m-%d %H:%M:%S"),
            settings["summary"], result["rows"],
            settings["min_net"], settings["min_depth_cover"])
        entry["Scan #"] = scan_id
        history.append(entry)
    return result


params_now = {
    "exchange_names": selected, "quote_assets": quotes, "trade_size": trade_size,
    "fees": fees, "max_pairs": max_pairs, "transfer_cost_gbp": transfer_cost_gbp,
    "pre_funded": pre_funded,
}
settings_now = {
    "min_net": min_net,
    "min_depth_cover": min_depth_cover,
    "pre_funded": pre_funded,
    "summary": (
        f"{', '.join(selected)} | quotes {', '.join(quotes)} | "
        f"{max_pairs} pairs | trade {trade_size:g} | min {min_net:g}% | "
        f"depth ≥{min_depth_cover:g}× | fees {fee_preset} "
        f"({'maker' if use_maker else 'taker'}) | "
        + (f"pre-funded, rebalancing est. £{transfer_cost_gbp:g}"
           if pre_funded else f"transfer est. £{transfer_cost_gbp:g}")
    ),
}

if len(selected) < 2:
    st.warning("Select at least two exchanges in **Scan setup**.")
elif run_scan:
    result = execute_scan(params_now, settings_now)
    if telegram_enabled:
        # Manual scans only — auto-refresh below never sends Telegram.
        sent = send_telegram_opportunity_alerts(
            result["rows"], telegram_threshold,
            min_depth_cover=min_depth_cover, pre_funded=pre_funded)
        if sent == 1:
            st.success("Sent 1 Telegram digest for this scan.")
        elif sent == 0:
            st.info("No profitable route met your Telegram alert threshold in this scan.")
        # sent is None: send failed and the error is already shown above.
elif (
    refresh_sec > 0
    and "scan_result" in st.session_state
    and time.time() - st.session_state.get("scan_epoch", 0) >= refresh_sec
):
    execute_scan(st.session_state["scan_params"],
                 st.session_state["scan_settings"])

# Tick in the background so auto-refresh can fire without user interaction.
if refresh_sec > 0 and "scan_result" in st.session_state:
    @st.fragment(run_every=refresh_sec)
    def _auto_refresh_tick():
        if time.time() - st.session_state.get("scan_epoch", 0) >= refresh_sec:
            st.rerun()

    _auto_refresh_tick()


PROFIT_COLUMNS = ["Profit (GBP)", "Profit (USD)", "Est. profit",
                  "Profit after fees (%)", "Profit after rebalancing (GBP)",
                  "Best profit (GBP)", "Best profit (%)"]


def styled_profit_frame(frame, columns):
    """Frame with profit cells coloured: green positive, red negative,
    muted zero. Signs stay in the number formats, so colour is a bonus
    signal, never the only one."""
    view = frame.reindex(columns=columns)
    profit_cols = [c for c in columns if c in PROFIT_COLUMNS]
    if not profit_cols or view.empty:
        return view
    try:
        return view.style.map(profit_style, subset=profit_cols)
    except Exception:
        return view  # colour is cosmetic; never break the table for it


def show_table(frame, columns):
    st.dataframe(
        styled_profit_frame(frame, columns),
        column_config={
            "Pair": st.column_config.TextColumn(width=95),
            "Route": st.column_config.TextColumn("Buy → Sell", width=180),
            "Buy on": st.column_config.TextColumn("Buy on", width=110),
            "Sell on": st.column_config.TextColumn("Sell on", width=110),
            "Avg. buy price": st.column_config.NumberColumn("Avg buy", format="%.8g", width=95),
            "Avg. sell price": st.column_config.NumberColumn("Avg sell", format="%.8g", width=95),
            "Profit (GBP)": st.column_config.NumberColumn("Profit (£)", format="%+£.2f", width=85),
            "Profit (USD)": st.column_config.NumberColumn("Profit ($)", format="%+$.2f", width=85),
            "Est. profit": st.column_config.NumberColumn("Est. profit", format="%+.4f", width=85),
            "Profit after fees (%)": st.column_config.NumberColumn("Profit %", format="%+.3f%%", width=85),
            "Depth cover (× trade)": st.column_config.NumberColumn(
                "Depth ×", format="%.1f×", width=70,
                help="Visible book depth on the thinner side, as a multiple of your trade size. Below 1× means the book cannot fill your trade."),
            "Rebalancing cost est. (GBP)": st.column_config.NumberColumn(
                "Rebalancing (£)", format="£%.2f", width=95,
                help="Pre-funded mode only: estimated cost to rebalance balances later. Not subtracted from profit."),
            "Profit after rebalancing (GBP)": st.column_config.NumberColumn(
                "After rebalancing (£)", format="%+£.2f", width=110),
        },
        width="stretch", hide_index=True,
        height=min(580, 38 * (len(frame) + 1)),
    )


if "scan_result" not in st.session_state:
    m1, m2, m3, m4 = st.columns(4, gap="medium")
    m1.metric("Profitable gaps", "—")
    m2.metric("Best route", "—")
    m3.metric("Scan time", "—")
    m4.metric("Updated (UTC)", "—")
    st.info("Set your scan on the left, then press **Find price gaps**. "
            "Nothing is preloaded — every scan reads live public order books.")
else:
    result = st.session_state["scan_result"]
    rows, errors = result["rows"], result["errors"]
    scan_min = st.session_state.get("scan_min_net", min_net)
    scan_depth = st.session_state.get("scan_min_depth", min_depth_cover)
    scan_pre_funded = st.session_state.get("scan_pre_funded", pre_funded)
    gaps = [r for r in rows if is_eligible_gap(r, scan_min, scan_depth)]
    gap_ids = {id(r) for r in gaps}
    near = [r for r in rows if id(r) not in gap_ids]
    best = rows[0] if rows else None

    m1, m2, m3, m4 = st.columns(4, gap="medium")
    m1.metric("Profitable gaps", f"{len(gaps):,}")
    _best_pct = best.get("Profit after fees (%)") if best else None
    _cls = {"positive": "profit-pos", "negative": "profit-neg"}.get(
        profit_sign(_best_pct), "profit-neutral")
    m2.markdown(
        f'<div class="metric-card"><div class="metric-label">Best route</div>'
        f'<div class="metric-value"><span class="{_cls}">'
        f'{format_pct(_best_pct) if best else "—"}</span></div></div>',
        unsafe_allow_html=True)
    m3.metric("Scan time", f"{_finite_number(st.session_state.get('scan_duration', 0)):.1f}s")
    m4.metric("Updated (UTC)", st.session_state.get("scan_time", "—"))

    if best:
        good = is_profitable(best)
        if good and not passes_depth_filter(best, scan_depth):
            label = (f"Best route by profit — but below your {scan_depth:g}× "
                     "depth filter, so not counted as a gap")
        elif good and _finite_number(best.get("Profit after fees (%)")) < scan_min:
            label = (f"Best profitable route — but below your {scan_min:.2f}% "
                     "minimum, so not counted as a gap")
        elif good:
            label = "Best profitable route right now"
        elif profit_sign(best.get("Profit after fees (%)")) == "neutral":
            label = "Closest route — exactly break-even after fees"
        else:
            label = "Closest route — still a loss after fees"
        colour = profit_colour(best.get("Profit after fees (%)"))
        _sign = profit_sign(best.get("Profit after fees (%)"))
        _spot = {"positive": "spotlight-good", "negative": "spotlight-bad"}.get(
            _sign, "spotlight-neutral")
        _pcls = {"positive": "profit-pos", "negative": "profit-neg"}.get(
            _sign, "profit-neutral")
        st.markdown(
            f"""
            <div class="spotlight-card {_spot}">
              <div class="spotlight-label">{label}</div>
              <div class="spotlight-main">
                {html.escape(str(best.get("Pair", "")))} · Buy on {html.escape(str(best.get("Buy on", "")))} → Sell on {html.escape(str(best.get("Sell on", "")))}
                <span class="{_pcls}" style="margin-left:.65rem;">
                  {format_money(best.get("Profit (GBP)"), "GBP")} ({format_pct(best.get("Profit after fees (%)"))})
                </span>
              </div>
              {f'<div style="margin-top:.35rem;font-size:.88rem;color:#334155;">Pre-funded mode: profit excludes transfer costs. Estimated rebalancing cost {format_money(best.get("Rebalancing cost est. (GBP)", 0), "GBP")} — profit after rebalancing <span class="{'profit-pos' if profit_sign(best.get('Profit after rebalancing (GBP)', 0)) == 'positive' else 'profit-neg' if profit_sign(best.get('Profit after rebalancing (GBP)', 0)) == 'negative' else 'profit-neutral'}">{format_money(best.get("Profit after rebalancing (GBP)", 0), "GBP")}</span>.</div>' if scan_pre_funded else ''}
            </div>
            """,
            unsafe_allow_html=True,
        )

    if not rows:
        st.info("No routes could be evaluated. Check the exchange status below — "
                "an exchange may have failed to load, or the selected quotes may "
                "have no common pairs.")
    else:
        frame = pd.DataFrame(rows)
        f1, f2, f3, f4 = st.columns([1.1, 1.5, 1.8, 1.0])
        quote_filter = f1.selectbox("Currency", ["All"] + sorted(frame["Quote"].unique().tolist()))
        # Explicit sort control (dataframe header clicks also sort, but
        # this is reliable and applies to overview + full details).
        # Default: Profit % high to low.
        _sort_options = {"Profit %": "Profit after fees (%)",
                         "Profit £": "Profit (GBP)",
                         "Depth": "Depth cover (× trade)",
                         "Pair": "Pair",
                         "Buy → Sell": "Route",
                         "Profit $": "Profit (USD)"}
        sort_label = f2.selectbox("Sort by", list(_sort_options),
                                  help="Order results by this column. "
                                       "You can also click a column "
                                       "heading in the table.")
        sort_by = _sort_options[sort_label]
        sort_dir = f2.selectbox("Order", ["High → Low", "Low → High"],
                                label_visibility="collapsed")
        pair_query = f3.text_input("Search coin", placeholder="BTC, ETH, SOL…").strip().upper()
        f4.download_button("Download CSV", frame.to_csv(index=False).encode("utf-8"),
                           file_name="arbitrage_scan.csv", mime="text/csv",
                           width="stretch")
        muted = st.multiselect(
            "Mute exchanges",
            sorted(set(frame["Buy on"]) | set(frame["Sell on"])),
            help="Hide routes involving these exchanges. Changing sidebar settings needs a fresh scan.")

        def apply_filters(df):
            out = df.copy()
            if quote_filter != "All":
                out = out[out["Quote"] == quote_filter]
            if pair_query:
                out = out[out["Pair"].str.upper().str.contains(
                    pair_query, na=False, regex=False)]
            if muted:
                out = out[~out["Buy on"].isin(muted) & ~out["Sell on"].isin(muted)]
            if "Route" not in out.columns and not out.empty:
                _short = {"Crypto.com Exchange": "Crypto.com"}
                out["Route"] = (out["Buy on"].replace(_short) + " → "
                                + out["Sell on"].replace(_short))
            if sort_by in out.columns and not out.empty:
                out = out.sort_values(
                    by=sort_by, ascending=(sort_dir == "Low → High"),
                    kind="mergesort", na_position="last")
            return out

        gaps_frame = apply_filters(pd.DataFrame(gaps)) if gaps else pd.DataFrame()
        near_frame = apply_filters(pd.DataFrame(near)) if near else pd.DataFrame()
        _short_names = {"Crypto.com Exchange": "Crypto.com"}
        for _f in (gaps_frame, near_frame):
            if not _f.empty:
                _f["Route"] = (_f["Buy on"].replace(_short_names) + " → "
                               + _f["Sell on"].replace(_short_names))
        # Essential columns only so the table fits without sideways
        # scrolling; average prices and USD profit are in Full details.
        overview_cols = ["Pair", "Route", "Profit (GBP)",
                         "Profit after fees (%)", "Depth cover (× trade)"]
        if scan_pre_funded:
            overview_cols += ["Profit after rebalancing (GBP)"]

        tab_gaps, tab_chart, tab_details = st.tabs(
            ["Price gaps", "Biggest gaps chart", "Full calculation details"])

        with tab_gaps:
            if not gaps_frame.empty:
                st.success(f"{len(gaps_frame)} route(s) clear {scan_min:.2f}% after fees "
                           f"and the {scan_depth:g}× depth filter. "
                           "Still check transfer costs and balances before trading.")
                show_table(gaps_frame, overview_cols)
            elif gaps:
                st.info(f"{len(gaps)} route(s) cleared your settings, but none "
                        "match the current currency / search / mute filters above.")
            else:
                if best and scan_min > 0:
                    st.info(f"No route cleared your {scan_min:.2f}% minimum. "
                            f"The closest was {format_pct(best['Profit after fees (%)'])} "
                            f"({best['Pair']}). Lower the minimum, add exchanges, "
                            "check more pairs, or verify your real fee tiers — "
                            "fees are usually what kills these gaps.")
                elif best:
                    st.info("No route was profitable after fees in this scan. "
                            "The closest routes are shown below as near-misses.")
            if not near_frame.empty:
                st.subheader("Closest routes (near-misses — not profitable at your settings)")
                show_table(near_frame.head(15), overview_cols)
            if scan_pre_funded:
                st.caption("Pre-funded mode: profit includes trading fees but "
                           "excludes transfer costs (shown separately as "
                           "estimated rebalancing cost). Both legs assume "
                           "balances already held on both exchanges. "
                           f"GBP/USD conversion: {result['fx_source']}.")
            else:
                st.caption("Profit includes configured trading fees and your "
                           "transfer-cost estimate. "
                           f"GBP/USD conversion: {result['fx_source']}.")

        with tab_chart:
            chart_source = apply_filters(frame).head(20)
            if not chart_source.empty:
                chart_df = chart_source.copy()
                _short = {"Crypto.com Exchange": "Crypto.com"}
                chart_df["Route"] = (
                    chart_df["Pair"] + " "
                    + chart_df["Buy on"].replace(_short) + "→"
                    + chart_df["Sell on"].replace(_short))
                try:
                    import altair as alt
                    _chart = alt.Chart(chart_df).mark_bar().encode(
                        x=alt.X("Profit after fees (%):Q", title="Profit %"),
                        y=alt.Y("Route:N", sort="-x", title=None),
                        color=alt.condition(
                            alt.datum["Profit after fees (%)"] > 0,
                            alt.value("#16a34a"),
                            alt.condition(
                                alt.datum["Profit after fees (%)"] < 0,
                                alt.value("#dc2626"), alt.value("#64748b"))),
                        tooltip=["Route", "Profit after fees (%)"])
                    st.altair_chart(_chart, width="stretch")
                except Exception:
                    st.bar_chart(chart_df.set_index("Route")["Profit after fees (%)"])
                st.caption("Top 20 routes by profit % after fees. Negative bars lose money.")
            else:
                st.info("No rows match your current filters.")

        with tab_details:
            detail_source = apply_filters(frame)
            if not detail_source.empty:
                st.caption("Route and average prices")
                show_table(detail_source, [
                    "Pair", "Buy on", "Sell on", "Avg. buy price",
                    "Avg. sell price", "Size (base)", "Quote"])
                st.caption("Money in and money back")
                show_table(detail_source, [
                    "Pair", "Total cost (with fees)",
                    "Money back (after fees)", "Est. profit", "Quote"])
                st.caption("Profit and depth")
                show_table(detail_source, [
                    "Pair", "Profit (GBP)", "Profit (USD)",
                    "Profit after fees (%)", "Depth cover (× trade)",
                    "Rebalancing cost est. (GBP)",
                    "Profit after rebalancing (GBP)"])
            else:
                st.info("No rows match your current filters.")

    with st.expander("Exchange status & pairs scanned"):
        if result["statuses"]:
            st.dataframe(
                pd.DataFrame(result["statuses"]), width="stretch",
                hide_index=True,
                column_config={
                    "Exchange": st.column_config.TextColumn(width="medium"),
                    "Pairs requested": st.column_config.NumberColumn("Pairs", width="small"),
                    "Books fetched": st.column_config.NumberColumn("Books", width="small"),
                    "Failed": st.column_config.NumberColumn(width="small"),
                    "Seconds": st.column_config.NumberColumn(width="small"),
                })
        st.caption(f"FX conversion source: {result['fx_source']}. "
                   "Stablecoins (USDT/USDC) are treated as $1.")
        if result["symbols"]:
            st.write(f"**{len(result['symbols'])} pairs scanned:**")
            st.write(", ".join(result["symbols"]))

    if errors:
        with st.expander(f"Connection issues ({len(errors)})"):
            for error in errors:
                st.code(str(error), wrap_lines=True)


# ------------------------------------------------- withdrawal / network info
if "scan_result" in st.session_state and st.session_state["scan_result"]["rows"]:
    with st.expander("Withdrawal / network info for top routes (public data, loaded on demand)"):
        st.caption(
            "Fetched lazily from CCXT public currency data (no API keys) only "
            "when you click — it never slows down a scan. Some exchanges "
            "don't publish this publicly; those show as unavailable. "
            "Always confirm in your account before transferring.")
        if st.button("Load withdrawal info for top 5 routes"):
            top = st.session_state["scan_result"]["rows"][:5]
            info_rows = []
            seen = {}
            with st.spinner("Loading public withdrawal info…"):
                for row in top:
                    base = row["Pair"].split("/")[0]
                    buy_id = EXCHANGES.get(row["Buy on"], row["Buy on"])
                    key = (buy_id, base)
                    if key not in seen:
                        seen[key] = fetch_currency_info(buy_id, base)
                    info_rows.append({
                        "Pair": row["Pair"],
                        "Withdraw from (buy exchange)": row["Buy on"],
                        "Coin": base,
                        "Withdrawal / network info": seen[key],
                    })
            st.session_state["withdrawal_info"] = info_rows
        if st.session_state.get("withdrawal_info"):
            st.dataframe(
                pd.DataFrame(st.session_state["withdrawal_info"]),
                width="stretch", hide_index=True,
                column_config={
                    "Pair": st.column_config.TextColumn(width="small"),
                    "Withdraw from (buy exchange)": st.column_config.TextColumn(
                        "Withdraw from", width="medium"),
                    "Coin": st.column_config.TextColumn(width="small"),
                    "Withdrawal / network info": st.column_config.TextColumn(
                        "Withdrawal / network info", width="large"),
                })

# ------------------------------------------------------------ scan history
st.divider()
st.subheader("Scan history (this session)")
st.caption(
    "Recorded in Streamlit session state only — Streamlit Cloud session "
    "storage isn't permanent, so history is lost when the session/app "
    "restarts. Download the CSV to keep it. One entry per completed scan "
    "(manual or auto-refresh); plain page reruns don't add entries.")
_history = st.session_state.get("scan_history", [])
if not _history:
    st.info("No scans recorded yet this session. Run a scan and it will "
            "appear here with its settings and best route.")
else:
    _stats = history_stats(_history)
    h1, h2, h3, h4 = st.columns(4, gap="medium")
    h1.metric("Scans", f"{_stats['scans']:,}")
    h2.metric("Scans with a profitable gap",
              f"{_stats['share_with_profitable_gap_pct']:.1f}%")
    for _col, _label, _val in (
            (h3, "Best best-route profit", _stats["best_profit_gbp"]),
            (h4, "Average best-route profit",
             _stats["average_best_profit_gbp"])):
        _hcls = {"positive": "profit-pos", "negative": "profit-neg"}.get(
            profit_sign(_val), "profit-neutral")
        _col.markdown(
            f'<div class="metric-card"><div class="metric-label">{_label}</div>'
            f'<div class="metric-value"><span class="{_hcls}">'
            f'{format_money(_val, "GBP") if _val is not None else "—"}'
            f'</span></div></div>', unsafe_allow_html=True)
    if _stats["most_frequent_combo"]:
        st.caption(f"Most frequent best combo: {_stats['most_frequent_combo']}")
    _history_frame = pd.DataFrame(_history)
    _history_cols = [c for c in ["Scan #", "Timestamp (UTC)",
                                 "Routes evaluated", "Profitable routes",
                                 "Best pair", "Best route",
                                 "Best profit (GBP)", "Best profit (%)"]
                     if c in _history_frame.columns]
    st.dataframe(
        styled_profit_frame(_history_frame, _history_cols),
        width="stretch", hide_index=True,
        height=min(420, 38 * (len(_history_frame) + 1)),
        column_config={
            "Timestamp (UTC)": st.column_config.TextColumn("Time (UTC)", width="medium"),
            "Routes evaluated": st.column_config.NumberColumn("Routes", width="small"),
            "Profitable routes": st.column_config.NumberColumn("Profitable", width="small"),
            "Best pair": st.column_config.TextColumn(width="small"),
            "Best route": st.column_config.TextColumn(width="medium"),
            "Best profit (GBP)": st.column_config.NumberColumn("Best (£)", format="%+£.2f", width="small"),
            "Best profit (%)": st.column_config.NumberColumn("Best %", format="%+.3f%%", width="small"),
        })
    with st.expander("Settings used for each scan"):
        for _entry in _history:
            st.write(f"**{_entry.get('Timestamp (UTC)', '')}** — "
                     f"{_entry.get('Settings', '')}")
    st.download_button(
        "Download scan history CSV",
        _history_frame.to_csv(index=False).encode("utf-8"),
        file_name="arbitrage_scan_history.csv", mime="text/csv")
