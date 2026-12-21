"""Arbitrage Hunt — cross-exchange spot price-gap scanner.

Reads public order books via CCXT (no API keys), walks the book for the
chosen trade size, and subtracts configured trading fees on both legs.
Estimates only: withdrawal/transfer/network costs, transfer time, account
limits and slippage beyond the fetched depth are not included unless the
user enters an estimated transfer cost.
"""

import json
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

import ccxt
import pandas as pd
import streamlit as st

EXCHANGES = {
    "Binance": "binance",
    "Kraken": "kraken",
    "Coinbase": "coinbaseexchange",
    "OKX": "okx",
    "KuCoin": "kucoin",
    "Bybit": "bybit",
    "Bitget": "bitget",
    "Crypto.com Exchange": "cryptocom",
}
EXCHANGE_LABELS = {v: k for k, v in EXCHANGES.items()}
QUOTES = ["USDT", "USDC", "USD", "GBP", "EUR"]
CURRENCY_SYMBOLS = {"USD": "$", "GBP": "£", "EUR": "€", "USDT": "₮", "USDC": "$"}

# Entry-level taker-fee ESTIMATES (%). Not verified account rates — users
# must replace these with the rates shown in their own accounts.
DEFAULT_TAKER_FEES_PERCENT = {
    "binance": 0.10,
    "kraken": 0.80,
    "coinbaseexchange": 0.50,
    "okx": 0.10,
    "kucoin": 0.10,
    "bybit": 0.10,
    "bitget": 0.10,
    "cryptocom": 0.50,
}

FALLBACK_FX_TO_USD = {"USD": 1.0, "USDT": 1.0, "USDC": 1.0, "GBP": 1.27, "EUR": 1.08}


# ---------------------------------------------------------------- formatting
def format_pct(pct: float) -> str:
    """Signed percentage, e.g. +0.250% / -0.973% (never '+-')."""
    return f"{float(pct):+.3f}%"


def format_money(amount: float, currency: str) -> str:
    sym = CURRENCY_SYMBOLS.get(str(currency).upper(), "")
    amount = float(amount)
    sign = "-" if amount < 0 else ""
    return f"{sign}{sym}{abs(amount):,.2f}"


def is_profitable(row) -> bool:
    return float(row.get("Profit after fees (%)", 0) or 0) > 0 and float(
        row.get("Est. profit", 0) or 0
    ) > 0


def meets_minimum(row, min_net_pct: float) -> bool:
    """A 'price gap' must actually make money and clear the user's minimum."""
    return is_profitable(row) and float(row["Profit after fees (%)"]) >= min_net_pct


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
            quote = str(row.get("quote", "")).upper()
            if quote == "USD" and row.get("rate"):
                gbp_usd = float(row["rate"])
            elif quote == "EUR" and row.get("rate"):
                gbp_eur = float(row["rate"])
        if gbp_usd:
            rates["GBP"] = gbp_usd
            if gbp_eur:
                rates["EUR"] = gbp_usd / gbp_eur
            source = f"Frankfurter reference rates (GBP/USD {gbp_usd:.4f})"
    except Exception:
        pass
    return rates, source


def convert(amount, from_ccy, to_ccy, rates) -> float:
    f = str(from_ccy or "USD").upper()
    t = str(to_ccy or "GBP").upper()
    if f == t:
        return float(amount)
    return float(amount) * rates.get(f, 1.0) / rates.get(t, 1.0)


# ------------------------------------------------------------------ telegram
def send_telegram_message(message):
    """Send a Telegram message only when explicitly requested by the user."""
    try:
        token = st.secrets["TELEGRAM_BOT_TOKEN"]
        chat_id = st.secrets["TELEGRAM_CHAT_ID"]
    except (KeyError, FileNotFoundError):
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


def send_telegram_opportunity_alerts(rows, threshold_pct):
    """Send one digest for qualifying rows in the current manual scan."""
    qualifying = [
        row
        for row in rows
        if is_profitable(row) and float(row["Profit after fees (%)"]) >= threshold_pct
    ]
    if not qualifying:
        return 0
    lines = [
        "ARBITRAGE HUNT — MANUAL SCAN SUMMARY",
        f"{len(qualifying)} estimated opportunity(ies) met your "
        f"{threshold_pct:.2f}% alert threshold.",
        "",
    ]
    for row in qualifying[:10]:
        lines.extend(
            [
                f"{row.get('Pair', '')}: Buy {row.get('Buy on', '')} → Sell {row.get('Sell on', '')}",
                f"Estimated profit: {format_money(row['Est. profit'], row.get('Quote', ''))} "
                f"{row.get('Quote', '')} ({format_pct(row['Profit after fees (%)'])})",
                "",
            ]
        )
    if len(qualifying) > 10:
        lines.append(f"Plus {len(qualifying) - 10} more in the dashboard.")
    lines.append(
        "Estimate only. Transfer, network and account-specific costs are not included."
    )
    return 1 if send_telegram_message("\n".join(lines)) else 0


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
        for symbol, market in markets.items()
        if market.get("spot")
        and market.get("active", True)
        and market.get("quote") in QUOTES
        and market.get("base")
    ]


def _valid_book(book) -> bool:
    return bool(book and book.get("asks") and book.get("bids"))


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

    if exchange.has.get("fetchOrderBooks"):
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
        if price > 0 and amount > 0:
            yield price, amount


def buy_vwap(asks, quote_budget: float):
    """Walk asks spending quote_budget. Returns (base, spent, depth_quote)."""
    remaining, base_bought, spent, depth = quote_budget, 0.0, 0.0, 0.0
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
    remaining, received, depth = base_amount, 0.0, 0.0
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
                   trade_size, fees, transfer_cost_quote):
    bought, spent, buy_depth = buy_vwap(buy_book["asks"], trade_size)
    if bought <= 0:
        return None
    gross_received, sell_depth = sell_vwap(sell_book["bids"], bought)
    if gross_received <= 0:
        return None
    buy_fee = fees.get(buy_id, 0.1) / 100
    sell_fee = fees.get(sell_id, 0.1) / 100
    net_cost = spent * (1 + buy_fee)
    net_proceeds = gross_received * (1 - sell_fee)
    profit = net_proceeds - net_cost - transfer_cost_quote
    net_pct = (profit / net_cost) * 100 if net_cost else 0.0
    depth_cover = min(buy_depth, sell_depth) / trade_size if trade_size else 0.0
    return {
        "Pair": symbol,
        "Quote": symbol.split("/")[-1].split(":")[0],
        "Buy on": EXCHANGE_LABELS.get(buy_id, buy_id),
        "Sell on": EXCHANGE_LABELS.get(sell_id, sell_id),
        "Avg. buy price": spent / bought,
        "Avg. sell price": gross_received / bought,
        "Size (base)": bought,
        "Total cost (with fees)": net_cost,
        "Money back (after fees)": net_proceeds,
        "Est. profit": profit,
        "Profit after fees (%)": net_pct,
        "Depth cover (× trade)": round(depth_cover, 1),
    }


def scan(exchange_names, quote_assets, trade_size, fees, max_pairs,
         transfer_cost_gbp=0.0):
    """Scan all routes. Returns dict with every evaluated route (sorted by
    profit %), per-exchange status, errors and the pairs scanned. Filtering
    to profitable gaps happens in the UI so near-misses are always visible.
    """
    ids = [EXCHANGES[name] for name in exchange_names]
    rates, fx_source = get_fx_to_usd()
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
    priority = {"BTC": 0, "ETH": 1, "SOL": 2, "XRP": 3, "BNB": 4, "DOGE": 5}
    symbols = sorted(
        common, key=lambda s: (priority.get(s.split("/")[0].upper(), 99), s)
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
                                     trade_size, fees, transfer_quote)
                if row:
                    row["Profit (GBP)"] = round(convert(row["Est. profit"], quote, "GBP", rates), 2)
                    row["Profit (USD)"] = round(convert(row["Est. profit"], quote, "USD", rates), 2)
                    rows.append(row)

    rows.sort(key=lambda r: r["Profit after fees (%)"], reverse=True)
    statuses.sort(key=lambda s: s["Exchange"])
    return {"rows": rows, "errors": errors, "statuses": statuses,
            "symbols": symbols, "fx_source": fx_source}


# ------------------------------------------------------------------------ UI
st.set_page_config(page_title="Arbitrage Hunt", page_icon="📊", layout="wide",
                   initial_sidebar_state="expanded")
st.markdown(
    """
    <style>
      .block-container { padding-top: 2.6rem; padding-bottom: 3rem; max-width: 1440px; }
      [data-testid="stSidebar"] { border-right: 1px solid rgba(148,163,184,.18); }
      .app-header { display:flex; justify-content:space-between; align-items:flex-start;
        gap:1rem; padding-bottom:1rem; border-bottom:1px solid rgba(148,163,184,.18);
        margin-bottom:1.15rem; }
      .app-eyebrow { font-size:.72rem; letter-spacing:.14em; text-transform:uppercase; opacity:.65; }
      .app-title { font-size:1.9rem; font-weight:750; letter-spacing:-.03em; margin:0; line-height:1.15; }
      .app-subtitle { margin:.3rem 0 0; font-size:.92rem; opacity:.78; max-width:44rem; }
      .status-pill { white-space:nowrap; margin-top:.35rem; padding:.35rem .75rem;
        border-radius:999px; font-size:.78rem; font-weight:600;
        border:1px solid rgba(34,197,94,.35); background:rgba(34,197,94,.12); }
      .spotlight-card { padding:1rem 1.25rem; border-radius:14px; margin:.5rem 0 1.15rem; }
      .spotlight-good { border:1px solid rgba(34,197,94,.35);
        background:linear-gradient(90deg, rgba(34,197,94,.12), rgba(148,163,184,.05)); }
      .spotlight-bad { border:1px solid rgba(239,68,68,.35);
        background:linear-gradient(90deg, rgba(239,68,68,.10), rgba(148,163,184,.05)); }
      .spotlight-label { font-size:.75rem; text-transform:uppercase; letter-spacing:.06em;
        opacity:.75; margin-bottom:.25rem; }
      .spotlight-main { font-size:1.15rem; font-weight:700; }
      [data-testid="stMetric"] { background:rgba(148,163,184,.07);
        border:1px solid rgba(148,163,184,.18); padding:.95rem 1.1rem; border-radius:14px; }
      div.stButton > button[kind="primary"] { min-height:2.9rem; border-radius:10px; font-weight:650; }
    </style>
    <div class="app-header">
      <div>
        <div class="app-eyebrow">Crypto · Cross-exchange</div>
        <h1 class="app-title">Arbitrage hunt</h1>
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
                          min_value=10, max_value=100, value=30, step=5,
                          help="A pair is one coin in one quote currency, e.g. BTC/USD and BTC/USDT count separately.")
    trade_size = st.number_input("Amount to spend per route (pair's quote currency)",
                                 min_value=10.0, max_value=100000.0, value=500.0, step=50.0)
    min_net = st.number_input("Only show profit at least (%)", min_value=0.0,
                              max_value=20.0, value=0.20, step=0.05,
                              help="Routes below this still appear as near-misses so you can see how close the market is.")
    transfer_cost_gbp = st.number_input(
        "Estimated transfer/withdrawal cost per trade (£)", min_value=0.0,
        max_value=1000.0, value=0.0, step=0.50,
        help="Optional. Subtracted from every route. Leave at 0 if you keep balances on both exchanges.")
    run_scan = st.button("Find price gaps", type="primary", width="stretch")

    fees = {}
    with st.expander("Trading fees (%)"):
        st.caption("Defaults are conservative entry-level taker-fee estimates, "
                   "not verified account rates. Check your own fee tier and edit.")
        for label in selected:
            eid = EXCHANGES[label]
            fees[eid] = st.number_input(label, min_value=0.0, max_value=2.0,
                                        value=DEFAULT_TAKER_FEES_PERCENT.get(eid, 0.50),
                                        step=0.01, key=f"fee_{eid}")

    refresh_sec = st.selectbox(
        "Auto-refresh", [0, 60, 120, 300],
        format_func=lambda s: "Off" if s == 0 else f"Every {s // 60} min" if s < 120 else f"Every {s // 60} mins",
        help="Re-runs the last scan with the same settings. Telegram alerts are never sent by auto-refresh.")

    st.divider()
    st.subheader("Telegram alerts")
    telegram_enabled = st.checkbox(
        "Send Telegram alerts for this scan only", value=False,
        help="Sent only after you manually click Find price gaps. No background monitoring.")
    telegram_threshold = st.number_input(
        "Alert when estimated profit is at least (%)", min_value=0.0, max_value=20.0,
        value=0.50, step=0.05, disabled=not telegram_enabled)
    test_telegram = st.button("Send test Telegram message",
                              disabled=not telegram_enabled, width="stretch")

with st.expander("What is and isn't included"):
    st.write(
        "**Included:** live public order-book pricing walked for your trade size, "
        "trading fees on both buy and sell legs, any transfer cost you entered, "
        "and profit converted to GBP/USD.\n\n"
        "**Not included:** withdrawal/transfer/network fees beyond your estimate, "
        "time to move coins between exchanges, FX conversion fees, account limits, "
        "tax, and slippage beyond the order book shown. Prices move fast — a gap "
        "can close before funds arrive. Estimates only, not guaranteed profit."
    )

if test_telegram:
    if send_telegram_message(
        "Arbitrage Hunt test message. Alerts are sent only when you manually request them."
    ):
        st.success("Test Telegram message sent.")


def execute_scan(params):
    started = time.time()
    with st.spinner("Loading markets and checking order books…"):
        result = scan(**params)
    st.session_state["scan_result"] = result
    st.session_state["scan_params"] = params
    st.session_state["scan_min_net"] = min_net
    st.session_state["scan_epoch"] = time.time()
    st.session_state["scan_time"] = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
    st.session_state["scan_duration"] = time.time() - started
    return result


params_now = {
    "exchange_names": selected, "quote_assets": quotes, "trade_size": trade_size,
    "fees": fees, "max_pairs": max_pairs, "transfer_cost_gbp": transfer_cost_gbp,
}

if len(selected) < 2:
    st.warning("Select at least two exchanges in **Scan setup**.")
elif run_scan:
    result = execute_scan(params_now)
    if telegram_enabled:
        sent = send_telegram_opportunity_alerts(result["rows"], telegram_threshold)
        if sent:
            st.success("Sent 1 Telegram digest for this scan.")
        else:
            st.info("No profitable route met your Telegram alert threshold in this scan.")
elif (
    refresh_sec > 0
    and "scan_result" in st.session_state
    and time.time() - st.session_state.get("scan_epoch", 0) >= refresh_sec
):
    execute_scan(st.session_state["scan_params"])

# Tick in the background so auto-refresh can fire without user interaction.
if refresh_sec > 0 and "scan_result" in st.session_state:
    @st.fragment(run_every=refresh_sec)
    def _auto_refresh_tick():
        if time.time() - st.session_state.get("scan_epoch", 0) >= refresh_sec:
            st.rerun()

    _auto_refresh_tick()


def show_table(frame, columns):
    st.dataframe(
        frame[columns],
        column_config={
            "Avg. buy price": st.column_config.NumberColumn(format="%.8g"),
            "Avg. sell price": st.column_config.NumberColumn(format="%.8g"),
            "Profit (GBP)": st.column_config.NumberColumn("Profit (£)", format="£%.2f"),
            "Profit (USD)": st.column_config.NumberColumn("Profit ($)", format="$%.2f"),
            "Est. profit": st.column_config.NumberColumn("Est. profit (quote ccy)", format="%.4f"),
            "Profit after fees (%)": st.column_config.NumberColumn(format="%+.3f%%"),
            "Depth cover (× trade)": st.column_config.NumberColumn(
                help="Visible book depth on the thinner side, as a multiple of your trade size. Below 1× means the book cannot fill your trade."),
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
    gaps = [r for r in rows if meets_minimum(r, scan_min)]
    gap_ids = {id(r) for r in gaps}
    near = [r for r in rows if id(r) not in gap_ids]
    best = rows[0] if rows else None

    m1, m2, m3, m4 = st.columns(4, gap="medium")
    m1.metric("Profitable gaps", f"{len(gaps):,}")
    m2.metric("Best route", format_pct(best["Profit after fees (%)"]) if best else "—")
    m3.metric("Scan time", f"{st.session_state.get('scan_duration', 0):.1f}s")
    m4.metric("Updated (UTC)", st.session_state.get("scan_time", "—"))

    if best:
        good = is_profitable(best)
        label = ("Best profitable route right now" if good
                 else "Closest route — still a loss after fees")
        colour = "#22c55e" if good else "#ef4444"
        st.markdown(
            f"""
            <div class="spotlight-card {'spotlight-good' if good else 'spotlight-bad'}">
              <div class="spotlight-label">{label}</div>
              <div class="spotlight-main">
                {best["Pair"]} · Buy on {best["Buy on"]} → Sell on {best["Sell on"]}
                <span style="margin-left:.65rem;color:{colour};">
                  {format_money(best["Profit (GBP)"], "GBP")} ({format_pct(best["Profit after fees (%)"])})
                </span>
              </div>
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
        sort_by = f2.selectbox("Sort by", ["Profit after fees (%)", "Profit (GBP)", "Profit (USD)"])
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
                out = out[out["Pair"].str.upper().str.contains(pair_query, na=False)]
            if muted:
                out = out[~out["Buy on"].isin(muted) & ~out["Sell on"].isin(muted)]
            return out.sort_values(by=sort_by, ascending=False)

        gaps_frame = apply_filters(pd.DataFrame(gaps)) if gaps else pd.DataFrame()
        near_frame = apply_filters(pd.DataFrame(near)) if near else pd.DataFrame()
        overview_cols = ["Pair", "Buy on", "Sell on", "Avg. buy price", "Avg. sell price",
                         "Profit (GBP)", "Profit (USD)", "Profit after fees (%)",
                         "Depth cover (× trade)"]

        tab_gaps, tab_chart, tab_details = st.tabs(
            ["Price gaps", "Biggest gaps chart", "Full calculation details"])

        with tab_gaps:
            if not gaps_frame.empty:
                st.success(f"{len(gaps_frame)} route(s) clear {scan_min:.2f}% after fees. "
                           "Still check transfer costs and balances before trading.")
                show_table(gaps_frame, overview_cols)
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
            st.caption("Profit includes configured trading fees"
                       + (" and your transfer-cost estimate" if transfer_cost_gbp else "")
                       + f". GBP/USD conversion: {result['fx_source']}.")

        with tab_chart:
            chart_source = apply_filters(frame).head(20)
            if not chart_source.empty:
                chart_df = chart_source.copy()
                chart_df["Route"] = (chart_df["Pair"] + " " + chart_df["Buy on"]
                                     + "→" + chart_df["Sell on"])
                st.bar_chart(chart_df.set_index("Route")["Profit after fees (%)"])
                st.caption("Top 20 routes by profit % after fees. Negative bars lose money.")
            else:
                st.info("No rows match your current filters.")

        with tab_details:
            detail_source = apply_filters(frame)
            if not detail_source.empty:
                show_table(detail_source, [
                    "Pair", "Buy on", "Sell on", "Size (base)",
                    "Total cost (with fees)", "Money back (after fees)",
                    "Est. profit", "Quote", "Profit (GBP)", "Profit (USD)",
                    "Profit after fees (%)", "Depth cover (× trade)"])
            else:
                st.info("No rows match your current filters.")

    with st.expander("Exchange status & pairs scanned"):
        if result["statuses"]:
            st.dataframe(pd.DataFrame(result["statuses"]),
                         width="stretch", hide_index=True)
        st.caption(f"FX conversion source: {result['fx_source']}. "
                   "Stablecoins (USDT/USDC) are treated as $1.")
        if result["symbols"]:
            st.write(f"**{len(result['symbols'])} pairs scanned:** "
                     + ", ".join(result["symbols"]))

    if errors:
        with st.expander(f"Connection issues ({len(errors)})"):
            for error in errors:
                st.write(error)
