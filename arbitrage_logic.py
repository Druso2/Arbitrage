"""Pure, testable logic for Arbitrage Hunt (no Streamlit / network calls).

Everything here is deterministic maths or formatting so it can be unit
tested without exchanges, secrets, or a running Streamlit server.
"""

from collections import Counter

CURRENCY_SYMBOLS = {"USD": "$", "GBP": "£", "EUR": "€", "USDT": "₮", "USDC": "$"}

# ---------------------------------------------------------------- fee profiles
# PLAUSIBLE ESTIMATES ONLY. These are NOT verified account tiers for any
# exchange. "Entry" keeps the previous conservative taker defaults and pairs
# them with slightly lower maker estimates; "Discounted" is an illustrative
# lower-volume-discount scenario; "Custom" starts from Entry values for the
# user to overwrite with the exact rates shown in their own accounts.
FEE_PROFILES_PERCENT = {
    "Entry": {
        "binance": {"maker": 0.10, "taker": 0.10},
        "kraken": {"maker": 0.40, "taker": 0.80},
        "coinbaseexchange": {"maker": 0.40, "taker": 0.50},
        "okx": {"maker": 0.08, "taker": 0.10},
        "kucoin": {"maker": 0.10, "taker": 0.10},
        "bybit": {"maker": 0.10, "taker": 0.10},
        "bitget": {"maker": 0.10, "taker": 0.10},
        "cryptocom": {"maker": 0.40, "taker": 0.50},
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
    profile = FEE_PROFILES_PERCENT.get(profile_name) or FEE_PROFILES_PERCENT["Entry"]
    ids = list(exchange_ids) if exchange_ids is not None else list(profile)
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
    for eid, rates in (fee_inputs or {}).items():
        if isinstance(rates, dict):
            value = rates.get(kind, rates.get("taker", DEFAULT_FEE_PERCENT))
        else:  # tolerate a plain number
            value = rates
        out[eid] = float(value)
    return out


# ------------------------------------------------------------------ formatting
def format_pct(pct) -> str:
    """Signed percentage, e.g. +0.250% / -0.973% (never '+-')."""
    return f"{float(pct):+.3f}%"


def format_money(amount, currency) -> str:
    sym = CURRENCY_SYMBOLS.get(str(currency).upper(), "")
    amount = float(amount)
    sign = "-" if amount < 0 else ""
    return f"{sign}{sym}{abs(amount):,.2f}"


def is_profitable(row) -> bool:
    return float(row.get("Profit after fees (%)", 0) or 0) > 0 and float(
        row.get("Est. profit", 0) or 0
    ) > 0


def meets_minimum(row, min_net_pct) -> bool:
    """A 'price gap' must actually make money and clear the user's minimum."""
    return is_profitable(row) and float(row["Profit after fees (%)"]) >= float(min_net_pct)


# --------------------------------------------------------------- route profit
def route_profit(net_proceeds, net_cost, transfer_cost, pre_funded=False):
    """Return (profit, rebalancing_cost) in the route's quote currency.

    Normal mode: the estimated transfer/withdrawal cost is subtracted from
    profit. Pre-funded mode: both legs execute simultaneously from balances
    already held on both exchanges, so no transfer is needed for the trade
    itself and the cost is reported separately as an estimated future
    rebalancing cost instead of reducing route profit.
    """
    transfer = max(0.0, float(transfer_cost or 0.0))
    gross = float(net_proceeds) - float(net_cost)
    if pre_funded:
        return gross, transfer
    return gross - transfer, 0.0


# ---------------------------------------------------------------- depth filter
def passes_depth_filter(row, min_depth_cover) -> bool:
    """True when visible depth on the thinner leg covers >= X x trade size."""
    try:
        cover = float(row.get("Depth cover (× trade)", 0) or 0)
    except (TypeError, ValueError):
        return False
    return cover >= float(min_depth_cover or 0)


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
    qualifying = [r for r in rows if alert_eligible(r, threshold_pct, min_depth_cover)]
    if not qualifying:
        return None, []
    lines = [
        "ARBITRAGE HUNT — MANUAL SCAN SUMMARY",
        f"{len(qualifying)} estimated opportunity(ies) met your "
        f"{float(threshold_pct):.2f}% alert threshold"
        + (f" and {float(min_depth_cover):g}× depth filter." if min_depth_cover else "."),
        "",
    ]
    for row in qualifying[:limit]:
        quote = row.get("Quote", "")
        base = str(row.get("Pair", "")).split("/")[0]
        lines.extend([
            f"{row.get('Pair', '')}: Buy on {row.get('Buy on', '')} → Sell on {row.get('Sell on', '')}",
            f"Buy: spend {float(row.get('Total cost (with fees)', 0)):,.2f} {quote} "
            f"(incl. fees) for {float(row.get('Size (base)', 0)):,.8g} {base}",
            f"Sell: {float(row.get('Size (base)', 0)):,.8g} {base} for "
            f"{float(row.get('Money back (after fees)', 0)):,.2f} {quote} (after fees)",
            f"Estimated profit: {format_money(row.get('Profit (GBP)', 0), 'GBP')} "
            f"({format_pct(row.get('Profit after fees (%)', 0))})",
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
    rows = list(rows or [])
    eligible = [r for r in rows if is_eligible_gap(r, min_net_pct, min_depth_cover)]
    best = rows[0] if rows else None
    return {
        "Timestamp (UTC)": timestamp,
        "Settings": settings,
        "Routes evaluated": len(rows),
        "Profitable routes": len(eligible),
        "Best pair": best.get("Pair", "") if best else "",
        "Best route": (f"{best.get('Buy on', '')} → {best.get('Sell on', '')}"
                       if best else ""),
        "Best profit (GBP)": (round(float(best.get("Profit (GBP)", 0) or 0), 2)
                              if best else None),
        "Best profit (%)": (round(float(best.get("Profit after fees (%)", 0) or 0), 3)
                            if best else None),
    }


def history_stats(history):
    """Aggregate stats over scan-history entries (see make_history_entry)."""
    history = list(history or [])
    if not history:
        return {
            "scans": 0,
            "share_with_profitable_gap_pct": 0.0,
            "best_profit_gbp": None,
            "average_best_profit_gbp": None,
            "most_frequent_combo": None,
        }
    with_gap = sum(1 for h in history if (h.get("Profitable routes") or 0) > 0)
    best_profits = [float(h["Best profit (GBP)"]) for h in history
                    if h.get("Best profit (GBP)") is not None]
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
    if not info:
        return "unavailable"
    parts = []
    if info.get("fee") is not None:
        parts.append(f"fee {info['fee']:g} {info['code']}" if isinstance(info["fee"], (int, float))
                     else f"fee {info['fee']} {info['code']}")
    if info.get("minimum") is not None:
        parts.append(f"min withdrawal {info['minimum']:g}" if isinstance(info["minimum"], (int, float))
                     else f"min withdrawal {info['minimum']}")
    if info.get("active") is not None:
        parts.append("active" if info["active"] else "inactive")
    if info.get("withdraw_enabled") is not None:
        parts.append("withdrawals enabled" if info["withdraw_enabled"]
                     else "withdrawals disabled")
    networks = info.get("networks") or {}
    if networks:
        net_bits = []
        for name, net in list(networks.items())[:6]:
            bit = name
            if isinstance(net.get("fee"), (int, float)):
                bit += f" (fee {net['fee']:g})"
            if net.get("active") is False or net.get("withdraw_enabled") is False:
                bit += " [disabled]"
            net_bits.append(bit)
        parts.append("networks: " + ", ".join(net_bits))
    return "; ".join(parts) if parts else "unavailable"
