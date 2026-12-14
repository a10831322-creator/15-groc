# 🚀 BingX Pump Detection Bot v2.1

Bot que detecta pumps en **BingX Perpetual Futures** con análisis multi-factor y un **score de convicción 0-100**, y envía las señales a **Telegram**. Diseñado para desplegarse en **Railway**.

## 🆕 Novedades v2.1 (Mean-Reversion)

- ✅ **Klines reales** (5m) en lugar de comparar snapshots: cambio 5m / 15m / 30m / 1h exactos
- ✅ **Open Interest**: detecta si el pump viene de posiciones nuevas
- ✅ **Filtro de Funding Rate**: penaliza funding extremo (riesgo de reversión)
- ✅ **Fases del pump**: Inicio / Aceleración / Agotamiento
- ✅ **Aceleración**: velocidad de cambio del precio
- ✅ **Velas de agotamiento**: mechas superiores largas
- ✅ **Continuidad**: % de velas alcistas recientes
- ✅ **Confirmación multi-timeframe** con velas de 1h
- ✅ **Score de convicción** 0-100 con tipo de señal
- ✅ **Pre-filtro barato**: solo analiza a fondo las monedas "calientes", para no saturar la API de BingX
- ✅ **Mean-Reversion / Post-Dump (patrón TAIKO)**: detecta caídas fuertes recientes + consolidación + OI subiendo + funding negativo y suma bonus de convicción
- ✅ Fase nueva `POST_DUMP` cuando el movimiento nace desde un dump reciente
- ✅ Todos los umbrales son configurables por variables de entorno

## ⚙️ Cómo funciona

Cada escaneo tiene dos fases:

1. **Fase barata** (1 sola petición): descarga todos los tickers, aplica filtros de símbolo y volumen 24h, y elige hasta `MAX_CANDIDATES_PER_SCAN` monedas "calientes" (las que ya suben en 24h o aceleran respecto a los últimos minutos).
2. **Fase profunda** (solo candidatos): klines 5m + Open Interest → filtros duros → funding rate → score → confirmación en 1h. Cada etapa solo se ejecuta si la anterior lo justifica.

Una moneda necesita **al menos un movimiento de precio** que supere sus umbrales (24h, 5m o 15m/1h) para poder ser señal; el resto de factores solo suman o restan al score.

## 🎯 Sistema de convicción

| Factor | Puntos |
|--------|--------|
| Cambio 24h | hasta +20 |
| Cambio corto plazo (5m, o 15m/1h) | hasta +15 |
| Volumen relativo (vs. mediana de las últimas velas) | hasta +15 |
| Open Interest | +15 / −5 |
| Funding rate | +5 / −8 / −15 |
| Fase del pump | +10 / −10 (agotamiento) |
| Aceleración | hasta +10 |
| Continuidad | hasta +5 |
| Vela de agotamiento | −8 |
| Liquidez alta (24h ≥ $1M) | +5 |
| Confirmación multi-timeframe (1h) | ±5 |

El resultado se limita a 0-100. Los tramos de puntos escalan con tus umbrales (`MIN_PRICE_CHANGE_24H`, `MIN_PRICE_CHANGE_5M`, `VOLUME_SPIKE_MULTIPLIER`, `MIN_OI_CHANGE_PCT`), así que cambiar un umbral cambia de verdad el comportamiento.

| Tipo | Score |
|------|-------|
| 🚀🚀 `ULTRA_HIGH_CONVICTION` | 80-100 |
| 🚀 `HIGH_CONVICTION` | 70-79 |
| ⚡ `MEDIUM_CONVICTION` | 60-69 |
| 📊 `LOW_CONVICTION` | < 60 (solo se envía si bajas `MIN_SCORE_CONVICTION`) |


## 📉 Mean-Reversion / Post-Dump (patrón TAIKO)

El bot incorpora la investigación de los pumps más fuertes (ej. TAIKO):

1. **Caída fuerte reciente** (drawdown ≥ `MIN_DRAWDOWN_PCT` desde el máximo de las últimas `DRAWDOWN_LOOKBACK_HOURS` horas)
2. **Consolidación** o inicio de rebote (rango estrecho o primeras velas alcistas)
3. **Open Interest subiendo** (entran posiciones nuevas)
4. **Funding negativo** (shorts pagando → combustible para short-squeeze)

Cuando se cumplen, el score recibe un **bonus** (hasta `MEAN_REVERSION_BONUS` puntos) y la fase puede etiquetarse como `POST_DUMP`.

Esto permite capturar tanto:
- Pumps de momentum puro (ya subiendo fuerte)
- Rebotes desde dumps (mean-reversion / short-squeeze)

| Variable | Default | Descripción |
|----------|---------|-------------|
| `ENABLE_MEAN_REVERSION` | true | Activa el módulo |
| `MIN_DRAWDOWN_PCT` | 20.0 | Caída mínima (%) para considerar dump |
| `DRAWDOWN_LOOKBACK_HOURS` | 72 | Ventana para medir el máximo reciente |
| `MEAN_REVERSION_BONUS` | 18.0 | Puntos máximos del bonus |

## 📩 Ejemplo de alerta

```
🚀🚀 PUMP DETECTED 🚀🚀
━━━━━━━━━━━━━━━━━━━━
Pair: WIF/USDT
Price: $2.45

📊 Conviction Score: 85/100
████████░░

📈 Price Changes:
  • 5m: +4.20%
  • 15m: +8.50%
  • 1h: +12.30%
  • 24h: +28.50%

📊 Volume: $2,450,000 (x4.2)
📈 Open Interest: +12.50%
💸 Funding Rate: -0.0234%

🎯 Phase: ACCELERATION
🏷️ Type: ULTRA_HIGH_CONVICTION

✅ Reasons:
  • 24h +28.5% (muy fuerte)
  • 5m +4.2%
  • Vol x4.2 (masivo)
  • OI +12.5%
  • Funding -0.023% (shorts pagando)
  • Fase: Aceleración 🚀
  • Aceleración positiva
  • Continuidad 80%
  • Confirmación 1h alcista ✅

Time (UTC): 2026-12-14T15:23:45
Exchange: BingX Perpetual
━━━━━━━━━━━━━━━━━━━━
⚠️ No es consejo financiero.
```

## 🔧 Variables de entorno

| Variable | Descripción | Default | Obligatoria |
|----------|-------------|---------|-------------|
| `TELEGRAM_TOKEN` | Token del bot (@BotFather) | - | Sí |
| `TELEGRAM_CHAT_ID` | ID del chat o grupo | - | Sí |
| `BINGX_API_KEY` / `BINGX_SECRET` | Credenciales BingX (no hacen falta para datos públicos) | - | No |
| `MIN_PRICE_CHANGE_24H` | % mínimo en 24h | 15.0 | No |
| `MIN_PRICE_CHANGE_5M` | % mínimo en 5m | 3.0 | No |
| `MIN_PRICE_CHANGE_1H` | % mínimo en 15m/1h | 8.0 | No |
| `VOLUME_SPIKE_MULTIPLIER` | Multiplicador de volumen | 2.5 | No |
| `MIN_24H_VOLUME_USD` | Volumen mínimo 24h (USD) | 300000 | No |
| `MIN_LIQUIDITY_USD` | Volumen mínimo operado en la última hora (USD) | 25000 | No |
| `MIN_SCORE_CONVICTION` | Score mínimo para alertar | 60 | No |
| `MAX_FUNDING_RATE` | Funding máximo en % (0.05 = 0.05%) | 0.05 | No |
| `MIN_OI_CHANGE_PCT` | Cambio de OI (%) que cuenta como "posiciones nuevas" | 5.0 | No |
| `ENABLE_OI_ANALYSIS` | Activar análisis de Open Interest | true | No |
| `ENABLE_FUNDING_FILTER` | Activar filtro de funding | true | No |
| `ENABLE_MULTI_TF` | Activar confirmación en 1h | true | No |
| `SCAN_INTERVAL_SECONDS` | Segundos entre escaneos | 90 | No |
| `COOLDOWN_MINUTES` | Minutos sin repetir señal de la misma moneda | 45 | No |
| `MAX_CANDIDATES_PER_SCAN` | Monedas analizadas a fondo por escaneo | 30 | No |
| `API_CONCURRENCY` | Peticiones simultáneas a BingX | 5 | No |
| `PRESCREEN_FACTOR` | Pre-filtro: % del umbral 24h/5m para ser candidata | 0.5 | No |
| `OI_WINDOW_MINUTES` | Ventana para medir el cambio de OI | 60 | No |
| `ENABLE_MEAN_REVERSION` | Activar detección post-dump / mean-reversion | true | No |
| `MIN_DRAWDOWN_PCT` | Caída mínima (%) desde máximo reciente | 20.0 | No |
| `DRAWDOWN_LOOKBACK_HOURS` | Horas de lookback para el drawdown | 72 | No |
| `MEAN_REVERSION_BONUS` | Puntos máximos del bonus mean-reversion | 18.0 | No |

## 🚀 Despliegue en Railway

1. Crea una cuenta en [Railway.app](https://railway.app)
2. New Project → Deploy from GitHub
3. En **Variables** pega:

```
TELEGRAM_TOKEN=tu_token_aqui
TELEGRAM_CHAT_ID=tu_chat_id_aqui
MIN_SCORE_CONVICTION=60
MIN_PRICE_CHANGE_24H=15
MIN_PRICE_CHANGE_5M=3
VOLUME_SPIKE_MULTIPLIER=2.5
MIN_24H_VOLUME_USD=300000
ENABLE_OI_ANALYSIS=true
ENABLE_FUNDING_FILTER=true
ENABLE_MULTI_TF=true
SCAN_INTERVAL_SECONDS=90
COOLDOWN_MINUTES=45
```

4. Start Command: `python bot.py` (el `Procfile` ya lo define como `worker`)
5. Deploy

> **Si el build falla** con `No GitHub artifact attestations found for python@...`: asegúrate de que `runtime.txt` contiene `python-3.12` (sin parche concreto) o añade la variable `MISE_PYTHON_GITHUB_ATTESTATIONS=false`.

### Cómo obtener `TELEGRAM_CHAT_ID`
- Habla con @userinfobot o @getidsbot
- O añade el bot a un grupo y usa @RawDataBot

## 💻 Ejecución local

```bash
git clone <tu-repo>
cd bingx-pump-bot
python -m venv venv
source venv/bin/activate   # Windows: venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
# Edita .env con tus tokens
python bot.py
```

## 🎚️ Perfiles recomendados

**Más sensible (más señales):**
```
MIN_SCORE_CONVICTION=50
MIN_PRICE_CHANGE_24H=12
MIN_PRICE_CHANGE_5M=2
VOLUME_SPIKE_MULTIPLIER=2.0
SCAN_INTERVAL_SECONDS=60
```

**Más estricto (menos ruido):**
```
MIN_SCORE_CONVICTION=75
MIN_PRICE_CHANGE_24H=20
MIN_PRICE_CHANGE_5M=5
VOLUME_SPIKE_MULTIPLIER=3.5
MIN_24H_VOLUME_USD=500000
ENABLE_FUNDING_FILTER=true
MAX_FUNDING_RATE=0.03
```

## 📁 Estructura del proyecto

```
bingx-pump-bot/
├── bot.py              # Código principal
├── requirements.txt
├── README.md
├── .env.example
├── .gitignore
├── Procfile            # worker: python bot.py
└── runtime.txt         # python-3.12
```

## ⚠️ Limitaciones

- **Open Interest**: BingX no ofrece OI histórico vía API pública, así que el bot lo mide desde que empieza a seguir una moneda (ventana máx. `OI_WINDOW_MINUTES`). En la primera detección de una moneda no hay dato de OI; aparece a partir del siguiente escaneo.
- La vela de 5m actual está incompleta; por eso el volumen relativo usa la mejor de las dos últimas velas.
- Depende de la API pública de BingX (rate limits). Si ves muchos `API errors` en los logs, baja `MAX_CANDIDATES_PER_SCAN` o `API_CONCURRENCY`.
- El estado (cooldowns, historial de OI y precios) vive en memoria: se reinicia con cada despliegue.
- **No es consejo financiero.** Usa bajo tu propio riesgo.

## 🔮 Mejoras futuras posibles

- Detección de liquidaciones
- Soporte multi-exchange (Binance + Bybit)
- Base de datos para historial de señales y backtesting del score
- Filtro por market cap

---

Hecho para detectar movimientos tempranos con confirmación multi-factor. ¡Éxito con las señales! 🚀
