"""Screener de criptomonedas en Binance Spot (pares USDT).

Genera dos rankings a partir de datos públicos:
  - tendencia: estructura alcista en diario/4h (para swing / medio plazo)
  - scalping:  volatilidad intradía frente a costes, liquidez y actividad reciente

Uso:
    python screener.py                 # ambos rankings, top 40 por volumen
    python screener.py --top 80 --modo scalping
    python screener.py --csv resultados

Los scores son heurísticas para filtrar candidatos, no señales de compra.
"""
import argparse
import csv
import sys
from concurrent.futures import ThreadPoolExecutor

import indicators as ind
from binance_client import BinanceClient
from utils import fmt, fmt_price, render_table

STABLES = {
    "USDC", "FDUSD", "TUSD", "USDP", "DAI", "BUSD", "USD1", "USDE", "XUSD", "BFUSD",
    "EUR", "EURI", "AEUR", "PYUSD", "USDS", "RLUSD",
}
FEE_PCT = 0.1  # comisión taker spot estándar por operación (sin descuentos)
MIN_QUOTE_VOLUME = 5_000_000  # USDT en 24h; por debajo la liquidez es mala para ambos perfiles


def build_universe(client, top):
    """Top pares USDT por volumen: {symbol: {price, quote_volume, spread_pct}}."""
    symbols = client.usdt_symbols()
    tickers = client.tickers_24h()
    books = client.book_tickers()

    universe = {}
    for symbol, base in symbols.items():
        t, book = tickers.get(symbol), books.get(symbol)
        if not t or not book or base in STABLES or t["quote_volume"] < MIN_QUOTE_VOLUME:
            continue
        bid, ask = book
        if bid <= 0 or ask <= 0:
            continue
        universe[symbol] = {
            "price": t["price"],
            "quote_volume": t["quote_volume"],
            "spread_pct": (ask - bid) / ((ask + bid) / 2) * 100,
        }
    ranked = sorted(universe, key=lambda s: universe[s]["quote_volume"], reverse=True)[:top]
    return {s: universe[s] for s in ranked}


def trend_metrics(client, symbol):
    d1 = client.klines(symbol, "1d", limit=300)
    h4 = client.klines(symbol, "4h", limit=200)
    close = d1["close"]
    if len(close) < 60 or len(h4["close"]) < 60:
        return None  # listado demasiado reciente para evaluar tendencia

    price = close[-1]
    ema50, ema200 = ind.ema(close, 50), ind.ema(close, 200)
    ema20_4h, ema50_4h = ind.ema(h4["close"], 20), ind.ema(h4["close"], 50)
    adx_d, rsi_d = ind.adx(d1), ind.rsi(close)
    ret7, ret30 = ind.pct_return(close, 7), ind.pct_return(close, 30)
    no_ema200 = ind.isnan(ema200)

    # Score 0-100 de tendencia ALCISTA (spot = solo largos).
    # Las comparaciones con NaN son False, así que un dato ausente no puntúa.
    score = 0.0
    score += 20 * (price > ema200)
    score += 20 * (ema50 > ema200)
    score += 15 * (ema20_4h > ema50_4h)
    if not ind.isnan(adx_d):
        score += 15 * min(max((adx_d - 15) / 20, 0), 1)
    score += 10 * (ret30 > 0)
    score += 10 * (ret7 > 0)
    score += 10 * (50 <= rsi_d <= 70)
    if rsi_d > 80:
        score -= 10  # sobreextendida: tendencia fuerte pero mala entrada

    if price > ema50 and (no_ema200 or ema50 > ema200):
        estado = "Alcista"
    elif price < ema50 and (no_ema200 or ema50 < ema200):
        estado = "Bajista"
    else:
        estado = "Lateral/Mixta"

    return {
        "symbol": symbol,
        "tendencia": estado,
        "score": round(max(score, 0), 1),
        "ret_7d_%": ret7,
        "ret_30d_%": ret30,
        "vs_ema200_%": ind.NAN if no_ema200 else (price / ema200 - 1) * 100,
        "adx_1d": adx_d,
        "rsi_1d": rsi_d,
        "atr_1d_%": ind.atr_pct(d1),
    }


def scalping_metrics(client, symbol):
    m5 = client.klines(symbol, "5m", limit=500)
    m15 = client.klines(symbol, "15m", limit=200)
    vol = m5["quote_volume"]
    if len(vol) < 100 or len(m15["close"]) < 60 or sum(vol) == 0:
        return None

    return {
        "symbol": symbol,
        "atr_5m_%": ind.atr_pct(m5),
        "adx_15m": ind.adx(m15),
        "rsi_5m": ind.rsi(m5["close"]),
        # volumen de la última hora frente a la media de las ~41h descargadas
        "vol_rel": (sum(vol[-12:]) / 12) / (sum(vol) / len(vol)),
    }


def run_parallel(fn, client, symbols, workers=8):
    def safe(sym):
        try:
            return fn(client, sym)
        except Exception as exc:  # un símbolo fallido no debe tumbar todo el escaneo
            print(f"  aviso: {sym} omitido ({exc})", file=sys.stderr)
            return None

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return [r for r in pool.map(safe, symbols) if r]


def pct_rank(rows, key):
    """Percentil (0-1] de cada fila según `key`; el valor más alto obtiene 1."""
    order = sorted(range(len(rows)), key=lambda i: rows[i][key])
    ranks = [0.0] * len(rows)
    for pos, i in enumerate(order, start=1):
        ranks[i] = pos / len(rows)
    return ranks


def rank_trend(client, universe):
    rows = run_parallel(trend_metrics, client, universe)
    # ATR diario mínimo: descarta activos anclados (stables no listadas arriba)
    rows = [r for r in rows if r["atr_1d_%"] > 0.3]
    for r in rows:
        r["precio"] = universe[r["symbol"]]["price"]
        r["vol_24h_M"] = universe[r["symbol"]]["quote_volume"] / 1e6
    rows.sort(key=lambda r: (r["score"], 0 if ind.isnan(r["adx_1d"]) else r["adx_1d"]), reverse=True)
    cols = ["symbol", "precio", "tendencia", "score", "ret_7d_%", "ret_30d_%",
            "vs_ema200_%", "adx_1d", "rsi_1d", "atr_1d_%", "vol_24h_M"]
    return cols, rows


def rank_scalping(client, universe):
    rows = run_parallel(scalping_metrics, client, universe)
    rows = [r for r in rows if r["atr_5m_%"] > 0.03]
    for r in rows:
        u = universe[r["symbol"]]
        r["precio"] = u["price"]
        r["spread_%"] = u["spread_pct"]
        r["vol_24h_M"] = u["quote_volume"] / 1e6
        # Coste de ida y vuelta: 2 comisiones + cruzar el spread. Si el ATR de una vela
        # de 5m no supera esto con holgura, el movimiento típico no paga los costes.
        r["coste_%"] = 2 * FEE_PCT + r["spread_%"]
        r["atr/coste"] = r["atr_5m_%"] / r["coste_%"]

    weights = (("atr/coste", 40), ("vol_24h_M", 30), ("vol_rel", 30))
    ranks = [(pct_rank(rows, key), w) for key, w in weights]
    for i, r in enumerate(rows):
        r["score"] = round(sum(rk[i] * w for rk, w in ranks), 1)
    rows.sort(key=lambda r: r["score"], reverse=True)
    cols = ["symbol", "precio", "score", "atr_5m_%", "spread_%", "coste_%", "atr/coste",
            "vol_rel", "adx_15m", "rsi_5m", "vol_24h_M"]
    return cols, rows


def show(title, cols, rows, limit):
    print(f"\n=== {title} ===")
    if not rows:
        print("Sin resultados.")
        return
    table = [[fmt_price(r[c]) if c == "precio" else fmt(r[c]) for c in cols] for r in rows[:limit]]
    print(render_table(cols, table))


def save_csv(path, cols, rows):
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description="Screener de tendencia y scalping en Binance Spot")
    parser.add_argument("--top", type=int, default=40, help="nº de pares USDT por volumen a analizar")
    parser.add_argument("--filas", type=int, default=15, help="filas a mostrar por ranking")
    parser.add_argument("--modo", choices=["tendencia", "scalping", "ambos"], default="ambos")
    parser.add_argument("--csv", metavar="PREFIJO", help="guarda PREFIJO_tendencia.csv / PREFIJO_scalping.csv")
    args = parser.parse_args()

    client = BinanceClient()
    universe = build_universe(client, args.top)
    print(f"Analizando {len(universe)} pares USDT con mayor volumen en 24h...")

    if args.modo in ("tendencia", "ambos"):
        cols, rows = rank_trend(client, universe)
        show("TENDENCIA (1d / 4h) - score de estructura alcista", cols, rows, args.filas)
        if args.csv:
            save_csv(f"{args.csv}_tendencia.csv", cols, rows)

    if args.modo in ("scalping", "ambos"):
        cols, rows = rank_scalping(client, universe)
        show("SCALPING (5m / 15m) - volatilidad vs costes y liquidez", cols, rows, args.filas)
        if args.csv:
            save_csv(f"{args.csv}_scalping.csv", cols, rows)


if __name__ == "__main__":
    main()
