# BingX Pump Detection Bot

Bot que detecta posibles pumps en **BingX Perpetual Futures** basándose en:

- Cambio de precio 24h ≥ 15% (configurable)
- Aceleración de precio a corto plazo + spike de volumen
- Filtros de liquidez mínima

Envía señales automáticas a **Telegram**.

Diseñado para desplegarse fácilmente en **Railway**.

---

## Características

- Escanea todos los pares USDT de futures en BingX
- Detecta:
  - `STRONG_24H`: +15% o más en 24h
  - `EARLY_PUMP`: fuerte movimiento corto + volumen multiplicado
  - `HIGH_CONVICTION`: combinación de ambos
- Cooldown por moneda para no spamear
- Totalmente configurable por variables de entorno
- Listo para Railway / Docker / cualquier VPS

---

## Requisitos

- Cuenta de Telegram + Bot Token (via @BotFather)
- Chat ID (usuario o grupo)
- (Opcional) API Key de BingX (no es obligatorio para datos públicos)

---

## Variables de entorno

| Variable | Descripción | Default | Obligatorio |
|----------|-------------|---------|-------------|
| `TELEGRAM_TOKEN` | Token del bot de Telegram | - | Sí |
| `TELEGRAM_CHAT_ID` | ID del chat/grupo | - | Sí |
| `BINGX_API_KEY` | API Key BingX (opcional) | - | No |
| `BINGX_SECRET` | Secret BingX (opcional) | - | No |
| `MIN_PRICE_CHANGE_24H` | % mínimo 24h | 15.0 | No |
| `MIN_PRICE_CHANGE_1H` | % mínimo corto plazo | 8.0 | No |
| `VOLUME_SPIKE_MULTIPLIER` | Multiplicador de volumen | 2.5 | No |
| `MIN_24H_VOLUME_USD` | Volumen mínimo 24h USD | 300000 | No |
| `SCAN_INTERVAL_SECONDS` | Segundos entre escaneos | 90 | No |
| `COOLDOWN_MINUTES` | Minutos sin repetir señal | 45 | No |

---

## Despliegue en Railway (recomendado)

1. Crea una cuenta en [Railway.app](https://railway.app)
2. New Project → Deploy from GitHub (sube este repo) o "Empty Project"
3. Añade un servicio **Python**
4. En **Variables** pega:

```
TELEGRAM_TOKEN=tu_token_aqui
TELEGRAM_CHAT_ID=tu_chat_id_aqui
MIN_PRICE_CHANGE_24H=15
MIN_PRICE_CHANGE_1H=8
VOLUME_SPIKE_MULTIPLIER=2.5
MIN_24H_VOLUME_USD=300000
SCAN_INTERVAL_SECONDS=90
COOLDOWN_MINUTES=45
```

5. En **Settings** → Start Command:
```
python bot.py
```

6. Deploy. El bot empezará a enviar señales cuando detecte movimientos.

### Cómo obtener TELEGRAM_CHAT_ID
- Habla con @userinfobot o @getidsbot
- O añade el bot a un grupo y usa @RawDataBot

---

## Ejecución local

```bash
git clone <tu-repo>
cd bingx-pump-bot
python -m venv venv
source venv/bin/activate   # Windows: venv\Scripts\activate
pip install -r requirements.txt

# Crea archivo .env
cp .env.example .env
# Edita .env con tus tokens

python bot.py
```

---

## Estructura del proyecto

```
bingx-pump-bot/
├── bot.py              # Código principal
├── requirements.txt
├── README.md
├── .env.example
├── Procfile            # Para Railway/Heroku
└── runtime.txt         # (opcional)
```

---

## Ajustes recomendados

**Más sensible (más señales):**
```
MIN_PRICE_CHANGE_24H=12
MIN_PRICE_CHANGE_1H=5
VOLUME_SPIKE_MULTIPLIER=2.0
SCAN_INTERVAL_SECONDS=60
```

**Más estricto (menos ruido):**
```
MIN_PRICE_CHANGE_24H=20
MIN_PRICE_CHANGE_1H=10
VOLUME_SPIKE_MULTIPLIER=3.5
MIN_24H_VOLUME_USD=500000
```

---

## Limitaciones

- El "cambio corto plazo" se calcula comparando con el snapshot anterior (no es kline exacto).
- No analiza Open Interest ni funding rate (se puede ampliar fácilmente).
- Depende de la API pública de BingX (rate limits).
- No es consejo financiero. Usa bajo tu propio riesgo.

---

## Mejoras futuras posibles

- Añadir Open Interest y Funding Rate
- Soporte multi-exchange (Binance + Bybit)
- Score de convicción
- Base de datos para historial de señales
- Filtro por market cap

---

Hecho para detectar movimientos desde ~15% con confirmación de volumen.
¡Éxito con las señales! 🚀
