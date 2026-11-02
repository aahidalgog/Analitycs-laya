# Trading cripto: análisis, backtest y paper trading sobre Binance Spot

Scripts en Python puro (solo `requests` y `websockets`) que leen datos públicos de Binance.
Ninguno envía órdenes ni necesita API key: todo lo que "opera" lo hace con dinero virtual.

## Puesta en marcha

```bash
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Ejecuta siempre con `.venv\Scripts\python.exe` (el alias `python` del sistema apunta a veces
al acceso directo de Microsoft Store y falla).

## Flujo de trabajo

| Paso | Script | Qué hace |
|------|--------|----------|
| 1. Buscar candidatos | `screener.py` | Rankings de tendencia (1d/4h) y de scalping (5m/15m) de los pares USDT con más volumen |
| 2. Vigilar en vivo | `realtime.py` | Panel por WebSocket con alertas al cierre de cada vela (cruces EMA, RSI, volumen, rupturas) |
| 3. Probar la estrategia | `backtest.py` | Simula la estrategia con comisiones y deslizamiento frente a comprar y mantener |
| 4. Validarla | `backtest.py --validar --guardar-base` | Ajusta parámetros en el primer 70 % del periodo y los prueba en el 30 % restante; guarda `estado/baseline.json` |
| 5. Paper trading | `paper_trader.py` | Ejecuta la estrategia en vivo con capital virtual usando el mismo motor que el backtest |
| 6. Validación continua | `paper_trader.py --informe` | Compara los resultados en vivo con los del backtest y avisa si se desvían |
| 7. Panel en el navegador | `dashboard.py` | Página local (http://localhost:8750) con el mercado en vivo de cada moneda (precio, cambio 24 h, minigráfica), capital, operaciones, resultados por periodo y posiciones; se actualiza cada 5 s |
| Apoyo: libro de órdenes | `orderbook.py` | Muros de compra/venta del libro, desequilibrio compra/venta y perfil de volumen negociado (`--perfil 30`); `--vigilar 10` avisa de muros que aparecen o se retiran |

```bash
.venv\Scripts\python.exe backtest.py --simbolos BTCUSDT ETHUSDT SOLUSDT --intervalo 4h --desde 2021-01-01 --operaciones
```

```bash
.venv\Scripts\python.exe backtest.py --validar --guardar-base
```

```bash
.venv\Scripts\python.exe paper_trader.py
```

```bash
.venv\Scripts\python.exe paper_trader.py --informe
```

```bash
.venv\Scripts\python.exe dashboard.py
```

El panel solo lee los archivos de `estado/` y los precios públicos de Binance; el paper trading
tiene que estar en marcha (en bucle o programado) para que haya velas nuevas que mostrar.

Otras opciones útiles: `--param entrada=ruptura` o `--param stop_atr=2.5` en el backtest para
probar variantes; `paper_trader.py --una-vez` para lanzarlo desde el Programador de tareas de
Windows en cada cierre de vela; `--pausar` / `--reanudar` para bloquear compras nuevas sin
cerrar las abiertas; `--reiniciar` archiva el estado y empieza de cero.

## La estrategia (`strategy.py`)

Seguimiento de tendencia, solo largos, en velas de 4h:

- **Régimen:** solo compra si el cierre está por encima de la EMA200.
- **Fuerza:** ADX(14) por encima de un mínimo (evita laterales).
- **Disparador:** EMA rápida por encima de la lenta (`cruce`) o cierre sobre el máximo de 20 velas (`ruptura`).
- **Compra** cuando las tres condiciones se cumplen y no se cumplían en la vela anterior.
- **Stop:** `stop_atr` × ATR(14) bajo el máximo cierre desde la entrada; solo sube.
- **Venta:** EMA rápida por debajo de la lenta, o el stop.
- **Tamaño:** arriesga el 2 % del capital hasta el stop inicial, sin apalancamiento.
- **Ejecución:** señales al cierre de vela, órdenes en la apertura siguiente; 0,1 % de comisión
  y 0,05 % de deslizamiento por operación.

## Archivos

- `binance_client.py`: API REST pública (tickers, libro, velas).
- `data.py`: descarga paginada de histórico con caché en `data/`.
- `indicators.py`: EMA, RSI, ATR, ADX, máximos móviles (serie completa y último valor).
- `engine.py`: cuenta virtual, motor vela a vela y métricas. Lo comparten backtest y paper trading.
- `dashboard.py` + `dashboard.html`: servidor local y página del panel (sin dependencias externas).
- `estado/`: `baseline.json` (referencia del backtest), `paper_state.json`, `paper_trades.csv`,
  `paper_equity.csv`, `paper_log.txt`.

## Límites que conviene tener presentes

- Los resultados del backtest describen el pasado; no garantizan nada.
- La estrategia reduce mucho la caída máxima, pero en mercados alcistas fuertes gana bastante
  menos que comprar y mantener. Su ventaja es de riesgo, no de rentabilidad.
- El paper trading arranca en liquidez y necesita semanas o meses (20+ operaciones) antes de
  que el informe pueda juzgar la rentabilidad en vivo.
- El libro de órdenes público llega como mucho a 5.000 niveles por lado (en BTC, alrededor
  de ±1 % del precio) y solo muestra órdenes límite visibles de Binance Spot. Los muros
  pueden retirarse antes de ejecutarse y no hay histórico del libro, así que no se pueden
  backtestear; úsalos como contexto, no como señal.
- Pasar a dinero real es una decisión tuya; estos scripts no lo hacen ni lo recomiendan.
