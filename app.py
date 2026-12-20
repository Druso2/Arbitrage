import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

import ccxt

EXCHANGE_IDS = ["kraken", "coinbaseexchange", "okx"]
DEFAULT_TAKER_FEES = {"kraken": 0.008, "coinbaseexchange": 0.005, "cryptocom": 0.005}

def safe_load_exchange(exchange_id):
    try:
        ex_cls = getattr(ccxt, exchange_id)
        ex = ex_cls({"enableRateLimit": True})
        ex.load_markets()
        return ex
    except Exception:
        return None

def quote_to_usd_rate(quote, gbpusd=1.27):
    q = (quote or "").upper()
    if q in ("USD", "USDT", "USDC"):
        return 1.0
    if q == "GBP":
        return gbpusd
    return 1.0

def passes_fee_and_depth(buy_ex, sell_ex, symbol, min_depth_usd=250.0, gbpusd=1.27):
    try:
        quote = symbol.split("/")[-1] if "/" in symbol else "USD"
        fx = quote_to_usd_rate(quote, gbpusd=gbpusd)
        buy_ob = buy_ex.fetch_order_book(symbol, limit=5)
        sell_ob = sell_ex.fetch_order_book(symbol, limit=5)
        asks = buy_ob.get("asks") or []
        bids = sell_ob.get("bids") or []
        if not asks or not bids:
            return False, 0.0
        ask_px, ask_qty = asks[0][0], asks[0][1]
        bid_px, bid_qty = bids[0][0], bids[0][1]
        depth_usd = min(ask_qty * ask_px, bid_qty * bid_px) * fx
        if depth_usd < min_depth_usd:
            return False, 0.0
        buy_fee = DEFAULT_TAKER_FEES.get(buy_ex.id, 0.002)
        sell_fee = DEFAULT_TAKER_FEES.get(sell_ex.id, 0.002)
        net_pct = ((bid_px * (1 - sell_fee)) - (ask_px * (1 + buy_fee))) / ask_px
        return net_pct > 0, net_pct
    except Exception:
        return False, 0.0
import pandas as pd
import streamlit as st

CURRENCY_SYMBOLS = {"USD": "$", "GBP": "£", "EUR": "€", "USDT": "₮", "USDC": "$"}

def format_profit_badge(row):
    sym = CURRENCY_SYMBOLS.get(str(row.get("Quote", "")).upper(), "")
    pct = float(row.get("Profit after fees (%)", 0.0))
    est = float(row.get("Est. profit", 0.0))
    icon = "🟢" if pct >= 0 else "🔴"
    return f"{icon} {sym}{est:,.2f} ({pct:+.2f}%)"

def format_route_icons(row):
    return f"↗ {row.get('Buy on', '')}  ↘ {row.get('Sell on', '')}"

import urllib.request
import json

def send_telegram_message(message):
    """Send a Telegram message only when explicitly requested by the user."""
    try:
        token = st.secrets["TELEGRAM_BOT_TOKEN"]
        chat_id = st.secrets["TELEGRAM_CHAT_ID"]
    except (KeyError, FileNotFoundError):
        st.error("Telegram is not configured. Add TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in Streamlit Secrets.")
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
    qualifying = []
    for row in rows:
        try:
            pct = float(row.get("Profit after fees (%)", 0) or 0)
            profit = float(row.get("Est. profit", 0) or 0)
        except (TypeError, ValueError):
            continue
        if pct >= threshold_pct and profit > 0:
            qualifying.append((row, pct, profit))

    if not qualifying:
        return 0

    lines = [
        "ARBITRAGE HUNTER — MANUAL SCAN SUMMARY",
        f"{len(qualifying)} estimated opportunity(ies) met your {threshold_pct:.2f}% alert threshold.",
        "",
    ]
    for row, pct, profit in qualifying[:10]:
        lines.extend([
            f"{row.get('Pair', '')}: Buy {row.get('Buy on', '')} → Sell {row.get('Sell on', '')}",
            f"Estimated profit: {profit:.4f} {row.get('Quote', '')} ({pct:+.3f}%)",
            "",
        ])
    if len(qualifying) > 10:
        lines.append(f"Plus {len(qualifying) - 10} more qualifying opportunities in the dashboard.")
    lines.append("Estimate only. Transfer, network and account-specific costs are not included.")
    return 1 if send_telegram_message("\n".join(lines)) else 0

FALLBACK_FX_TO_USD = {"USD": 1.0, "USDT": 1.0, "USDC": 1.0, "GBP": 1.27, "EUR": 1.08}

@st.cache_data(ttl=300)
def get_fx_to_usd():
    rates = dict(FALLBACK_FX_TO_USD)
    try:
        url = "https://api.frankfurter.dev/v2/rates?base=GBP&quotes=USD,EUR"
        with urllib.request.urlopen(url, timeout=5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        rows = payload if isinstance(payload, list) else [payload]
        gbp_usd = None
        gbp_eur = None
        for row in rows:
            quote = str(row.get("quote", "")).upper()
            if quote == "USD" and row.get("rate"):
                gbp_usd = float(row["rate"])
            elif quote == "EUR" and row.get("rate"):
                gbp_eur = float(row["rate"])
        if gbp_usd and gbp_eur:
            rates["USD"] = gbp_usd
            rates["EUR"] = gbp_usd / gbp_eur
        rates["GBP"] = 1.0
    except Exception:
        pass
    return rates

def convert_profit(amount, quote, target_ccy):
    fx = get_fx_to_usd()
    q = str(quote or "USD").upper()
    t = str(target_ccy or "GBP").upper()
    if q == t:
        return float(amount)
    usd_value = float(amount) * fx.get(q, 1.0)
    target_usd_value = fx.get(t, 1.0)
    return usd_value / target_usd_value if target_usd_value else usd_value

def net_profit_after_transfer_fees(row):
    # No verified route-specific withdrawal fee source is connected yet.
    # Never subtract guessed network/withdrawal fees from estimated profit.
    return float(row.get("Est. profit", 0.0))

def format_spotlight_summary(top):
    quote = str(top.get("Quote", "")).upper()
    sym = CURRENCY_SYMBOLS.get(quote, "")
    pct = float(top.get("Profit after fees (%)", 0.0))
    est = float(top.get("Est. profit", 0.0))
    badge = "🟢" if pct >= 0 else "🔴"
    return (
        f"⚡ **{top.get('Pair', '')}**  •  "
        f"↗ {top.get('Buy on', '')} → ↘ {top.get('Sell on', '')}  •  "
        f"{badge} {sym}{est:,.2f} {quote} ({pct:+.2f}%)"
    )

st.set_page_config(
    page_title="Arbitrage Tracking",
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.markdown(
    """
    <style>
      .block-container {
        padding-top: 1.5rem;
        padding-bottom: 3rem;
        max-width: 1440px;
      }
      [data-testid="stSidebar"] {
        border-right: 1px solid rgba(148, 163, 184, 0.18);
      }
      [data-testid="stSidebar"] .block-container {
        padding-top: 1.25rem;
      }
      .app-header {
        display: flex;
        justify-content: space-between;
        align-items: flex-start;
        gap: 1rem;
        padding-bottom: 1rem;
        border-bottom: 1px solid rgba(148, 163, 184, 0.18);
        margin-bottom: 1.15rem;
      }
      .app-title {
        font-size: 1.9rem;
        font-weight: 750;
        letter-spacing: -0.03em;
        margin: 0;
        line-height: 1.15;
      }
      .app-subtitle {
        margin: 0.3rem 0 0;
        font-size: 0.92rem;
        opacity: 0.78;
      }
      .status-pill {
        white-space: nowrap;
        padding: 0.35rem 0.75rem;
        border-radius: 999px;
        font-size: 0.78rem;
        font-weight: 600;
        border: 1px solid rgba(34, 197, 94, 0.35);
        background: rgba(34, 197, 94, 0.12);
      }
      .spotlight-card {
        padding: 1rem 1.25rem;
        border-radius: 14px;
        border: 1px solid rgba(34, 197, 94, 0.28);
        background: linear-gradient(90deg, rgba(34, 197, 94, 0.11), rgba(148, 163, 184, 0.05));
        margin: 0.5rem 0 1.15rem;
      }
      .spotlight-label {
        font-size: 0.75rem;
        text-transform: uppercase;
        letter-spacing: 0.06em;
        opacity: 0.72;
        margin-bottom: 0.25rem;
      }
      .spotlight-main {
        font-size: 1.15rem;
        font-weight: 700;
      }
      [data-testid="stMetric"] {
        background: rgba(148, 163, 184, 0.07);
        border: 1px solid rgba(148, 163, 184, 0.18);
        padding: 0.95rem 1.1rem;
        border-radius: 14px;
      }
      [data-testid="stMetricValue"] {
        font-size: 1.65rem;
        font-weight: 700;
      }
      div.stButton > button[kind="primary"] {
        min-height: 2.9rem;
        border-radius: 10px;
        font-weight: 650;
      }
      [data-testid="stDataFrame"] {
        border: 1px solid rgba(148, 163, 184, 0.2);
        border-radius: 12px;
        overflow: hidden;
      }
    </style>
    """,
    unsafe_allow_html=True,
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
}
EXCHANGE_LABELS = {v: k for k, v in EXCHANGES.items()}
QUOTES = ["USDT", "USDC", "USD", "GBP", "EUR"]

# Conservative entry-level taker-fee assumptions for the main UK venues.
# Users must replace these with the exact rates shown in their own accounts.
DEFAULT_TAKER_FEES_PERCENT = {
    "kraken": 0.80,
    "coinbaseexchange": 0.50,
    "cryptocom": 0.50,
}


@st.cache_resource
def get_exchange(exchange_id: str):
    exchange_class = getattr(ccxt, exchange_id)
    return exchange_class({"enableRateLimit": True, "timeout": 15000})


@st.cache_data(ttl=300, show_spinner=False)
def load_markets(exchange_id: str):
    exchange = get_exchange(exchange_id)
    markets = exchange.load_markets()
    return [
        symbol
        for symbol, market in markets.items()
        if market.get("spot")
        and market.get("active", True)
        and market.get("quote") in QUOTES
        and market.get("base")
    ]


def fetch_book(exchange_id: str, symbol: str):
    exchange = get_exchange(exchange_id)
    book = exchange.fetch_order_book(symbol, limit=20)
    return exchange_id, symbol, book


def fetch_exchange_books(exchange_id: str, symbols: list[str]):
    """Fetch one exchange's books sequentially so its rate limiter can work."""
    results = []
    errors = []
    for symbol in symbols:
        try:
            _, _, book = fetch_book(exchange_id, symbol)
            if book.get("asks") and book.get("bids"):
                results.append((symbol, book))
        except Exception as exc:
            errors.append(f"{EXCHANGE_LABELS.get(exchange_id, exchange_id)} {symbol}: {exc}")
            # Stop hammering an exchange after it starts rate-limiting requests.
            message = str(exc).lower()
            if "429" in message or "too many requests" in message or "rate limit" in message:
                errors.append(f"{EXCHANGE_LABELS.get(exchange_id, exchange_id)}: stopped further requests after rate limiting.")
                break
    return exchange_id, results, errors


def buy_vwap(asks, quote_budget: float):
    remaining = quote_budget
    base_bought = 0.0
    quote_spent = 0.0
    for level in asks:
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


def sell_vwap(bids, base_amount: float):
    remaining = base_amount
    quote_received = 0.0
    for level in bids:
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

    with ThreadPoolExecutor(max_workers=min(6, len(ids))) as pool:
        futures = {pool.submit(load_markets, eid): eid for eid in ids}
        for future in as_completed(futures):
            eid = futures[future]
            try:
                market_sets[eid] = set(future.result())
            except Exception as exc:
                errors.append(f"{EXCHANGE_LABELS.get(eid, eid)} markets: {exc}")

    if len(market_sets) < 2:
        return [], errors + ["At least two exchanges must load successfully."]

    counts = {}
    for listed in market_sets.values():
        for symbol in listed:
            counts[symbol] = counts.get(symbol, 0) + 1

    common = {
        s
        for s, count in counts.items()
        if count >= 2 and s.split("/")[-1].split(":")[0] in quote_assets
    }
    # Prioritise major assets so alphabetical truncation cannot omit them.
    priority = {"BTC": 0, "ETH": 1, "SOL": 2, "XRP": 3, "BNB": 4, "DOGE": 5}
    symbols = sorted(
        common,
        key=lambda item: (priority.get(item.split("/")[0].upper(), 99), item),
    )[:max_pairs]
    if not symbols:
        return [], errors + ["No common spot markets found for the selected quote assets."]

    books = {}
    exchange_jobs = {
        eid: [symbol for symbol in symbols if symbol in listed]
        for eid, listed in market_sets.items()
    }
    # One worker per exchange; requests to each exchange are sequential.
    # This avoids bursts of parallel requests that trigger public API 429 limits.
    with ThreadPoolExecutor(max_workers=min(4, len(exchange_jobs))) as pool:
        futures = {
            pool.submit(fetch_exchange_books, eid, exchange_symbols): eid
            for eid, exchange_symbols in exchange_jobs.items()
        }
        progress = st.progress(0, text="Fetching live order books…")
        done = 0
        for future in as_completed(futures):
            done += 1
            eid = futures[future]
            try:
                _, exchange_books, exchange_errors = future.result()
                for symbol, book in exchange_books:
                    books[(eid, symbol)] = book
                errors.extend(exchange_errors[:15])
                if len(exchange_errors) > 15:
                    errors.append(
                        f"{EXCHANGE_LABELS.get(eid, eid)}: {len(exchange_errors) - 15} further errors omitted."
                    )
            except Exception as exc:
                errors.append(f"{EXCHANGE_LABELS.get(eid, eid)} order books: {exc}")
            progress.progress(
                done / max(1, len(futures)),
                text=f"Completed {done:,} of {len(futures):,} exchanges",
            )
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
                    })

    opportunities.sort(key=lambda row: row["Est. profit"], reverse=True)
    return opportunities, errors


st.markdown(
    """
    <div class="app-header">
      <div>
        <h1 class="app-title">Arbitrage Tracking</h1>
        <p class="app-subtitle">Compare live spot prices across exchanges using public order books</p>
      </div>
      <div class="status-pill">View-only · No API keys</div>
    </div>
    """,
    unsafe_allow_html=True,
)

with st.sidebar:
    st.header("Search settings")
    selected = st.multiselect(
        "Exchanges",
        list(EXCHANGES),
        default=["Kraken", "Coinbase", "Crypto.com Exchange"],
    )
    quotes = st.multiselect("Pay with / priced in", QUOTES, default=["USDT", "USD", "GBP"])
    trade_size = st.number_input(
        "Amount to spend (in each pair's quote currency)",
        min_value=10.0,
        max_value=100000.0,
        value=500.0,
        step=50.0,
    )
    min_net = st.number_input(
        "Minimum profit after fees (%)",
        min_value=-5.0,
        max_value=20.0,
        value=0.2,
        step=0.05,
    )
    max_pairs = st.slider("How many coins to check", min_value=10, max_value=100, value=30, step=5)

    fees = {}
    with st.expander("Trading fees (%)", expanded=True):
        st.caption("Defaults are conservative entry-level taker-fee estimates, not verified account rates. Check your own fee pages and edit these values if your tier differs.")
        for label in selected:
            eid = EXCHANGES[label]
            fees[eid] = st.number_input(
                label,
                min_value=0.0,
                max_value=2.0,
                value=DEFAULT_TAKER_FEES_PERCENT.get(eid, 0.50),
                step=0.01,
                key=f"fee_{eid}_v2",
            )

    run_scan = st.button("Find price gaps", type="primary", use_container_width=True)

    st.divider()
    st.subheader("Telegram alerts")
    telegram_enabled = st.checkbox(
        "Send Telegram alerts for this scan only",
        value=False,
        help="Alerts are sent only after you manually click Find price gaps. No background monitoring.",
    )
    telegram_threshold = st.number_input(
        "Alert when estimated profit is at least (%)",
        min_value=0.0,
        max_value=20.0,
        value=0.50,
        step=0.05,
        disabled=not telegram_enabled,
    )
    test_telegram = st.button("Send test Telegram message", disabled=not telegram_enabled, use_container_width=True)

with st.expander("What is and isn't included", expanded=False):
    st.write(
        "Includes visible order-book depth and your configured trading-fee estimates. "
        "Profit is converted to GBP/USD using reference FX rates. "
        "Withdrawal, deposit, network, transfer, account-specific fees and tax are not included. "
        "Check transfer costs and available balances before treating an opportunity as executable."
    )

if test_telegram:
    if send_telegram_message("Arbitrage Hunter test message. Telegram alerts are enabled only when you manually request them from the dashboard."):
        st.success("Test Telegram message sent.")
    
if len(selected) < 2:
    st.warning("Select at least two exchanges in **Search settings**.")
elif run_scan:
    started = time.time()
    with st.spinner("Loading markets and checking order books…"):
        rows, errors = scan(selected, quotes, trade_size, fees, min_net, max_pairs)
    st.session_state["scan_rows"] = rows
    st.session_state["scan_errors"] = errors
    st.session_state["scan_time"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    st.session_state["scan_duration"] = time.time() - started

    if telegram_enabled:
        sent = send_telegram_opportunity_alerts(rows, telegram_threshold)
        if sent:
            st.success(f"Sent {sent} Telegram alert(s) for this scan.")
        elif not rows or not any(
            float(row.get("Profit after fees (%)", 0) or 0) >= telegram_threshold
            and float(row.get("Est. profit", 0) or 0) > 0
            for row in rows
        ):
            st.info("No opportunities met your Telegram alert threshold in this scan.")

if "scan_rows" in st.session_state:
    rows = st.session_state["scan_rows"]
    errors = st.session_state.get("scan_errors", [])
    scan_time = st.session_state.get("scan_time", "—")
    duration = st.session_state.get("scan_duration", 0.0)

    m1, m2, m3, m4 = st.columns(4, gap="medium")
    m1.metric("Price gaps found", f"{len(rows):,}")
    m2.metric("Biggest profit (%)", f"{rows[0]['Profit after fees (%)']:.3f}%" if rows else "—")
    m3.metric("Updated (UTC)", scan_time[11:19] if len(scan_time) >= 19 else scan_time)
    m4.metric("Scan time", f"{duration:.1f}s")

    if rows:
        top = rows[0]
        st.markdown(
            f"""
            <div class="spotlight-card">
              <div class="spotlight-label">Best match right now</div>
              <div class="spotlight-main">
                {top["Pair"]} · Buy on {top["Buy on"]} → Sell on {top["Sell on"]}
                <span style="margin-left:0.65rem;color:#22c55e;">+{top["Profit after fees (%)"]:.3f}%</span>
              </div>
            </div>
            """,
            unsafe_allow_html=True,
        )

        frame = pd.DataFrame(rows)

        f1, f2, f3, f4 = st.columns([1.1, 1.5, 1.8, 1.0])
        quote_filter = f1.selectbox("Currency", ["All"] + sorted(frame["Quote"].unique().tolist()))
        sort_by = f2.selectbox("Sort by", ["Profit (GBP)", "Profit (USD)"])
        pair_query = f3.text_input("Search coin", placeholder="BTC, ETH, SOL…").strip().upper()
        f4.download_button(
            "Download CSV",
            frame.to_csv(index=False).encode("utf-8"),
            file_name="arbitrage_opportunities.csv",
            mime="text/csv",
            use_container_width=True,
        )

        filtered = frame.copy()
        if quote_filter != "All":
            filtered = filtered[filtered["Quote"] == quote_filter]
        if pair_query:
            filtered = filtered[filtered["Pair"].str.upper().str.contains(pair_query, na=False)]
        # Add converted profit columns before sorting or filtering by them.
        filtered = filtered.assign(
            **{
                "Profit (GBP)": filtered.apply(
                    lambda r: round(convert_profit(net_profit_after_transfer_fees(r), r.get("Quote"), "GBP"), 2),
                    axis=1,
                ),
                "Profit (USD)": filtered.apply(
                    lambda r: round(convert_profit(net_profit_after_transfer_fees(r), r.get("Quote"), "USD"), 2),
                    axis=1,
                ),
            }
        )
        filtered = filtered.sort_values(by=sort_by, ascending=False)
        r1, r2, r3 = st.columns([1.2, 1.3, 2.0])
        refresh_sec = r1.selectbox("Auto-refresh", [0], format_func=lambda s: "Off", key="refresh_sec")
        r1.caption("Run a fresh scan manually with Find price gaps.")
        min_profit_ccy = r2.selectbox("Min profit basis", ["Profit (GBP)", "Profit (USD)"])
        min_profit_val = r2.number_input("Min profit", min_value=0.0, value=0.0, step=1.0)
        muted_exchanges = r3.multiselect(
            "Mute exchanges",
            sorted(set(filtered["Buy on"].dropna().tolist() + filtered["Sell on"].dropna().tolist())) if "Buy on" in filtered.columns and "Sell on" in filtered.columns else [],
        )
        if muted_exchanges:
            filtered = filtered[~filtered["Buy on"].isin(muted_exchanges) & ~filtered["Sell on"].isin(muted_exchanges)]
        if min_profit_ccy in filtered.columns and min_profit_val > 0:
            filtered = filtered[filtered[min_profit_ccy] >= min_profit_val]

        tab_table, tab_chart, tab_details = st.tabs([
            "Price gaps",
            "Biggest gaps chart",
            "Full calculation details",
        ])

        with tab_table:
            overview = filtered[[
                "Pair", "Buy on", "Sell on", "Avg. buy price", "Avg. sell price",
                "Profit (GBP)", "Profit (USD)"
            ]]
            st.dataframe(
                overview,
                column_config={
                    "Avg. buy price": st.column_config.NumberColumn(format="%.8g"),
                    "Avg. sell price": st.column_config.NumberColumn(format="%.8g"),
                    "Est. profit": st.column_config.NumberColumn(format="%.4f"),
                    "Profit after fees (%)": st.column_config.NumberColumn(format="%.3f%%"),
                },
                use_container_width=True,
                hide_index=True,
                height=min(580, 38 * (len(overview) + 1)),
            )
            st.caption("Profit figures include configured trading fees only. Transfer and network fees are not deducted.")

        with tab_chart:
            if not filtered.empty:
                chart_df = filtered.head(20).copy()
                chart_df["Route"] = (
                    chart_df["Pair"] + " (" + chart_df["Buy on"] + " → " + chart_df["Sell on"] + ")"
                )
                st.bar_chart(chart_df.set_index("Route")["Profit after fees (%)"])
            else:
                st.info("No rows match your current filter.")

        with tab_details:
            st.dataframe(
                filtered[[
                    "Pair", "Buy on", "Sell on", "Size (base)",
                    "Total cost (with fees)", "Money back (after fees)",
                    "Est. profit", "Profit after fees (%)"
                ]],
                use_container_width=True,
                hide_index=True,
            )
    else:
        st.info("No price gaps met your minimum. Try lowering **Minimum profit after fees (%)**.")

    if errors:
        with st.expander(f"Connection issues ({len(errors)})"):
            for error in errors:
                st.write(error)
else:
    st.info("Pick your exchanges in the sidebar, then click **Find price gaps**.")

# Automatic refresh is disabled until it can trigger a complete new market scan.
# Use Find price gaps to fetch fresh order books.