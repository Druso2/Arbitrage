"""Pure, testable logic for Crypto Arbitrage Bot (no Streamlit / network calls).

Everything here is deterministic maths or formatting so it can be unit
tested without exchanges, secrets, or a running Streamlit server.
"""

import math
from collections import Counter

CURRENCY_SYMBOLS = {"USD": "$", "GBP": "£", "EUR": "€", "USDT": "₮", "USDC": "$"}


def _finite_float(value, default=None):
    """float(value) when it is a finite number, else `default`.

    Guards every maths/formatting entry point against None / NaN / inf /
    non-numeric junk arriving in a row, so a malformed value can never
    crash rendering or silently become a 'profitable' gap.
    """
    if isinstance(value, bool) or value is None:
        return default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default

# ---------------------------------------------------------------- fee profiles
# "Entry" = standard (non-VIP) spot maker/taker rates researched
# 21 Dec 2026 from exchanges' published fee schedules (Kraken Pro Tier 1
# 0.40/0.80; Coinbase Advanced UK/EU intro 0.25/0.50; Crypto.com Exchange
# Level 1 0.25/0.50; OKX regular 0.08/0.10; Binance/KuCoin Class A/Bybit/
# Bitget/Gate.io VIP0 0.10/0.10; MEXC standard 0/0.05). ESTIMATES: region,
# pair class (KuCoin B/C, MEXC special-rate) and token discounts change
# the real charge. "Discounted" is illustrative; "Custom" starts from
# Entry for the user to overwrite with their own account rates.
# Transfer/withdrawal fees are FLAT per withdrawal (coin or USDT amount),
# not a % — see scanner FEES table / README for per-exchange figures.
FEE_PROFILES_PERCENT = {
    "Entry": {
        "binance": {"maker": 0.10, "taker": 0.10},
        "kraken": {"maker": 0.40, "taker": 0.80},
        "coinbaseexchange": {"maker": 0.25, "taker": 0.50},
        "okx": {"maker": 0.08, "taker": 0.10},
        "kucoin": {"maker": 0.10, "taker": 0.10},
        "bybit": {"maker": 0.10, "taker": 0.10},
        "bitget": {"maker": 0.10, "taker": 0.10},
        "cryptocom": {"maker": 0.25, "taker": 0.50},
        "mexc": {"maker": 0.00, "taker": 0.05},
        "gateio": {"maker": 0.10, "taker": 0.10},
    },
    "Discounted": {
        "binance": {"maker": 0.08, "taker": 0.08},
        "kraken": {"maker": 0.20, "taker": 0.40},
        "coinbaseexchange": {"maker": 0.20, "taker": 0.30},
        "okx": {"maker": 0.06, "taker": 0.08},
        "kucoin": {"maker": 0.08, "taker": 0.08},
        "bybit": {"maker": 0.08, "taker": 0.10},
        "bitget": {"maker": 0.08, "taker": 0.08},
        "cryptocom": {"maker": 0.25, "taker": 0.40},
        "mexc": {"maker": 0.00, "taker": 0.04},
        "gateio": {"maker": 0.09, "taker": 0.09},
    },
}
# Custom is seeded from Entry so users edit from a sane starting point.
FEE_PROFILES_PERCENT["Custom"] = {
    eid: dict(rates) for eid, rates in FEE_PROFILES_PERCENT["Entry"].items()
}
FEE_PROFILE_NAMES = list(FEE_PROFILES_PERCENT)
DEFAULT_FEE_PERCENT = 0.50


def fee_profile(profile_name, exchange_ids=None):
    """Return {exchange_id: {'maker': %, 'taker': %}} for a named preset.

    Unknown preset names fall back to Entry; unknown exchanges get a
    conservative default for both maker and taker.
    """
    profile = (FEE_PROFILES_PERCENT.get(profile_name)
               if isinstance(profile_name, str) else None) \
        or FEE_PROFILES_PERCENT["Entry"]
    if exchange_ids is None:
        ids = list(profile)
    elif isinstance(exchange_ids, str):
        ids = [exchange_ids]
    else:
        try:
            ids = list(exchange_ids)
        except TypeError:
            ids = list(profile)
    return {
        eid: dict(profile.get(eid, {"maker": DEFAULT_FEE_PERCENT,
                                     "taker": DEFAULT_FEE_PERCENT}))
        for eid in ids
    }


def effective_fees(fee_inputs, use_maker=False):
    """Flatten {eid: {'maker': %, 'taker': %}} to {eid: %} for a scan.

    Taker is the default (immediate fills). Maker rates are only used when
    the user explicitly opts into the maker assumption.
    """
    kind = "maker" if use_maker else "taker"
    out = {}
    if not isinstance(fee_inputs, dict):
        return out
    for eid, rates in fee_inputs.items():
        if isinstance(rates, dict):
            value = rates.get(kind, rates.get("taker", DEFAULT_FEE_PERCENT))
        else:  # tolerate a plain number
            value = rates
        # Invalid / non-finite fees fall back to the conservative default;
        # valid fees are clamped to a sane 0-100% range.
        fee = _finite_float(value, DEFAULT_FEE_PERCENT)
        out[eid] = min(100.0, max(0.0, fee))
    return out


# ------------------------------------------------------------------ formatting
def format_pct(pct) -> str:
    """Signed percentage, e.g. +0.250% / -0.973% (never '+-')."""
    value = _finite_float(pct)
    return "—" if value is None else f"{value:+.3f}%"


def format_money(amount, currency) -> str:
    value = _finite_float(amount)
    if value is None:
        return "—"
    sym = CURRENCY_SYMBOLS.get(str(currency).upper(), "")
    sign = "-" if value < 0 else "+"
    return f"{sign}{sym}{abs(value):,.2f}"


# Profit colours: sign is always shown too, so colour is never the only
# signal. Dark text on a pale tint keeps contrast on light AND dark themes.
PROFIT_STYLES = {
    "positive": "color:#14532d;background-color:#dcfce7;font-weight:700",
    "negative": "color:#7f1d1d;background-color:#fee2e2;font-weight:700",
    "neutral": "color:#334155;background-color:#f1f5f9;font-weight:700",
}
PROFIT_COLOURS = {"positive": "#15803d", "negative": "#b91c1c",
                  "neutral": "#475569"}


def profit_sign(value) -> str:
    """'positive' / 'negative' / 'neutral' (zero, missing or non-finite)."""
    number = _finite_float(value)
    if number is None or number == 0:
        return "neutral"
    return "positive" if number > 0 else "negative"


def profit_colour(value) -> str:
    """Text colour for a profit value: green up, red down, muted zero."""
    return PROFIT_COLOURS[profit_sign(value)]


def profit_style(value) -> str:
    """CSS cell style for a profit value (pandas Styler / inline style)."""
    return PROFIT_STYLES[profit_sign(value)]


def is_profitable(row) -> bool:
    if not isinstance(row, dict):
        return False
    return _finite_float(row.get("Profit after fees (%)"), 0.0) > 0 and \
        _finite_float(row.get("Est. profit"), 0.0) > 0


def meets_minimum(row, min_net_pct) -> bool:
    """A 'price gap' must actually make money and clear the user's minimum."""
    minimum = _finite_float(min_net_pct)
    if minimum is None or not is_profitable(row):
        return False
    return _finite_float(row.get("Profit after fees (%)"), 0.0) >= minimum


# --------------------------------------------------------------- route profit
def route_profit(net_proceeds, net_cost, transfer_cost, pre_funded=False):
    """Return (profit, rebalancing_cost) in the route's quote currency.

    Normal mode: the estimated transfer/withdrawal cost is subtracted from
    profit. Pre-funded mode: both legs execute simultaneously from balances
    already held on both exchanges, so no transfer is needed for the trade
    itself and the cost is reported separately as an estimated future
    rebalancing cost instead of reducing route profit.
    """
    transfer = max(0.0, _finite_float(transfer_cost, 0.0))
    gross = _finite_float(net_proceeds, 0.0) - _finite_float(net_cost, 0.0)
    if pre_funded:
        return gross, transfer
    return gross - transfer, 0.0


# ---------------------------------------------------------------- depth filter
def passes_depth_filter(row, min_depth_cover) -> bool:
    """True when visible depth on the thinner leg covers >= X x trade size."""
    if not isinstance(row, dict):
        return False
    cover = _finite_float(row.get("Depth cover (× trade)"))
    minimum = _finite_float(min_depth_cover, 0.0 if min_depth_cover is None else None)
    if cover is None or minimum is None:
        return False
    return cover >= minimum


def is_eligible_gap(row, min_net_pct, min_depth_cover) -> bool:
    """Profitable, clears the minimum %, and passes the depth filter."""
    return meets_minimum(row, min_net_pct) and passes_depth_filter(row, min_depth_cover)


# -------------------------------------------------------------------- telegram
def alert_eligible(row, threshold_pct, min_depth_cover=0.0) -> bool:
    """Telegram alerts: profitable after all applicable costs (the row's
    profit already reflects pre-funded vs transfer mode), at/above the
    threshold, and passing the depth filter."""
    return is_eligible_gap(row, threshold_pct, min_depth_cover)


def build_telegram_message(rows, threshold_pct, min_depth_cover=0.0,
                           pre_funded=False, limit=10):
    """Return (message or None, qualifying rows) for a manual scan digest."""
    try:
        rows = list(rows or [])
    except TypeError:
        rows = []
    threshold = _finite_float(threshold_pct, 0.0)
    depth = _finite_float(min_depth_cover, 0.0)
    try:
        limit = max(0, int(limit))
    except (TypeError, ValueError):
        limit = 10
    qualifying = [r for r in rows if alert_eligible(r, threshold, depth)]
    if not qualifying:
        return None, []
    lines = [
        "ARBITRAGE HUNT — MANUAL SCAN SUMMARY",
        f"{len(qualifying)} estimated opportunity(ies) met your "
        f"{threshold:.2f}% alert threshold"
        + (f" and {depth:g}× depth filter." if depth else "."),
        "",
    ]
    for row in qualifying[:limit]:
        quote = row.get("Quote", "")
        base = str(row.get("Pair", "")).split("/")[0]
        size = _finite_float(row.get("Size (base)"), 0.0)
        lines.extend([
            f"{row.get('Pair', '')}: Buy on {row.get('Buy on', '')} → Sell on {row.get('Sell on', '')}",
            f"Buy: spend {_finite_float(row.get('Total cost (with fees)'), 0.0):,.2f} {quote} "
            f"(incl. fees) for {size:,.8g} {base}",
            f"Sell: {size:,.8g} {base} for "
            f"{_finite_float(row.get('Money back (after fees)'), 0.0):,.2f} {quote} (after fees)",
            f"Estimated profit: {format_money(row.get('Profit (GBP)'), 'GBP')} "
            f"({format_pct(row.get('Profit after fees (%)'))})",
            "",
        ])
    if len(qualifying) > limit:
        lines.append(f"Plus {len(qualifying) - limit} more in the dashboard.")
    if pre_funded:
        lines.append(
            "Pre-funded mode: profit excludes transfer costs; rebalancing "
            "balances afterwards will cost extra. Estimate only."
        )
    else:
        lines.append(
            "Estimate only. Prices move fast; verify balances, fees and "
            "withdrawal availability before trading."
        )
    return "\n".join(lines), qualifying


# --------------------------------------------------------------------- history
def make_history_entry(timestamp, settings, rows, min_net_pct, min_depth_cover):
    """One scan-history record (flat dict, CSV-friendly)."""
    try:
        rows = list(rows or [])
    except TypeError:
        rows = []
    eligible = [r for r in rows if is_eligible_gap(r, min_net_pct, min_depth_cover)]
    best = rows[0] if rows and isinstance(rows[0], dict) else None
    best_gbp = _finite_float(best.get("Profit (GBP)")) if best else None
    best_pct = _finite_float(best.get("Profit after fees (%)")) if best else None
    return {
        "Timestamp (UTC)": timestamp,
        "Settings": settings,
        "Routes evaluated": len(rows),
        "Profitable routes": len(eligible),
        "Best pair": best.get("Pair", "") if best else "",
        "Best route": (f"{best.get('Buy on', '')} → {best.get('Sell on', '')}"
                       if best else ""),
        "Best profit (GBP)": round(best_gbp, 2) if best_gbp is not None else None,
        "Best profit (%)": round(best_pct, 3) if best_pct is not None else None,
    }


def history_stats(history):
    """Aggregate stats over scan-history entries (see make_history_entry)."""
    try:
        history = [h for h in list(history or []) if isinstance(h, dict)]
    except TypeError:
        history = []
    if not history:
        return {
            "scans": 0,
            "share_with_profitable_gap_pct": 0.0,
            "best_profit_gbp": None,
            "average_best_profit_gbp": None,
            "most_frequent_combo": None,
        }
    with_gap = sum(1 for h in history
                   if _finite_float(h.get("Profitable routes"), 0.0) > 0)
    best_profits = [value for h in history
                    if (value := _finite_float(h.get("Best profit (GBP)"))) is not None]
    combos = Counter(
        f"{h.get('Best pair', '')} {h.get('Best route', '')}".strip()
        for h in history if h.get("Best pair")
    )
    return {
        "scans": len(history),
        "share_with_profitable_gap_pct": round(100.0 * with_gap / len(history), 1),
        "best_profit_gbp": max(best_profits) if best_profits else None,
        "average_best_profit_gbp": (round(sum(best_profits) / len(best_profits), 2)
                                    if best_profits else None),
        "most_frequent_combo": combos.most_common(1)[0][0] if combos else None,
    }


# ------------------------------------------------------- withdrawal / networks
def parse_currency_info(currencies, code):
    """Extract withdrawal fee/minimum/active + networks from CCXT currency
    data. Returns None when the currency is absent (caller shows
    'unavailable'); never raises on malformed input."""
    if not isinstance(currencies, dict) or not code:
        return None
    info = currencies.get(str(code).upper()) or currencies.get(code)
    if not isinstance(info, dict):
        return None
    networks = {}
    raw_networks = info.get("networks")
    if isinstance(raw_networks, dict):
        for name, net in raw_networks.items():
            if not isinstance(net, dict):
                continue
            limits = net.get("limits") if isinstance(net.get("limits"), dict) else {}
            withdraw_limits = (limits.get("withdraw")
                               if isinstance(limits.get("withdraw"), dict) else {})
            networks[str(name)] = {
                "fee": net.get("fee"),
                "minimum": withdraw_limits.get("min"),
                "active": net.get("active"),
                "withdraw_enabled": net.get("withdraw"),
            }
    limits = info.get("limits") if isinstance(info.get("limits"), dict) else {}
    withdraw_limits = (limits.get("withdraw")
                       if isinstance(limits.get("withdraw"), dict) else {})
    return {
        "code": str(code).upper(),
        "fee": info.get("fee"),
        "minimum": withdraw_limits.get("min"),
        "active": info.get("active"),
        "withdraw_enabled": info.get("withdraw"),
        "networks": networks,
    }


def summarise_currency_info(info):
    """One-line human summary of parse_currency_info output."""
    if not isinstance(info, dict) or not info:
        return "unavailable"
    parts = []
    fee = _finite_float(info.get("fee"))
    if fee is not None:
        parts.append(f"fee {fee:g} {info.get('code', '')}".rstrip())
    elif info.get("fee") is not None:
        parts.append(f"fee {info['fee']} {info.get('code', '')}".rstrip())
    minimum = _finite_float(info.get("minimum"))
    if minimum is not None:
        parts.append(f"min withdrawal {minimum:g}")
    elif info.get("minimum") is not None:
        parts.append(f"min withdrawal {info['minimum']}")
    if info.get("active") is not None:
        parts.append("active" if info["active"] else "inactive")
    if info.get("withdraw_enabled") is not None:
        parts.append("withdrawals enabled" if info["withdraw_enabled"]
                     else "withdrawals disabled")
    networks = info.get("networks")
    if isinstance(networks, dict) and networks:
        net_bits = []
        for name, net in list(networks.items())[:6]:
            bit = str(name)
            if isinstance(net, dict):
                net_fee = _finite_float(net.get("fee"))
                if net_fee is not None:
                    bit += f" (fee {net_fee:g})"
                if net.get("active") is False or net.get("withdraw_enabled") is False:
                    bit += " [disabled]"
            net_bits.append(bit)
        parts.append("networks: " + ", ".join(net_bits))
    return "; ".join(parts) if parts else "unavailable"
