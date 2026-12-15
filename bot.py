#!/usr/bin/env python3
"""
BingX Pump Detection Bot v2.3
Detecta pumps tempranos en BingX Perpetual Futures y envía señales a Telegram.

Análisis multi-factor:
- Klines reales de 5m (cambio 5m/15m/30m/1h, aceleración, continuidad)
- Confirmación multi-timeframe con klines de 1h
- Open Interest (posiciones nuevas)
- Funding rate (penaliza extremo; bonifica negativo)
- % desde mínimo 24h (estilo PumpGlass) + filtro de extensión
- Mean-reversion / Post-dump (patrón TAIKO): drawdown + consolidación
- Fases: Inicio / Aceleración / Agotamiento / POST_DUMP
- Score de convicción 0-100

Diseñado para Railway / cualquier contenedor.
"""

import os
import time
import asyncio
import logging
from collections import deque
from datetime import datetime, timezone
from typing import Any, Deque, Dict, List, Optional, Tuple

import numpy as np
import ccxt.async_support as ccxt
from telegram import Bot
from telegram.constants import ParseMode
from telegram.error import BadRequest, RetryAfter
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("pump-bot")


# ================== HELPERS DE CONFIG ==================
def env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw)
    except ValueError:
        logger.warning(f"Valor inválido para {name}={raw!r}, usando {default}")
        return default


def env_int(name: str, default: int) -> int:
    return int(env_float(name, float(default)))


def env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "y", "on")


# ================== CONFIG ==================
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
BINGX_API_KEY = os.getenv("BINGX_API_KEY", "")
BINGX_SECRET = os.getenv("BINGX_SECRET", "")

# Umbrales de detección
MIN_PRICE_CHANGE_24H = env_float("MIN_PRICE_CHANGE_24H", 15.0)
MIN_PRICE_CHANGE_1H = env_float("MIN_PRICE_CHANGE_1H", 8.0)
MIN_PRICE_CHANGE_5M = env_float("MIN_PRICE_CHANGE_5M", 3.0)
VOLUME_SPIKE_MULTIPLIER = env_float("VOLUME_SPIKE_MULTIPLIER", 2.5)
MIN_24H_VOLUME_USD = env_float("MIN_24H_VOLUME_USD", 300000)
MIN_LIQUIDITY_USD = env_float("MIN_LIQUIDITY_USD", 25000)   # volumen mínimo en USD operado en la última hora
SCAN_INTERVAL_SECONDS = env_int("SCAN_INTERVAL_SECONDS", 90)
COOLDOWN_MINUTES = env_int("COOLDOWN_MINUTES", 45)

# Filtros v2.0
MAX_FUNDING_RATE = env_float("MAX_FUNDING_RATE", 0.05)  # en % (0.05 = 0.05%)
MIN_OI_CHANGE_PCT = env_float("MIN_OI_CHANGE_PCT", 5.0)
MIN_SCORE_CONVICTION = env_float("MIN_SCORE_CONVICTION", 45.0)
ENABLE_OI_ANALYSIS = env_bool("ENABLE_OI_ANALYSIS", True)
ENABLE_FUNDING_FILTER = env_bool("ENABLE_FUNDING_FILTER", True)
ENABLE_MULTI_TF = env_bool("ENABLE_MULTI_TF", True)

# Mean-reversion / Post-dump (patrón TAIKO) + PumpGlass-style from 24h low
ENABLE_MEAN_REVERSION = env_bool("ENABLE_MEAN_REVERSION", True)
MIN_DRAWDOWN_PCT = env_float("MIN_DRAWDOWN_PCT", 20.0)           # caída mínima desde máximo reciente
DRAWDOWN_LOOKBACK_HOURS = env_int("DRAWDOWN_LOOKBACK_HOURS", 72) # ventana para medir el dump
MEAN_REVERSION_BONUS = env_float("MEAN_REVERSION_BONUS", 18.0)   # puntos máx. bonus post-dump
# Bonus por subida fuerte y fresca desde el mínimo de 24h (estilo PumpGlass)
FROM_LOW_24H_BONUS = env_float("FROM_LOW_24H_BONUS", 12.0)
MIN_FROM_LOW_24H_PCT = env_float("MIN_FROM_LOW_24H_PCT", 8.0)    # % mínimo desde low 24h para contar

# Rendimiento / límites de API
MAX_CANDIDATES_PER_SCAN = env_int("MAX_CANDIDATES_PER_SCAN", 30)
API_CONCURRENCY = env_int("API_CONCURRENCY", 5)
PRESCREEN_FACTOR = env_float("PRESCREEN_FACTOR", 0.5)
OI_WINDOW_MINUTES = env_int("OI_WINDOW_MINUTES", 60)
# Latido a Telegram cada N minutos (0 = desactivado): confirma que el bot vive y qué tan cerca estuvo
HEARTBEAT_MINUTES = env_int("HEARTBEAT_MINUTES", 60)

PRICE_HISTORY_SECONDS = 15 * 60
OI_MIN_SAMPLE_AGE = 60
MTF_BONUS = 5

EXCLUDE_SYMBOLS = {"USDC/USDT", "USDT/USDT", "BUSD/USDT", "TUSD/USDT", "DAI/USDT", "FDUSD/USDT"}

# ================== ESTADO EN MEMORIA ==================
price_history: Dict[str, Deque[Tuple[float, float]]] = {}   # symbol -> [(ts, precio)]
oi_history: Dict[str, Deque[Tuple[float, float]]] = {}      # symbol -> [(ts, OI)]
last_alert_time: Dict[str, float] = {}
signal_history: Deque[Dict[str, Any]] = deque(maxlen=1000)
feature_state = {"oi": ENABLE_OI_ANALYSIS, "funding": ENABLE_FUNDING_FILTER}
stats = {"api_errors": 0}
# Diagnóstico: embudo por escaneo y monedas que casi llegan al score mínimo
funnel: Dict[str, int] = {}
near_misses: List[Tuple[float, str]] = []
session: Dict[str, Any] = {"scans": 0, "alerts": 0, "best_score": 0.0, "best_symbol": "-", "last_heartbeat": time.time()}


def bump(key: str) -> None:
    funnel[key] = funnel.get(key, 0) + 1


# ================== EXCHANGE ==================
async def create_exchange() -> ccxt.bingx:
    return ccxt.bingx({
        "apiKey": BINGX_API_KEY or None,
        "secret": BINGX_SECRET or None,
        "enableRateLimit": True,
        "timeout": 15000,
        "options": {"defaultType": "swap"},  # perpetuos
    })


async def fetch_markets_data(exchange: ccxt.bingx) -> Dict[str, Any]:
    try:
        return await exchange.fetch_tickers()
    except Exception as e:
        logger.error(f"Error fetching tickers: {e}")
        return {}


async def fetch_klines(exchange: ccxt.bingx, symbol: str, timeframe: str, limit: int) -> List:
    try:
        return await exchange.fetch_ohlcv(symbol, timeframe, limit=limit) or []
    except Exception as e:
        stats["api_errors"] += 1
        logger.debug(f"Error fetching {timeframe} klines for {symbol}: {e}")
        return []


async def fetch_open_interest(exchange: ccxt.bingx, symbol: str) -> Optional[float]:
    """
    Open Interest actual. Se prefiere la cantidad de contratos (openInterestAmount)
    al valor en USD, porque el valor en USD sube solo por el propio pump (precio)
    aunque no entren posiciones nuevas.
    """
    if not feature_state["oi"]:
        return None
    try:
        oi = await exchange.fetch_open_interest(symbol)
        value = oi.get("openInterestAmount")
        if value is None:
            value = oi.get("openInterestValue")
        return float(value) if value else None
    except ccxt.NotSupported:
        feature_state["oi"] = False
        logger.warning("fetch_open_interest no soportado: análisis de OI desactivado")
        return None
    except Exception as e:
        stats["api_errors"] += 1
        logger.debug(f"Error fetching OI for {symbol}: {e}")
        return None


async def fetch_funding_rate(exchange: ccxt.bingx, symbol: str) -> Optional[float]:
    if not feature_state["funding"]:
        return None
    try:
        funding = await exchange.fetch_funding_rate(symbol)
        rate = funding.get("fundingRate")
        return float(rate) if rate is not None else None
    except ccxt.NotSupported:
        feature_state["funding"] = False
        logger.warning("fetch_funding_rate no soportado: filtro de funding desactivado")
        return None
    except Exception as e:
        stats["api_errors"] += 1
        logger.debug(f"Error fetching funding for {symbol}: {e}")
        return None


async def _none() -> None:
    return None


# ================== UTILIDADES ==================
def is_valid_symbol(symbol: str) -> bool:
    # En perpetuos ccxt devuelve símbolos tipo "BTC/USDT:USDT"
    pair = symbol.split(":")[0]
    if not pair.endswith("/USDT"):
        return False
    if pair in EXCLUDE_SYMBOLS:
        return False
    base = pair.split("/")[0]
    if len(base) > 12 or any(c in base for c in ["-", "_"]):
        return False
    return True


def safe_float(value: Any) -> float:
    try:
        return float(value) if value is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


def pct(new: float, old: float) -> float:
    return (new - old) / old * 100 if old > 0 else 0.0


def snapshot_change(hist: Deque[Tuple[float, float]], now: float, window_s: float) -> float:
    """Cambio de precio (%) entre ahora y la muestra más antigua dentro de la ventana."""
    if len(hist) < 2:
        return 0.0
    for ts, price in hist:
        if now - ts <= window_s:
            return pct(hist[-1][1], price)
    return 0.0


def prescreen_heat(pct_24h: float, snap_5m: float) -> float:
    """Pre-filtro barato (sin llamadas a la API): qué tan 'caliente' está una moneda."""
    h24 = pct_24h / MIN_PRICE_CHANGE_24H if MIN_PRICE_CHANGE_24H > 0 else 0.0
    h5 = snap_5m / MIN_PRICE_CHANGE_5M if MIN_PRICE_CHANGE_5M > 0 else 0.0
    return max(h24, h5)


def update_oi_change(symbol: str, now: float, oi_now: float) -> Optional[float]:
    """
    Cambio de OI (%) frente a la muestra más antigua dentro de OI_WINDOW_MINUTES.
    La primera vez que se ve una moneda no hay base -> None.
    """
    hist = oi_history.setdefault(symbol, deque())
    window = OI_WINDOW_MINUTES * 60
    while hist and now - hist[0][0] > window:
        hist.popleft()

    change = None
    if hist and hist[0][1] > 0 and now - hist[0][0] >= OI_MIN_SAMPLE_AGE:
        change = pct(oi_now, hist[0][1])
    hist.append((now, oi_now))
    return change


# ================== ANÁLISIS ==================
def _clean_klines(klines: List) -> List:
    return [k for k in klines if k and len(k) >= 6 and all(v is not None for v in k[1:6])]


def analyze_klines(klines: List) -> Dict[str, Any]:
    """Analiza klines de 5m: cambios, aceleración, volumen, fase, agotamiento, continuidad."""
    klines = _clean_klines(klines)
    if len(klines) < 14:
        return {"valid": False}

    opens = np.array([float(k[1]) for k in klines])
    highs = np.array([float(k[2]) for k in klines])
    closes = np.array([float(k[4]) for k in klines])
    volumes = np.array([float(k[5]) for k in klines])

    # 1. Cambios de precio (cada vela = 5m)
    change_5m = pct(closes[-1], closes[-2])
    change_15m = pct(closes[-1], closes[-4])
    change_30m = pct(closes[-1], closes[-7])
    change_1h = pct(closes[-1], closes[-13])

    # 2. Aceleración: retorno medio de las últimas 3 velas vs las 3 anteriores
    rets = np.diff(closes[-10:]) / closes[-10:-1]
    acceleration = float(np.mean(rets[-3:]) - np.mean(rets[-6:-3]))

    # 3. Volumen relativo: mejor de las 2 últimas velas (la actual está incompleta)
    #    frente a la mediana histórica (la mediana no se distorsiona con picos)
    baseline = float(np.median(volumes[:-3]))
    if baseline <= 0:
        baseline = float(np.mean(volumes[:-3]))
    recent_volume = float(max(volumes[-2], volumes[-1]))
    volume_ratio = recent_volume / baseline if baseline > 0 else 1.0

    # 4. Fase del pump
    price_trend = pct(closes[-1], closes[-5])
    if price_trend > 2 and volume_ratio > 2:
        phase = "ACCELERATION"
    elif price_trend > 0.5 and volume_ratio > 1.5:
        phase = "INITIATION"
    elif price_trend < 0.5 and volume_ratio > 3:
        phase = "EXHAUSTION"
    else:
        phase = "UNKNOWN"

    # 5. Vela de agotamiento: mecha superior larga (con mínimo para ignorar dojis)
    body = abs(closes[-1] - opens[-1])
    upper_wick = highs[-1] - max(opens[-1], closes[-1])
    exhaustion_candle = bool(upper_wick > max(body * 2, closes[-1] * 0.002))

    # 6. Continuidad: % de velas alcistas en las últimas 10
    continuity = float(np.sum(closes[-10:] > opens[-10:])) / 10

    # 7. Liquidez real: volumen en USD de la última hora (12 velas de 5m)
    usd_volume_1h = float(np.sum(volumes[-12:] * closes[-12:]))

    return {
        "valid": True,
        "change_5m": change_5m,
        "change_15m": change_15m,
        "change_30m": change_30m,
        "change_1h": change_1h,
        "acceleration": acceleration,
        "volume_ratio": volume_ratio,
        "phase": phase,
        "exhaustion_candle": exhaustion_candle,
        "continuity": continuity,
        "usd_volume_1h": usd_volume_1h,
    }


def analyze_1h(klines: List) -> Dict[str, Any]:
    """
    Confirmación multi-timeframe + métricas de estructura:
    - Drawdown desde máximo reciente (mean-reversion / post-dump)
    - % subido desde el mínimo de las últimas 24h (estilo PumpGlass)
    - Consolidación post-dump
    """
    klines = _clean_klines(klines)
    if len(klines) < 4:
        return {"valid": False}

    last3 = klines[-3:]
    greens = sum(1 for k in last3 if float(k[4]) > float(k[1]))
    cur = klines[-1]
    current_price = float(cur[4])

    # --- Drawdown desde máximo de lookback ---
    lookback = min(len(klines), max(6, DRAWDOWN_LOOKBACK_HOURS))
    recent = klines[-lookback:]
    highs = [float(k[2]) for k in recent]
    max_high = max(highs) if highs else current_price
    drawdown_pct = ((max_high - current_price) / max_high * 100) if max_high > 0 else 0.0

    # Consolidación: rango estrecho tras caída
    consolidating = False
    if len(recent) >= 12 and drawdown_pct >= MIN_DRAWDOWN_PCT * 0.7:
        last_12_closes = [float(k[4]) for k in recent[-12:]]
        range_pct = (max(last_12_closes) - min(last_12_closes)) / current_price * 100 if current_price > 0 else 100
        consolidating = range_pct < 12.0

    # --- % desde mínimo de 24h (estilo PumpGlass) ---
    # Usamos las últimas 24 velas de 1h
    window_24h = klines[-min(len(klines), 24):]
    lows_24h = [float(k[3]) for k in window_24h]
    low_24h = min(lows_24h) if lows_24h else current_price
    from_low_24h_pct = ((current_price - low_24h) / low_24h * 100) if low_24h > 0 else 0.0

    return {
        "valid": True,
        "current_green": float(cur[4]) > float(cur[1]),
        "green_last3": greens,
        "drawdown_pct": drawdown_pct,
        "consolidating": consolidating,
        "max_high": max_high,
        "from_low_24h_pct": from_low_24h_pct,
        "low_24h": low_24h,
    }


def calculate_conviction_score(
    ticker: Dict,
    ka: Dict[str, Any],
    oi_change_pct: Optional[float],
    funding_rate: Optional[float],
    tf1h: Optional[Dict[str, Any]] = None,
) -> Tuple[float, List[str]]:
    """
    Score 0-100. Incluye:
    - Momentum clásico (precio, volumen, aceleración)
    - OI + Funding
    - Mean-reversion / Post-dump (TAIKO)
    - % desde mínimo 24h (estilo PumpGlass)
    """
    score = 0.0
    reasons: List[str] = []

    percentage = safe_float(ticker.get("percentage"))
    quote_volume = safe_float(ticker.get("quoteVolume"))

    # 1. Cambio 24h (máx 20)
    if percentage >= MIN_PRICE_CHANGE_24H * 5 / 3:
        score += 20
        reasons.append(f"24h +{percentage:.1f}% (muy fuerte)")
    elif percentage >= MIN_PRICE_CHANGE_24H * 4 / 3:
        score += 15
        reasons.append(f"24h +{percentage:.1f}%")
    elif percentage >= MIN_PRICE_CHANGE_24H:
        score += 10
        reasons.append(f"24h +{percentage:.1f}%")

    # 2. Cambio corto plazo desde klines (máx 15)
    c5, c15, c1h = ka["change_5m"], ka["change_15m"], ka["change_1h"]
    if c5 >= MIN_PRICE_CHANGE_5M * 5 / 3:
        score += 15
        reasons.append(f"5m +{c5:.1f}% (explosivo)")
    elif c5 >= MIN_PRICE_CHANGE_5M:
        score += 10
        reasons.append(f"5m +{c5:.1f}%")
    elif max(c15, c1h) >= MIN_PRICE_CHANGE_1H:
        score += 8
        if c15 >= c1h:
            reasons.append(f"15m +{c15:.1f}%")
        else:
            reasons.append(f"1h +{c1h:.1f}%")

    # 3. Volumen (máx 15)
    vr = ka["volume_ratio"]
    if vr >= VOLUME_SPIKE_MULTIPLIER * 2:
        score += 15
        reasons.append(f"Vol x{vr:.1f} (masivo)")
    elif vr >= VOLUME_SPIKE_MULTIPLIER * 1.2:
        score += 12
        reasons.append(f"Vol x{vr:.1f}")
    elif vr >= VOLUME_SPIKE_MULTIPLIER * 0.8:
        score += 8
        reasons.append(f"Vol x{vr:.1f}")

    # 4. Open Interest (máx 15)
    if oi_change_pct is not None:
        m = MIN_OI_CHANGE_PCT
        if oi_change_pct >= m * 3:
            score += 15
            reasons.append(f"OI +{oi_change_pct:.1f}% (nuevas posiciones)")
        elif oi_change_pct >= m * 2:
            score += 12
            reasons.append(f"OI +{oi_change_pct:.1f}%")
        elif oi_change_pct >= m:
            score += 8
            reasons.append(f"OI +{oi_change_pct:.1f}%")
        elif oi_change_pct <= -m:
            score -= 5
            reasons.append(f"OI {oi_change_pct:.1f}% (cerrando posiciones)")

    # 5. Funding rate
    funding_pct = None
    if funding_rate is not None:
        funding_pct = funding_rate * 100
        if funding_pct > MAX_FUNDING_RATE:
            score -= 15
            reasons.append(f"Funding {funding_pct:+.3f}% (⚠️ extremo, posible reversión)")
        elif funding_pct > MAX_FUNDING_RATE * 0.6:
            score -= 8
            reasons.append(f"Funding {funding_pct:+.3f}% (alto)")
        elif funding_pct < -0.01:
            score += 5
            reasons.append(f"Funding {funding_pct:+.3f}% (shorts pagando)")

    # 6. Fase del pump (máx 10)
    phase = ka["phase"]
    if phase == "ACCELERATION":
        score += 10
        reasons.append("Fase: Aceleración 🚀")
    elif phase == "INITIATION":
        score += 7
        reasons.append("Fase: Inicio")
    elif phase == "EXHAUSTION":
        score -= 10
        reasons.append("Fase: Agotamiento ⚠️")

    # 7. Aceleración (máx 10)
    if ka["acceleration"] > 0.001:
        score += 10
        reasons.append("Aceleración positiva")
    elif ka["acceleration"] > 0.0005:
        score += 5
        reasons.append("Aceleración moderada")

    # 8. Continuidad (máx 5)
    if ka["continuity"] >= 0.8:
        score += 5
        reasons.append(f"Continuidad {ka['continuity'] * 100:.0f}%")
    elif ka["continuity"] >= 0.6:
        score += 3
        reasons.append(f"Continuidad {ka['continuity'] * 100:.0f}%")

    # 9. Vela de agotamiento
    if ka["exhaustion_candle"]:
        score -= 8
        reasons.append("Vela de agotamiento detectada ⚠️")

    # 10. Liquidez alta
    if quote_volume >= 1_000_000:
        score += 5
        reasons.append(f"Liquidez alta (${quote_volume / 1_000_000:.1f}M)")

    # 11. % desde mínimo 24h (estilo PumpGlass) + Mean-reversion
    if tf1h and tf1h.get("valid"):
        from_low = tf1h.get("from_low_24h_pct", 0.0)
        dd = tf1h.get("drawdown_pct", 0.0)
        consolidating = tf1h.get("consolidating", False)
        short_term_up = max(c5, c15, c1h) > 0.5

        # --- Bonus desde mínimo 24h (PumpGlass) ---
        if from_low >= MIN_FROM_LOW_24H_PCT * 2.5:
            pts = min(12.0, FROM_LOW_24H_BONUS)
            score += pts
            reasons.append(f"Desde low 24h +{from_low:.1f}% (fuerte) (+{pts:.0f})")
        elif from_low >= MIN_FROM_LOW_24H_PCT * 1.5:
            pts = min(8.0, FROM_LOW_24H_BONUS * 0.7)
            score += pts
            reasons.append(f"Desde low 24h +{from_low:.1f}% (+{pts:.0f})")
        elif from_low >= MIN_FROM_LOW_24H_PCT:
            pts = min(5.0, FROM_LOW_24H_BONUS * 0.4)
            score += pts
            reasons.append(f"Desde low 24h +{from_low:.1f}% (+{pts:.0f})")

        # Penalizar si ya está muy extendido desde el low (llega tarde)
        if from_low >= 70:
            score -= 10
            reasons.append(f"Ya muy extendido desde low 24h (+{from_low:.0f}%) ⚠️")

        # --- Mean-reversion / Post-dump (TAIKO) ---
        if ENABLE_MEAN_REVERSION:
            mr_points = 0.0
            mr_reasons: List[str] = []

            if dd >= MIN_DRAWDOWN_PCT:
                mr_points += 8
                mr_reasons.append(f"Drawdown reciente -{dd:.1f}%")
            elif dd >= MIN_DRAWDOWN_PCT * 0.7:
                mr_points += 4
                mr_reasons.append(f"Drawdown moderado -{dd:.1f}%")

            if consolidating and dd >= MIN_DRAWDOWN_PCT * 0.6:
                mr_points += 5
                mr_reasons.append("Consolidación post-dump")

            if short_term_up and dd >= MIN_DRAWDOWN_PCT * 0.6:
                mr_points += 3
                mr_reasons.append("Inicio de rebote desde zona baja")

            if (oi_change_pct is not None and oi_change_pct >= MIN_OI_CHANGE_PCT
                    and funding_pct is not None and funding_pct < -0.005
                    and dd >= MIN_DRAWDOWN_PCT * 0.7):
                mr_points += 6
                mr_reasons.append("Short-squeeze setup (OI↑ + funding neg)")

            if mr_points > 0:
                bonus = min(mr_points, MEAN_REVERSION_BONUS)
                score += bonus
                reasons.append(f"📉 Mean-reversion / Post-dump (+{bonus:.0f})")
                reasons.extend(mr_reasons)

    return score, reasons


def apply_multi_tf(score: float, reasons: List[str], ka: Dict[str, Any], tf1h: Dict[str, Any]) -> float:
    """Ajusta el score (±5) según si la vela de 1h confirma el movimiento."""
    if not tf1h.get("valid"):
        return score
    if tf1h["current_green"] and tf1h["green_last3"] >= 2:
        reasons.append("Confirmación 1h alcista ✅")
        return score + MTF_BONUS
    if not tf1h["current_green"] and ka["change_5m"] >= MIN_PRICE_CHANGE_5M:
        reasons.append("1h no confirma (vela roja) ⚠️")
        return score - MTF_BONUS
    return score


def signal_type_for(score: float) -> str:
    if score >= 80:
        return "ULTRA_HIGH_CONVICTION"
    if score >= 70:
        return "HIGH_CONVICTION"
    if score >= 60:
        return "MEDIUM_CONVICTION"
    return "LOW_CONVICTION"


async def detect_pump(
    exchange: ccxt.bingx,
    symbol: str,
    ticker: Dict,
    semaphore: asyncio.Semaphore,
    now: float,
) -> Optional[Dict]:
    """Pipeline por etapas: cada etapa solo se ejecuta si la anterior lo justifica (ahorra llamadas)."""
    try:
        last = safe_float(ticker.get("last"))
        quote_volume = safe_float(ticker.get("quoteVolume"))
        percentage = safe_float(ticker.get("percentage"))

        # Etapa 1: klines 5m + Open Interest (en paralelo)
        async with semaphore:
            klines_5m, oi_now = await asyncio.gather(
                fetch_klines(exchange, symbol, "5m", 50),
                fetch_open_interest(exchange, symbol) if feature_state["oi"] else _none(),
            )
        ka = analyze_klines(klines_5m)
        if not ka["valid"]:
            bump("5_sin_klines")
            return None

        oi_change_pct = update_oi_change(symbol, now, oi_now) if oi_now else None

        # Etapa 2: filtros duros
        if ka["usd_volume_1h"] < MIN_LIQUIDITY_USD:
            bump("6_poca_liquidez_1h")
            return None
        if not (
            percentage >= MIN_PRICE_CHANGE_24H
            or ka["change_5m"] >= MIN_PRICE_CHANGE_5M
            or max(ka["change_15m"], ka["change_1h"]) >= MIN_PRICE_CHANGE_1H
        ):
            bump("7_sin_movimiento")
            return None  # sin movimiento de precio suficiente: no es un pump

        # Etapa 3: funding rate
        funding_rate = None
        if feature_state["funding"]:
            async with semaphore:
                funding_rate = await fetch_funding_rate(exchange, symbol)

        # Etapa 4: klines 1h → multi-TF + drawdown + % desde low 24h
        tf1h: Dict[str, Any] = {"valid": False}
        need_1h = ENABLE_MULTI_TF or ENABLE_MEAN_REVERSION
        if need_1h:
            async with semaphore:
                limit_1h = max(24, DRAWDOWN_LOOKBACK_HOURS + 6) if ENABLE_MEAN_REVERSION else 24
                klines_1h = await fetch_klines(exchange, symbol, "1h", limit_1h)
            tf1h = analyze_1h(klines_1h)

        score, reasons = calculate_conviction_score(
            ticker, ka, oi_change_pct, funding_rate, tf1h=tf1h
        )

        if ENABLE_MULTI_TF and tf1h.get("valid"):
            score = apply_multi_tf(score, reasons, ka, tf1h)

        # Etiquetar fase POST_DUMP si aplica
        phase = ka["phase"]
        if (ENABLE_MEAN_REVERSION and tf1h.get("valid")
                and tf1h.get("drawdown_pct", 0) >= MIN_DRAWDOWN_PCT
                and phase in ("INITIATION", "ACCELERATION", "UNKNOWN")):
            phase = "POST_DUMP"

        score = max(0.0, min(100.0, score))
        near_misses.append((score, symbol))
        if score > session["best_score"]:
            session["best_score"], session["best_symbol"] = score, symbol.split(":")[0]
        if score < MIN_SCORE_CONVICTION:
            bump("8_score_bajo")
            return None
        bump("9_senal")

        return {
            "symbol": symbol,
            "price": last,
            "change_24h": percentage,
            "change_5m": ka["change_5m"],
            "change_15m": ka["change_15m"],
            "change_1h": ka["change_1h"],
            "volume_24h": quote_volume,
            "volume_ratio": ka["volume_ratio"],
            "oi_change_pct": oi_change_pct,
            "funding_rate": funding_rate,
            "signal_type": signal_type_for(score),
            "conviction_score": score,
            "reasons": reasons,
            "phase": phase,
            "drawdown_pct": tf1h.get("drawdown_pct") if tf1h.get("valid") else None,
            "from_low_24h_pct": tf1h.get("from_low_24h_pct") if tf1h.get("valid") else None,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    except Exception as e:
        logger.warning(f"Error analizando {symbol}: {e}")
        return None


# ================== TELEGRAM ==================
def format_alert(signal: Dict) -> str:
    score = signal["conviction_score"]
    pair = signal["symbol"].split(":")[0]

    if score >= 80:
        emoji = "🚀🚀"
    elif score >= 70:
        emoji = "🚀"
    elif score >= 60:
        emoji = "⚡"
    else:
        emoji = "📊"

    filled = int(score / 10)
    score_bar = "█" * filled + "░" * (10 - filled)

    text = (
        f"{emoji} *PUMP DETECTED* {emoji}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"*Pair:* `{pair}`\n"
        f"*Price:* `${signal['price']:.6g}`\n\n"
        f"*📊 Conviction Score:* `{score:.0f}/100`\n"
        f"`{score_bar}`\n\n"
        f"*📈 Price Changes:*\n"
        f"  • 5m: `{signal['change_5m']:+.2f}%`\n"
        f"  • 15m: `{signal['change_15m']:+.2f}%`\n"
        f"  • 1h: `{signal['change_1h']:+.2f}%`\n"
        f"  • 24h: `{signal['change_24h']:+.2f}%`\n\n"
        f"*📊 Volume:* `${signal['volume_24h']:,.0f}` (x{signal['volume_ratio']:.1f})\n"
    )

    if signal.get("oi_change_pct") is not None:
        text += f"*📈 Open Interest:* `{signal['oi_change_pct']:+.2f}%`\n"
    if signal.get("funding_rate") is not None:
        text += f"*💸 Funding Rate:* `{signal['funding_rate'] * 100:+.4f}%`\n"
    if signal.get("from_low_24h_pct") is not None:
        text += f"*🟢 Desde low 24h:* `+{signal['from_low_24h_pct']:.1f}%`\n"
    if signal.get("drawdown_pct") is not None and signal["drawdown_pct"] >= 10:
        text += f"*📉 Drawdown reciente:* `-{signal['drawdown_pct']:.1f}%`\n"

    text += (
        f"\n*🎯 Phase:* `{signal['phase']}`\n"
        f"*🏷️ Type:* `{signal['signal_type']}`\n\n"
        f"*✅ Reasons:*\n"
    )
    for reason in signal["reasons"][:12]:
        text += f"  • {reason}\n"

    text += (
        f"\n_Time (UTC):_ `{signal['timestamp'][:19]}`\n"
        f"Exchange: BingX Perpetual\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"⚠️ _No es consejo financiero. Haz tu propio análisis._"
    )
    return text


async def send_message_safe(bot: Bot, text: str) -> bool:
    """Envía con Markdown; si Telegram rechaza el formato, reenvía en texto plano. Reintenta ante rate limit."""
    for attempt in range(2):
        try:
            try:
                await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=text, parse_mode=ParseMode.MARKDOWN)
            except BadRequest as e:
                msg = str(e).lower()
                if "parse" not in msg and "entit" not in msg:
                    # chat no encontrado, bot expulsado, etc.: reintentar en plano no sirve
                    logger.error(f"Telegram rechazó el mensaje ({e}). Revisa TELEGRAM_CHAT_ID y que el bot esté en el chat")
                    return False
                logger.warning(f"Markdown rechazado ({e}); reenviando como texto plano")
                plain = text.replace("*", "").replace("`", "")
                await bot.send_message(chat_id=TELEGRAM_CHAT_ID, text=plain)
            return True
        except RetryAfter as e:
            logger.warning(f"Telegram rate limit: esperando {e.retry_after}s")
            await asyncio.sleep(float(e.retry_after) + 1)
        except Exception as e:
            logger.error(f"Failed to send Telegram message: {e}")
            return False
    return False


async def send_telegram_alert(bot: Bot, signal: Dict) -> bool:
    ok = await send_message_safe(bot, format_alert(signal))
    if ok:
        logger.info(f"Alert sent for {signal['symbol']} (score: {signal['conviction_score']:.0f})")
    return ok


# ================== ESCANEO ==================
async def maybe_heartbeat(bot: Bot) -> None:
    if HEARTBEAT_MINUTES <= 0:
        return
    now = time.time()
    if now - session["last_heartbeat"] < HEARTBEAT_MINUTES * 60:
        return
    session["last_heartbeat"] = now
    text = (
        f"💓 *Bot activo* | escaneos: {session['scans']} | alertas: {session['alerts']}\n"
        f"Mejor score en el periodo: {session['best_score']:.0f} ({session['best_symbol']}) "
        f"| mínimo para alertar: {MIN_SCORE_CONVICTION:.0f}"
    )
    await send_message_safe(bot, text)
    session["best_score"], session["best_symbol"] = 0.0, "-"


async def scan_and_alert(exchange: ccxt.bingx, bot: Bot, semaphore: asyncio.Semaphore):
    tickers = await fetch_markets_data(exchange)
    if not tickers:
        return

    now = time.time()
    stats["api_errors"] = 0
    funnel.clear()
    near_misses.clear()
    session["scans"] += 1
    markets = 0
    candidates: List[Tuple[float, str, Dict]] = []

    # Fase barata: solo tickers (sin llamadas extra). Elige qué monedas merecen análisis a fondo.
    for symbol, ticker in tickers.items():
        if not is_valid_symbol(symbol):
            continue
        last = safe_float(ticker.get("last"))
        if last <= 0:
            continue
        markets += 1

        hist = price_history.setdefault(symbol, deque())
        hist.append((now, last))
        while hist and now - hist[0][0] > PRICE_HISTORY_SECONDS:
            hist.popleft()

        if safe_float(ticker.get("quoteVolume")) < MIN_24H_VOLUME_USD:
            bump("1_vol24h_bajo")
            continue
        if now - last_alert_time.get(symbol, 0) < COOLDOWN_MINUTES * 60:
            bump("2_en_cooldown")
            continue

        heat = prescreen_heat(safe_float(ticker.get("percentage")), snapshot_change(hist, now, 300))
        if heat >= PRESCREEN_FACTOR:
            candidates.append((heat, symbol, ticker))
        else:
            bump("3_sin_calor")

    candidates.sort(key=lambda c: c[0], reverse=True)
    candidates = candidates[:MAX_CANDIDATES_PER_SCAN]

    # Fase profunda: klines + OI + funding + multi-timeframe solo para los candidatos
    results = await asyncio.gather(
        *(detect_pump(exchange, sym, tk, semaphore, now) for _, sym, tk in candidates),
        return_exceptions=True,
    )
    signals = [r for r in results if isinstance(r, dict)]
    signals.sort(key=lambda s: s["conviction_score"], reverse=True)

    alerts_sent = 0
    for signal in signals:
        if await send_telegram_alert(bot, signal):
            last_alert_time[signal["symbol"]] = time.time()
            signal_history.append(signal)
            alerts_sent += 1
            session["alerts"] += 1
        await asyncio.sleep(0.3)  # evita rate limits de Telegram

    logger.info(
        f"Scan complete. Markets: {markets} | Candidates: {len(candidates)} | "
        f"Signals: {len(signals)} | Alerts: {alerts_sent} | API errors: {stats['api_errors']}"
    )
    logger.info(f"Embudo: {dict(sorted(funnel.items()))}")
    if near_misses:
        top = sorted(near_misses, reverse=True)[:5]
        logger.info(f"Más cerca del mínimo ({MIN_SCORE_CONVICTION:.0f}): "
                    + ", ".join(f"{s.split('/')[0]} {sc:.0f}" for sc, s in top))
    await maybe_heartbeat(bot)


async def main():
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        logger.error("TELEGRAM_TOKEN and TELEGRAM_CHAT_ID are required!")
        return

    bot = Bot(token=TELEGRAM_TOKEN)
    exchange = await create_exchange()
    semaphore = asyncio.Semaphore(max(1, API_CONCURRENCY))

    logger.info("Starting BingX Pump Detection Bot v2.3...")
    logger.info(
        f"Thresholds -> 24h: {MIN_PRICE_CHANGE_24H}% | 5m: {MIN_PRICE_CHANGE_5M}% | "
        f"1h: {MIN_PRICE_CHANGE_1H}% | Vol x{VOLUME_SPIKE_MULTIPLIER} | Min score: {MIN_SCORE_CONVICTION}"
    )
    logger.info(
        f"Features -> OI: {ENABLE_OI_ANALYSIS} | Funding: {ENABLE_FUNDING_FILTER} | "
        f"Multi-TF: {ENABLE_MULTI_TF} | Mean-Reversion: {ENABLE_MEAN_REVERSION}"
    )
    if ENABLE_MEAN_REVERSION:
        logger.info(
            f"Mean-Reversion -> Min DD: {MIN_DRAWDOWN_PCT}% | Lookback: {DRAWDOWN_LOOKBACK_HOURS}h | "
            f"From-low-24h bonus max: {FROM_LOW_24H_BONUS}"
        )

    start_text = (
        "🤖 *BingX Pump Bot v2.3* started!\n\n"
        "📊 *Features enabled:*\n"
        f"  • Open Interest Analysis: {'✅' if ENABLE_OI_ANALYSIS else '❌'}\n"
        f"  • Funding Rate Filter: {'✅' if ENABLE_FUNDING_FILTER else '❌'}\n"
        f"  • Multi-Timeframe (1h): {'✅' if ENABLE_MULTI_TF else '❌'}\n"
        f"  • Mean-Reversion / Post-Dump: {'✅' if ENABLE_MEAN_REVERSION else '❌'}\n"
        f"  • % desde low 24h (PumpGlass style): ✅\n"
        f"  • Min Conviction Score: {MIN_SCORE_CONVICTION:.0f}/100\n"
        f"  • Scan Interval: {SCAN_INTERVAL_SECONDS}s\n\n"
        "Estrategia: momentum fresco + post-dump (TAIKO) + desde mínimo 24h.\n"
        "Monitoring perpetual futures..."
    )
    if not await send_message_safe(bot, start_text):
        logger.error("Telegram connection failed")
        await exchange.close()
        return

    try:
        while True:
            try:
                await scan_and_alert(exchange, bot, semaphore)
            except Exception as e:
                logger.error(f"Scan error: {e}")
            await asyncio.sleep(SCAN_INTERVAL_SECONDS)
    finally:
        await exchange.close()


if __name__ == "__main__":
    asyncio.run(main())
