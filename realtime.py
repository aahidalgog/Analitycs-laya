"""Monitor en tiempo real de Binance Spot vía WebSocket.

Carga historial por REST, se suscribe al stream de velas y en cada vela cerrada
recalcula indicadores y lanza alertas: cruces EMA9/EMA21, RSI entrando en
sobrecompra/sobreventa, picos de volumen y rupturas de máximos/mínimos.

Uso:
    python realtime.py                              # top 10 por volumen, velas de 1m
    python realtime.py --simbolos BTCUSDT ETHUSDT SOLUSDT --intervalo 5m
    python realtime.py --intervalo 1s --segundos 60 --sin-panel

Solo lee datos públicos de mercado: no necesita API key ni opera.
"""
import argparse
import asyncio
import json
import os
import sys
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import websockets
from websockets.asyncio.client import connect

import indicators as ind
from binance_client import BinanceClient
from screener import build_universe
from utils import fmt, fmt_price, render_table

WS_URL = os.environ.get("BINANCE_WS_URL", "wss://stream.binance.com:9443")
HISTORY = 300  # velas que se mantienen por símbolo
MAX_SYMBOLS = 50  # mantiene la URL del stream combinado en un tamaño razonable
LOOKBACK = 20  # ventana para picos de volumen y rupturas
VOLUME_SPIKE = 3.0
STALL_TIMEOUT = 60  # segundos sin mensajes antes de forzar la reconexión


class SymbolState:
    def __init__(self, symbol, klines):
        self.symbol = symbol
        self.klines = klines
        self.price = klines["close"][-1] if klines["close"] else ind.NAN
        self.live_open = self.price

    def add_closed(self, k):
        if self.klines["open_time"] and k["t"] <= self.klines["open_time"][-1]:
            return False  # ya la teníamos (p. ej. llegó en el historial REST)
        for field, key in (("open_time", "t"), ("open", "o"), ("high", "h"), ("low", "l"),
                           ("close", "c"), ("volume", "v"), ("quote_volume", "q")):
            value = k[key] if field == "open_time" else float(k[key])
            self.klines[field].append(value)
            del self.klines[field][:-HISTORY]
        return True


def detect_signals(k):
    close = k["close"]
    if len(close) < 60:
        return []
    prev = close[:-1]
    signals = []

    fast, slow = ind.ema(close, 9), ind.ema(close, 21)
    pfast, pslow = ind.ema(prev, 9), ind.ema(prev, 21)
    if pfast <= pslow and fast > slow:
        signals.append("cruce ALCISTA EMA9/EMA21")
    elif pfast >= pslow and fast < slow:
        signals.append("cruce BAJISTA EMA9/EMA21")

    rsi, prsi = ind.rsi(close), ind.rsi(prev)
    if prsi >= 30 > rsi:
        signals.append(f"RSI entra en sobreventa ({rsi:.1f})")
    elif prsi <= 70 < rsi:
        signals.append(f"RSI entra en sobrecompra ({rsi:.1f})")

    vol = k["quote_volume"]
    avg = sum(vol[-LOOKBACK - 1:-1]) / LOOKBACK
    if avg > 0 and vol[-1] > VOLUME_SPIKE * avg:
        signals.append(f"pico de volumen x{vol[-1] / avg:.1f}")

    if close[-1] > max(k["high"][-LOOKBACK - 1:-1]):
        signals.append(f"ruptura del máximo de {LOOKBACK} velas")
    elif close[-1] < min(k["low"][-LOOKBACK - 1:-1]):
        signals.append(f"ruptura del mínimo de {LOOKBACK} velas")
    return signals


def snapshot(state):
    k = state.klines
    close = k["close"]
    fast, slow = ind.ema(close, 9), ind.ema(close, 21)
    vol = k["quote_volume"]
    avg = sum(vol[-LOOKBACK - 1:-1]) / LOOKBACK if len(vol) > LOOKBACK else 0
    return {
        "symbol": state.symbol,
        "precio": fmt_price(state.price),
        "vela_%": (state.price / state.live_open - 1) * 100 if state.live_open else ind.NAN,
        "ema9/21": "-" if ind.isnan(slow) else ("↑" if fast > slow else "↓"),
        "rsi": ind.rsi(close),
        "atr_%": ind.atr_pct(k),
        "vol_rel": vol[-1] / avg if avg else ind.NAN,
    }


def render_panel(states, alerts, interval):
    cols = ["symbol", "precio", "vela_%", "ema9/21", "rsi", "atr_%", "vol_rel"]
    rows = [[fmt(v) for v in snapshot(s).values()] for s in states.values()]
    lines = [f"Binance tiempo real · velas {interval} · {datetime.now():%H:%M:%S} · Ctrl+C para salir", "",
             render_table(cols, rows), "", "Últimas alertas (vela cerrada):"]
    lines += list(alerts) or ["  (ninguna todavía)"]
    # \x1b[H\x1b[J: cursor al inicio y borrar pantalla, para redibujar en el sitio
    sys.stdout.write("\x1b[H\x1b[J" + "\n".join(lines) + "\n")
    sys.stdout.flush()


def bootstrap(client, symbols, interval):
    with ThreadPoolExecutor(max_workers=8) as pool:
        histories = pool.map(lambda s: client.klines(s, interval, limit=HISTORY), symbols)
        return {s: SymbolState(s, k) for s, k in zip(symbols, histories)}


async def consume(states, client, interval, alerts, panel):
    streams = "/".join(f"{s.lower()}@kline_{interval}" for s in states)
    url = f"{WS_URL}/stream?streams={streams}"
    backoff = 1
    while True:
        try:
            async with connect(url, ping_interval=None) as ws:  # Binance envía sus propios ping
                backoff = 1
                while True:
                    # Binance empuja cada 1-2s; un silencio largo es una conexión colgada
                    raw = await asyncio.wait_for(ws.recv(), timeout=STALL_TIMEOUT)
                    k = json.loads(raw)["data"]["k"]
                    state = states[k["s"]]
                    state.price, state.live_open = float(k["c"]), float(k["o"])
                    if not k["x"] or not state.add_closed(k):
                        continue
                    ts = datetime.now().strftime("%H:%M:%S")
                    for sig in detect_signals(state.klines):
                        line = f"[{ts}] {k['s']:<12} {fmt_price(state.price):>12}  {sig}"
                        alerts.append(line)
                        if not panel:
                            print(line, flush=True)
        except (OSError, TimeoutError, websockets.ConnectionClosed,
                websockets.InvalidHandshake) as exc:
            # Binance corta cada conexión a las 24h; también cubre caídas de red
            print(f"aviso: WebSocket desconectado ({exc or type(exc).__name__}); "
                  f"reconectando en {backoff}s",
                  file=sys.stderr)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)
            # rellenar las velas perdidas durante el corte
            fresh = await asyncio.to_thread(bootstrap, client, list(states), interval)
            states.update(fresh)


async def refresh_panel(states, alerts, interval, every):
    while True:
        render_panel(states, alerts, interval)
        await asyncio.sleep(every)


async def run(args):
    client = BinanceClient()
    if args.simbolos:
        symbols = [s.upper() for s in args.simbolos]
    else:
        symbols = list(build_universe(client, args.top))
    symbols = symbols[:MAX_SYMBOLS]

    print(f"Cargando historial de {len(symbols)} símbolos ({args.intervalo})...", flush=True)
    states = await asyncio.to_thread(bootstrap, client, symbols, args.intervalo)
    alerts = deque(maxlen=args.alertas)
    panel = not args.sin_panel and sys.stdout.isatty()
    if panel:
        os.system("")  # activa las secuencias ANSI en consolas antiguas de Windows
    else:
        print(f"Escuchando {', '.join(symbols)}. Solo se imprimen alertas.", flush=True)

    tasks = [consume(states, client, args.intervalo, alerts, panel)]
    if panel:
        tasks.append(refresh_panel(states, alerts, args.intervalo, args.refresco))
    try:
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=args.segundos)
    except TimeoutError:
        print(f"\nFin tras {args.segundos}s.")
        for s in states.values():
            snap = snapshot(s)
            print(f"  {snap['symbol']:<12} precio {fmt(snap['precio'])}  rsi {fmt(snap['rsi'])}  "
                  f"ema9/21 {snap['ema9/21']}  velas en memoria {len(s.klines['close'])}")


def main():
    parser = argparse.ArgumentParser(description="Monitor en tiempo real de Binance Spot")
    parser.add_argument("--simbolos", nargs="+", help="p. ej. BTCUSDT ETHUSDT (por defecto: top por volumen)")
    parser.add_argument("--top", type=int, default=10, help="nº de pares por volumen si no se dan símbolos")
    parser.add_argument("--intervalo", default="1m",
                        help="intervalo de vela de Binance: 1s, 1m, 3m, 5m, 15m, 1h...")
    parser.add_argument("--refresco", type=float, default=1.0, help="segundos entre redibujados del panel")
    parser.add_argument("--alertas", type=int, default=15, help="alertas que se muestran en el panel")
    parser.add_argument("--segundos", type=float, help="detenerse tras N segundos (por defecto: indefinido)")
    parser.add_argument("--sin-panel", action="store_true", help="solo imprime alertas, sin redibujar pantalla")
    args = parser.parse_args()
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        print("\nDetenido.")


if __name__ == "__main__":
    main()
