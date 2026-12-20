"""Telegram alerts for the Arbitrage Hunter Streamlit dashboard.

Add TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID to Streamlit Community Cloud Secrets.
Never put the bot token in this file.
"""

import json
import time
import urllib.request

import streamlit as st

ALERT_MIN_PROFIT_PCT = 0.5
ALERT_COOLDOWN_SECONDS = 300


def send_telegram_alert(message):
    """Send notification and return True only on Telegram success."""
    try:
        token = st.secrets["TELEGRAM_BOT_TOKEN"]
        chat_id = st.secrets["TELEGRAM_CHAT_ID"]
    except (KeyError, FileNotFoundError):
        st.error("Add TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in Streamlit Secrets.")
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
    except Exception as error:
        # Error URLs can include credentials; display the exception type only.
        st.error(f"Telegram notification failed: {type(error).__name__}")
        return False


def alert_new_opportunities(rows):
    """Alert on positive estimated gaps above threshold, with session cooldown."""
    history = st.session_state.setdefault("telegram_alert_last_sent", {})
    sent_count = 0
    for row in rows:
        try:
            pct = float(row.get("Profit after fees (%)", 0))
            profit = float(row.get("Est. profit", 0))
        except (TypeError, ValueError):
            continue
        if pct < ALERT_MIN_PROFIT_PCT or profit <= 0:
            continue
        route = (
            str(row.get("Pair", "")),
            str(row.get("Buy on", "")),
            str(row.get("Sell on", "")),
        )
        now = time.time()
        if now - history.get(route, 0) < ALERT_COOLDOWN_SECONDS:
            continue
        message = (
            "PAPER-ONLY ARBITRAGE PRICE GAP\n"
            f"Pair: {route[0]}\nBuy on: {route[1]}\nSell on: {route[2]}\n"
            f"Estimated profit: {profit:.4f} {row.get('Quote', '')} ({pct:+.3f}%)\n"
            "Estimate only. Transfer and network costs are not included."
        )
        if send_telegram_alert(message):
            history[route] = now
            sent_count += 1
    return sent_count
