import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

import ccxt
import pandas as pd
import streamlit as st

st.set_page_config(
    page_title="Arbitrage Tracking",
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.markdown(
    """
    <style>
      .block-container { padding-top: 2rem; padding-bottom: 3rem; max-width: 1600px; }
      [data-testid="stSidebar"] { border-right: 1px solid rgba(128,128,128,.18); }
      [data-testid="stMetric"] {
        background: rgba(128,128,128,.07);
        border: 1px solid rgba(128,128,128,.16);
        padding: 1rem 1.1rem;
        border-radius: 12px;
      }
      [data-testid="stMetricLabel"] p { font-size: .88rem; }
      [data-testid="stMetricValue"] { font-size: 1.8rem; }
      div.stButton > button[kind="primary"] {
        min-height: 2.8rem; border-radius: 9px; font-weight: 650;
      }
      [data-testid="stDataFrame"] { border: 1px solid rgba(128,128,128,.2); border-radius: 10px; overflow: hidden; }
      h1 { letter-spacing: -.035em; }
    </style>
    """,
    unsafe_allow_html=True,
)

EXCHANGES = {
    "Binance": "binance",
    "Kraken": "kraken",
    "Coinbase": "coinbase",
    "OKX": "okx",
    "KuCoin": "kucoin",
    "Bybit": "bybit",
    "Bitget": "bitget",
    "Crypto.com Exchange": "cryptocom",
}
QUOTES = ["USDT", "USDC", "USD", "GBP", "BTC", "ETH"]


@st.cache_data(ttl=300, show_spinner=False)
def load_markets(exchange_id):
    exchange_class = getattr(ccxt, exchange_id)
    exchange = exchange_class({"enableRateLimit": True, "timeout": 15000})
    markets = exchange.load_markets()
    symbols = [
        symbol for symbol, market in markets.items()
        if market.get("spot") and market.get("active", True)
        and market.get("quote") in QUOTES and market.get("base")
    ]
    return symbols


def fetch_book(exchange_id, symbol):
    exchange_class = getattr(ccxt, exchange_id)
    exchange = exchange_class({"enableRateLimit": True, "timeout": 15000})
    book = exchange.fetch_order_book(symbol, limit=20)
    return exchange_id, symbol, book


def buy_vwap(asks, quote_budget):
    remaining = quote_budget
    base_bought = 0.0
    quote_spent = 0.0
    for level in asks:
        # Some exchange adapters append extra fields (for example order count).
        # Only price and amount are needed for VWAP calculations.
        if not isinstance(level, (list, tuple)) or len(level) < 2:
            continue
        try:
            price, amount = float(level[0]), float(level[1])
        except (TypeError, ValueError):
            continue
        if price <= 0 or amount <= 0:
            continue
        take = min(amount, remaining / price)
        base_bought += take
        cost = take * price
        quote_spent += cost
        remaining -= cost
        if remaining <= 1e-10:
            break
    return (base_bought, quote_spent) if remaining <= 1e-8 else (0.0, 0.0)


def sell_vwap(bids, base_amount):
    remaining = base_amount
    quote_received = 0.0
    for level in bids:
        # Accept order-book levels with optional exchange-specific extra fields.
        if not isinstance(level, (list, tuple)) or len(level) < 2:
            continue
        try:
            price, amount = float(level[0]), float(level[1])
        except (TypeError, ValueError):
            continue
        if price <= 0 or amount <= 0:
            continue
        take = min(amount, remaining)
        quote_received += take * price
        remaining -= take
        if remaining <= 1e-10:
            break
    return quote_received if remaining <= 1e-8 else 0.0


def scan(exchange_names, quote_assets, trade_size, fees, min_net_pct, max_pairs):
    ids = [EXCHANGES[name] for name in exchange_names]
    market_sets = {}
    errors = []
    with ThreadPoolExecutor(max_workers=min(7, len(ids))) as pool:
        futures = {pool.submit(load_markets, eid): eid for eid in ids}
        for future in as_completed(futures):
            eid = futures[future]
            try:
                market_sets[eid] = set(future.result())
            except Exception as exc:
                errors.append(f"{eid}: {exc}")

    if len(market_sets) < 2:
        return [], errors + ["At least two exchanges must load successfully."]

    # Keep symbols listed on at least two selected exchanges; requiring every
    # exchange to list a pair would hide valid opportunities between other pairs.
    counts = {}
    for listed in market_sets.values():
        for symbol in listed:
            counts[symbol] = counts.get(symbol, 0) + 1
    common = {s for s, count in counts.items()
              if count >= 2 and s.split("/")[-1].split(":")[0] in quote_assets}
    symbols = sorted(common)[:max_pairs]
    if not symbols:
        return [], errors + ["No common spot markets found for the selected quote assets."]

    jobs = [(eid, symbol) for eid in market_sets for symbol in symbols if symbol in market_sets[eid]]
    books = {}
    with ThreadPoolExecutor(max_workers=12) as pool:
        futures = {pool.submit(fetch_book, eid, symbol): (eid, symbol) for eid, symbol in jobs}
        progress = st.progress(0, text="Fetching live order books…")
        done = 0
        for future in as_completed(futures):
            done += 1
            try:
                eid, symbol, book = future.result()
                if book.get("asks") and book.get("bids"):
                    books[(eid, symbol)] = book
            except Exception:
                pass
            progress.progress(done / max(1, len(futures)), text=f"Fetched {done:,} of {len(futures):,} order books")
        progress.empty()

    opportunities = []
    for symbol in symbols:
        available = [(eid, books[(eid, symbol)]) for eid in market_sets if (eid, symbol) in books]
        for buy_id, buy_book in available:
            for sell_id, sell_book in available:
                if buy_id == sell_id:
                    continue
                bought, spent = buy_vwap(buy_book["asks"], trade_size)
                if bought <= 0:
                    continue
                gross_received = sell_vwap(sell_book["bids"], bought)
                if gross_received <= 0:
                    continue
                buy_fee = fees.get(buy_id, 0.1) / 100
                sell_fee = fees.get(sell_id, 0.1) / 100
                net_cost = spent * (1 + buy_fee)
                net_proceeds = gross_received * (1 - sell_fee)
                profit = net_proceeds - net_cost
                net_pct = (profit / net_cost) * 100 if net_cost else 0
                if net_pct >= min_net_pct:
                    opportunities.append({
                        "Pair": symbol,
                        "Buy on": buy_id,
                        "Sell on": sell_id,
                        "Buy VWAP": spent / bought,
                        "Sell VWAP": gross_received / bought,
                        "Size (base)": bought,
                        "Capital incl. fee": net_cost,
                        "Net proceeds": net_proceeds,
                        "Est. profit": profit,
                        "Net spread %": net_pct,
                    })
    opportunities.sort(key=lambda row: row["Net spread %"], reverse=True)
    return opportunities, errors


header_left, header_right = st.columns([4, 1])
with header_left:
    st.title("Arbitrage Tracking")
    st.caption("Spot-market opportunities across exchanges · Live public market data · Read-only")
with header_right:
    st.markdown(
        "<div style='text-align:right;padding-top:1.2rem;font-size:.82rem;opacity:.72'>"
        "NO TRADE EXECUTION<br>NO API KEYS REQUIRED</div>",
        unsafe_allow_html=True,
    )

with st.sidebar:
    st.header("Scanner settings")
    selected = st.multiselect("Exchanges", list(EXCHANGES), default=["Binance", "Kraken", "Coinbase", "Crypto.com Exchange"])
    quotes = st.multiselect("Quote currencies", QUOTES, default=["USDT", "USD", "GBP"])
    trade_size = st.number_input("Trade size (quote currency)", min_value=10.0, max_value=100000.0, value=500.0, step=50.0)
    st.caption("Enter each exchange's taker fee as a percentage. Defaults are illustrative; verify your own account tier.")
    fees = {}
    for label, eid in EXCHANGES.items():
        if label in selected:
            fees[eid] = st.number_input(f"{label} taker fee (%)", min_value=0.0, max_value=2.0, value=0.1, step=0.01, key=f"fee_{eid}")
    min_net = st.number_input("Minimum estimated net spread (%)", min_value=-5.0, max_value=20.0, value=0.2, step=0.05)
    max_pairs = st.slider("Maximum common pairs to scan", min_value=10, max_value=250, value=75, step=5)
    run_scan = st.button("Run live scan", type="primary", use_container_width=True)

with st.expander("How to interpret these estimates", expanded=False):
    st.caption(
        "Calculations use visible order-book depth and the fee inputs above. "
        "They exclude withdrawal, deposit, network, transfer, funding and tax costs. "
        "Prices can change before execution; a displayed spread is not a guaranteed profit."
    )

if len(selected) < 2:
    st.warning("Select at least two exchanges.")
elif run_scan:
    started = time.time()
    with st.spinner("Loading markets and scanning order books. This may take a minute…"):
        rows, errors = scan(selected, quotes, trade_size, fees, min_net, max_pairs)
    st.session_state["scan_rows"] = rows
    st.session_state["scan_errors"] = errors
    st.session_state["scan_time"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    st.session_state["scan_duration"] = time.time() - started

if "scan_rows" in st.session_state:
    rows = st.session_state["scan_rows"]
    errors = st.session_state.get("scan_errors", [])
    scan_time = st.session_state.get("scan_time", "—")

    # Keep the headline view compact so the important columns remain visible.
    metric_cols = st.columns([1, 1, 1.25], gap="medium")
    metric_cols[0].metric("Opportunities", f"{len(rows):,}")
    metric_cols[1].metric(
        "Best estimated net spread",
        f"{rows[0]['Net spread %']:.3f}%" if rows else "—"
    )
    metric_cols[2].metric(
        "Last scan (UTC)",
        scan_time[11:19] if len(scan_time) >= 19 else scan_time
    )
    if len(scan_time) >= 10:
        st.caption(f"Scan date: {scan_time[:10]} · Results are indicative, not executable quotes.")

    if rows:
        frame = pd.DataFrame(rows)

        st.subheader("Best opportunities")
        st.caption("Sorted by estimated net spread, highest first. Select a row to inspect it.")

        # A concise default table avoids forcing users to scroll sideways to see
        # the pair, exchanges, and estimated return.
        overview = frame[[
            "Pair", "Buy on", "Sell on", "Buy VWAP", "Sell VWAP",
            "Est. profit", "Net spread %"
        ]].rename(columns={
            "Buy on": "Buy exchange",
            "Sell on": "Sell exchange",
            "Buy VWAP": "Buy price",
            "Sell VWAP": "Sell price",
            "Est. profit": "Est. profit",
            "Net spread %": "Net spread"
        })
        st.dataframe(
            overview,
            column_config={
                "Pair": st.column_config.TextColumn("Pair", width="small"),
                "Buy exchange": st.column_config.TextColumn("Buy", width="small"),
                "Sell exchange": st.column_config.TextColumn("Sell", width="small"),
                "Buy price": st.column_config.NumberColumn("Buy price", format="%.8g", width="medium"),
                "Sell price": st.column_config.NumberColumn("Sell price", format="%.8g", width="medium"),
                "Est. profit": st.column_config.NumberColumn("Profit*", format="%.4f", width="small"),
                "Net spread": st.column_config.NumberColumn("Net %", format="%.3f%%", width="small"),
            },
            use_container_width=True,
            hide_index=True,
            height=min(620, 38 * (len(overview) + 1)),
        )
        st.caption("*Estimated profit is expressed in the pair's quote currency.")

        with st.expander("Show full calculation details"):
            details = frame[[
                "Pair", "Buy on", "Sell on", "Size (base)",
                "Capital incl. fee", "Net proceeds", "Est. profit", "Net spread %"
            ]].rename(columns={
                "Buy on": "Buy exchange",
                "Sell on": "Sell exchange",
                "Size (base)": "Base size",
                "Capital incl. fee": "Capital incl. fees",
                "Net spread %": "Net spread (%)"
            })
            st.dataframe(
                details,
                column_config={
                    "Pair": st.column_config.TextColumn("Pair", width="small"),
                    "Buy exchange": st.column_config.TextColumn("Buy", width="small"),
                    "Sell exchange": st.column_config.TextColumn("Sell", width="small"),
                    "Base size": st.column_config.NumberColumn("Base size", format="%.8g"),
                    "Capital incl. fees": st.column_config.NumberColumn("Capital incl. fees", format="%.4f"),
                    "Net proceeds": st.column_config.NumberColumn("Net proceeds", format="%.4f"),
                    "Est. profit": st.column_config.NumberColumn("Profit", format="%.4f"),
                    "Net spread (%)": st.column_config.NumberColumn("Net spread", format="%.3f%%"),
                },
                use_container_width=True,
                hide_index=True,
            )

        st.download_button(
            "Download results as CSV",
            frame.to_csv(index=False).encode("utf-8"),
            file_name="arbitrage_opportunities.csv",
            mime="text/csv",
        )
    else:
        st.warning("No opportunities met the selected minimum spread. Try lowering the threshold or changing the quote currencies.")

    if errors:
        with st.expander("Exchange warnings"):
            for error in errors:
                st.write(error)
else:
    st.write("Choose your exchanges and settings in the sidebar, then select **Run live scan**.")
    st.write("The scanner compares the same spot pair across exchanges and estimates executable buy/sell prices using available order-book depth.")
