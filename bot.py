#!/usr/bin/env python3
"""
BingX Pump Detection Bot
Detects early pumps based on price change + volume spike.
Sends signals to Telegram.
Designed for Railway / any container hosting.
"""

import os
import time
import logging
import asyncio
from datetime import datetime, timezone
from typing import Dict, Any, Optional

import ccxt.async_support as ccxt
from telegram import Bot
from telegram.constants import ParseMode
from dotenv import load_dotenv

load_dotenv()

# ================== CONFIG ==================
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")  # can be group or user id
BINGX_API_KEY = os.getenv("BINGX_API_KEY", "")      # optional for public data
BINGX_SECRET = os.getenv("BINGX_SECRET", "")

# Detection thresholds (adjust as needed)
MIN_PRICE_CHANGE_1H = float(os.getenv("MIN_PRICE_CHANGE_1H", "8.0"))   # % in ~1h window
MIN_PRICE_CHANGE_24H = float(os.getenv("MIN_PRICE_CHANGE_24H", "15.0")) # % in 24h
VOLUME_SPIKE_MULTIPLIER = float(os.getenv("VOLUME_SPIKE_MULTIPLIER", "2.5"))  # vs previous
MIN_24H_VOLUME_USD = float(os.getenv("MIN_24H_VOLUME_USD", "300000"))  # filter low liquidity
SCAN_INTERVAL_SECONDS = int(os.getenv("SCAN_INTERVAL_SECONDS", "90"))  # how often to scan
COOLDOWN_MINUTES = int(os.getenv("COOLDOWN_MINUTES", "45"))  # don't spam same symbol

# Only USDT pairs, exclude stablecoins etc.
EXCLUDE_SYMBOLS = {"USDC/USDT", "USDT/USDT", "BUSD/USDT", "TUSD/USDT", "DAI/USDT", "FDUSD/USDT"}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger("pump-bot")

# In-memory state
previous_data: Dict[str, Dict[str, Any]] = {}
last_alert_time: Dict[str, float] = {}


async def create_exchange() -> ccxt.bingx:
    exchange = ccxt.bingx({
        "apiKey": BINGX_API_KEY or None,
        "secret": BINGX_SECRET or None,
        "enableRateLimit": True,
        "options": {"defaultType": "swap"},  # focus on perpetual futures (more liquid pumps)
    })
    return exchange


async def fetch_markets_data(exchange: ccxt.bingx) -> Dict[str, Any]:
    """Fetch all tickers (price + volume)."""
    try:
        tickers = await exchange.fetch_tickers()
        return tickers
    except Exception as e:
        logger.error(f"Error fetching tickers: {e}")
        return {}


def is_valid_symbol(symbol: str) -> bool:
    # En futuros perpetuos ccxt devuelve símbolos tipo "BTC/USDT:USDT"
    pair = symbol.split(":")[0]
    if not pair.endswith("/USDT"):
        return False
    if pair in EXCLUDE_SYMBOLS:
        return False
    # Basic filter for weird pairs
    base = pair.split("/")[0]
    if len(base) > 12 or any(c in base for c in ["-", "_"]):
        return False
    return True


def calculate_signals(symbol: str, ticker: Dict, prev: Optional[Dict]) -> Optional[Dict]:
    """
    Detect potential pump.
    Returns signal dict or None.
    """
    try:
        last = float(ticker.get("last") or 0)
        quote_volume = float(ticker.get("quoteVolume") or 0)  # 24h volume in USDT
        percentage = float(ticker.get("percentage") or 0)     # 24h change %

        if last <= 0 or quote_volume < MIN_24H_VOLUME_USD:
            return None

        # Approximate short-term change using previous snapshot
        change_short = 0.0
        volume_ratio = 1.0
        if prev:
            prev_price = prev.get("price", last)
            prev_vol = prev.get("volume", quote_volume)
            if prev_price > 0:
                change_short = ((last - prev_price) / prev_price) * 100
            if prev_vol > 0:
                # Rough volume acceleration (not perfect without klines)
                volume_ratio = quote_volume / max(prev_vol, 1)

        signal = None
        reasons = []

        # Primary: strong 24h move
        if percentage >= MIN_PRICE_CHANGE_24H:
            reasons.append(f"24h +{percentage:.1f}%")
            signal = "STRONG_24H"

        # Early: short-term acceleration
        if change_short >= MIN_PRICE_CHANGE_1H and volume_ratio >= VOLUME_SPIKE_MULTIPLIER:
            reasons.append(f"Short-term +{change_short:.1f}% + vol x{volume_ratio:.1f}")
            signal = "EARLY_PUMP"

        # Combined high conviction
        if percentage >= 12 and change_short >= 5 and volume_ratio >= 2.0:
            reasons.append("Combined momentum")
            signal = "HIGH_CONVICTION"

        if not signal:
            return None

        return {
            "symbol": symbol,
            "price": last,
            "change_24h": percentage,
            "change_short": change_short,
            "volume_24h": quote_volume,
            "volume_ratio": volume_ratio,
            "signal_type": signal,
            "reasons": reasons,
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
    except Exception as e:
        logger.debug(f"Error calculating for {symbol}: {e}")
        return None


async def send_telegram_alert(bot: Bot, signal: Dict):
    """Format and send nice Telegram message."""
    symbol = signal["symbol"].replace("/USDT", "")
    emoji = "🚀" if signal["signal_type"] in ("STRONG_24H", "HIGH_CONVICTION") else "⚡"

    text = (
        f"{emoji} *PUMP SIGNAL* {emoji}\n\n"
        f"*Pair:* `{signal['symbol']}`\n"
        f"*Price:* `${signal['price']:.6g}`\n"
        f"*24h Change:* `{signal['change_24h']:+.2f}%`\n"
        f"*Short Change:* `{signal['change_short']:+.2f}%`\n"
        f"*24h Volume:* `${signal['volume_24h']:,.0f}`\n"
        f"*Vol Ratio:* `x{signal['volume_ratio']:.1f}`\n"
        f"*Type:* `{signal['signal_type']}`\n"
        f"*Reasons:* {', '.join(signal['reasons'])}\n\n"
        f"_Time (UTC):_ `{signal['timestamp'][:19]}`\n"
        f"Exchange: BingX Perpetual"
    )

    try:
        await bot.send_message(
            chat_id=TELEGRAM_CHAT_ID,
            text=text,
            parse_mode=ParseMode.MARKDOWN,
            disable_web_page_preview=True
        )
        logger.info(f"Alert sent for {symbol}")
    except Exception as e:
        logger.error(f"Failed to send Telegram message: {e}")


async def scan_and_alert(exchange: ccxt.bingx, bot: Bot):
    global previous_data, last_alert_time

    tickers = await fetch_markets_data(exchange)
    if not tickers:
        return

    now = time.time()
    alerts_sent = 0

    for symbol, ticker in tickers.items():
        if not is_valid_symbol(symbol):
            continue

        prev = previous_data.get(symbol)
        signal = calculate_signals(symbol, ticker, prev)

        # Update previous data
        previous_data[symbol] = {
            "price": float(ticker.get("last") or 0),
            "volume": float(ticker.get("quoteVolume") or 0),
            "timestamp": now
        }

        if not signal:
            continue

        # Cooldown check
        last_time = last_alert_time.get(symbol, 0)
        if now - last_time < COOLDOWN_MINUTES * 60:
            continue

        await send_telegram_alert(bot, signal)
        last_alert_time[symbol] = now
        alerts_sent += 1

        # Small delay to avoid Telegram rate limits
        await asyncio.sleep(0.3)

    logger.info(f"Scan complete. Markets: {len(tickers)} | Alerts: {alerts_sent}")


async def main():
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        logger.error("TELEGRAM_TOKEN and TELEGRAM_CHAT_ID are required!")
        return

    bot = Bot(token=TELEGRAM_TOKEN)
    exchange = await create_exchange()

    logger.info("Starting BingX Pump Detection Bot...")
    logger.info(f"Thresholds → 24h: {MIN_PRICE_CHANGE_24H}% | Short: {MIN_PRICE_CHANGE_1H}% | Vol x{VOLUME_SPIKE_MULTIPLIER}")

    # Test Telegram
    try:
        await bot.send_message(
            chat_id=TELEGRAM_CHAT_ID,
            text="🤖 *BingX Pump Bot* started successfully!\nMonitoring perpetual futures...",
            parse_mode=ParseMode.MARKDOWN
        )
    except Exception as e:
        logger.error(f"Telegram connection failed: {e}")
        await exchange.close()
        return

    try:
        while True:
            try:
                await scan_and_alert(exchange, bot)
            except Exception as e:
                logger.error(f"Scan error: {e}")
            await asyncio.sleep(SCAN_INTERVAL_SECONDS)
    finally:
        await exchange.close()


if __name__ == "__main__":
    asyncio.run(main())
