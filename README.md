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
| Apoyo: sentimiento | `sentimiento.py` | Fear & Greed, funding y ratio largos/cortos de futuros, y titulares clasificados con Laya; `--validar` mide si anticipan el precio y si sirven de filtro de entradas; `--cada 4` registra una lectura por vela |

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

```bash
.venv\Scripts\python.exe sentimiento.py --validar --guardar
```

```bash
.venv\Scripts\python.exe sentimiento.py --cada 4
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

## Capa de sentimiento (`sentimiento.py`)

Contexto de mercado que no sale de las velas, con fuentes públicas y sin claves:

- **Fear & Greed** de alternative.me (diario desde 2018).
- **Funding** de los perpetuos USDT-M de Binance (cada 8 h desde 2019) y **ratio de cuentas largas/cortas** (30 días).
- **Titulares** de Google News, Cointelegraph, Decrypt, Bitcoin Magazine y CoinDesk de las últimas 48 h,
  clasificados con [Laya](https://huggingface.co/convaiinnovations/laya), un clasificador local no generativo.
  Necesita `pip install -r requirements-sentimiento.txt` (unos 2 GB con torch para CPU) y descarga el modelo
  inglés (~850 MB) la primera vez. Cada titular recibe probabilidades de ser buena o mala noticia para los precios
  y de ser relevante para BTC/ETH/SOL; la puntuación de la lectura va de -1 a +1 y pondera cada titular por su relevancia.

`sentimiento.py` imprime la lectura actual y la añade a `estado/sentimiento.csv` (una fila por lectura),
`estado/titulares.csv` (cada titular con sus probabilidades) y `estado/sentimiento.json`. Con `--cada 4` repite la
lectura dos minutos después de cada cierre de vela de 4h; con `--sin-laya` no clasifica titulares.

Cada lectura incluye también la **puntuación compuesta** del skill `sentiment-analysis` por moneda (de -100, miedo
extremo, a +100, codicia extrema: 30 % polaridad de titulares, 15 % velocidad de menciones, 30 % Fear & Greed y
25 % funding invertido), la velocidad de menciones (titulares de la ventana frente a la media de las lecturas de los
últimos 7 días; sustituye a las redes sociales, que exigen APIs de pago) y las **banderas de posicionamiento**
(largos apiñados si el ratio de cuentas largas/cortas supera 2, cortos apiñados si baja de 0,5; con funding extremo,
riesgo de liquidaciones o de short squeeze). El panel las muestra en la tarjeta "Sentimiento y posicionamiento".
Al 2026-11-09 el ratio llevaba un mes por encima de 2 en las tres monedas mientras el precio caía un 10-21 %, sin
correlación con el retorno del día siguiente: describe el régimen, no da señal.

`sentimiento.py --validar --guardar` responde con el histórico a dos preguntas y guarda el informe en `validaciones/`:
qué retornos siguieron a cada rango del índice y del funding, y si usarlos como filtro de entradas mejora la
estrategia (pasa por el mismo motor que el backtest). Resultado al 2026-11-04 (`validaciones/2026-11-04_sentimiento.txt`):

- Ningún filtro mejora el retorno sin aumentar la caída en ninguno de los tres periodos probados. Bloquear compras
  en "codicia extrema" perjudica: esos días anticiparon los mejores retornos a 30 días (BTC +12,8 % de media frente
  a +3,9 % del conjunto de días). La estrategia sigue tendencias y la codicia acompaña a las tendencias.
- El funding muy alto precede a retornos flojos en BTC pero fuertes en ETH y SOL: no es una regla estable.
- Por eso las lecturas se registran como contexto y no bloquean compras del paper trading.
- Los titulares no tienen histórico gratuito: solo se validan hacia delante. Cuando `sentimiento.csv` tenga 30
  lecturas o más, `--validar` mide la correlación de la puntuación con el retorno posterior de BTC.

Sobre Laya sin ajuste: en una prueba de cordura con 30 titulares de etiqueta evidente acierta 26 (y el signo
alcista/bajista en 19 de 20), y separa titulares de mercado de titulares ajenos en 16 de 20. Son casos fáciles; con
titulares reales será menos preciso, y sus probabilidades vienen sin calibrar. Mejorarlo pasa por etiquetar unos
cientos de filas de `titulares.csv` y ajustar el modelo con ellas.

## Archivos

- `binance_client.py`: API REST pública (tickers, libro, velas).
- `data.py`: descarga paginada de histórico con caché en `data/`.
- `indicators.py`: EMA, RSI, ATR, ADX, máximos móviles (serie completa y último valor).
- `engine.py`: cuenta virtual, motor vela a vela y métricas. Lo comparten backtest y paper trading.
- `dashboard.py` + `dashboard.html`: servidor local y página del panel (sin dependencias externas); muestra también la
  última lectura de sentimiento.
- `sentimiento.py`: capa de sentimiento (Fear & Greed, funding, ratio largos/cortos, titulares con Laya) y su validación.
- `estado/`: `baseline.json` (referencia del backtest), `paper_state.json`, `paper_trades.csv`,
  `paper_equity.csv`, `paper_log.txt`, `sentimiento.csv`, `titulares.csv`, `sentimiento.json`.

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
- La capa de sentimiento es contexto: en el histórico ningún filtro por Fear & Greed o funding mejora la
  estrategia, y el clasificador de titulares funciona sin ajuste pero es poco preciso. No interviene en las compras.
- Pasar a dinero real es una decisión tuya; estos scripts no lo hacen ni lo recomiendan.

## Licencia

Código bajo la [licencia MIT](LICENSE): se puede usar, copiar y modificar libremente manteniendo el aviso de
autoría, y se entrega tal cual, sin garantía.
