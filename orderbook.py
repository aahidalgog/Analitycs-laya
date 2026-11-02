"""Muros de compra y venta en el libro de órdenes de Binance Spot, y perfil de volumen negociado.

Lee la profundidad pública del libro (órdenes límite en reposo), la agrupa por tramos de
precio y señala los tramos con mucho más dinero que la mediana de su lado ("muros").
Con --perfil añade dónde se ha negociado más volumen en los últimos días: esos niveles
suelen ser una referencia de soporte/resistencia más estable que los muros, que pueden
retirarse en cualquier momento.

Uso:
  python orderbook.py BTCUSDT
  python orderbook.py BTCUSDT --bucket 250 --rango 8      # tramos de 250 USDT, ±8 % alrededor del precio
  python orderbook.py BTCUSDT --perfil 30                 # perfil de volumen de los últimos 30 días (velas 1h)
  python orderbook.py BTCUSDT --vigilar 10                # refresca cada 10 s y avisa de muros que aparecen o se retiran

Solo lee datos públicos; no necesita API key.
"""
import argparse
import math
import statistics
import time
from datetime import datetime

from binance_client import BinanceClient
from data import load_history

WALL_FACTOR = 3.0       # un tramo es "muro" si acumula al menos 3 veces la mediana de su lado
DEPTH_LEVELS = 5000     # niveles por lado en la lectura puntual (máximo de la API)
WATCH_LEVELS = 1000     # niveles por lado en modo vigilancia (menos peso en la API)
RANGES_PCT = (0.5, 1, 2, 5)


def millions(x):
    return f"{x / 1e6:,.1f} M"


def nice_bucket(price, pct=0.25):
    """Tamaño de tramo "redondo" cercano al pct % del precio (BTC ~78.000 -> 200)."""
    raw = price * pct / 100
    mag = 10 ** math.floor(math.log10(raw))
    for m in (1, 2, 2.5, 5, 10):
        if m * mag >= raw:
            return m * mag
    return 10 * mag


def aggregate(levels, bucket, lo, hi):
    """Dinero (precio x cantidad) acumulado por tramo de precio dentro de [lo, hi]."""
    out = {}
    for p, q in levels:
        if lo <= p <= hi:
            key = math.floor(p / bucket) * bucket
            out[key] = out.get(key, 0.0) + p * q
    return out


def depth_within(levels, mid, pct, side):
    limit = mid * (1 - pct / 100) if side == "bid" else mid * (1 + pct / 100)
    return sum(p * q for p, q in levels if (p >= limit if side == "bid" else p <= limit))


def find_walls(buckets, factor=WALL_FACTOR):
    """{tramo: (dinero, veces la mediana)} de los tramos que destacan."""
    if len(buckets) < 3:
        return {}
    med = statistics.median(buckets.values())
    if med <= 0:
        return {}
    return {k: (v, v / med) for k, v in buckets.items() if v >= factor * med}


def analyze(book, bucket=None, range_pct=5.0):
    bids, asks = book["bids"], book["asks"]
    mid = (bids[0][0] + asks[0][0]) / 2
    bucket = bucket or nice_bucket(mid)
    lo, hi = mid * (1 - range_pct / 100), mid * (1 + range_pct / 100)
    bid_b = aggregate(bids, bucket, lo, mid)
    ask_b = aggregate(asks, bucket, mid, hi)
    return {
        "mid": mid, "bucket": bucket, "range_pct": range_pct,
        "book_low": bids[-1][0], "book_high": asks[-1][0], "levels": (len(bids), len(asks)),
        "bid_buckets": bid_b, "ask_buckets": ask_b,
        "bid_walls": find_walls(bid_b), "ask_walls": find_walls(ask_b),
        "depth": {pct: (depth_within(bids, mid, pct, "bid"), depth_within(asks, mid, pct, "ask"))
                  for pct in RANGES_PCT},
    }


def print_summary(symbol, a):
    mid = a["mid"]
    print(f"{symbol} · precio medio {mid:,.2f} · {a['levels'][0]:,} niveles de compra y {a['levels'][1]:,} de venta "
          f"cubren {a['book_low']:,.0f} - {a['book_high']:,.0f} "
          f"({(a['book_low'] / mid - 1) * 100:+.1f} % / {(a['book_high'] / mid - 1) * 100:+.1f} %)")
    # la API entrega como mucho 5000 niveles por lado; más allá el libro no es visible
    visible = min((1 - a["book_low"] / mid) * 100, (a["book_high"] / mid - 1) * 100)
    print("\nDinero en órdenes límite acumulado alrededor del precio:")
    print(f"  {'rango':<7} {'compra':>10} {'venta':>10} {'desequilibrio':>14}")
    for pct, (b, s) in a["depth"].items():
        imb = (b - s) / (b + s) * 100 if b + s else 0
        note = "" if pct <= visible else f"   (el libro visible solo llega a ±{visible:.1f} %)"
        print(f"  ±{pct:<6g} {millions(b):>10} {millions(s):>10} {imb:>+13.0f} %{note}")
    print("  (desequilibrio positivo = más dinero esperando comprar que vender)")

    print(f"\nMuros: tramos de {a['bucket']:g} USDT con al menos {WALL_FACTOR:g} veces la mediana de su lado "
          f"(dentro de ±{a['range_pct']:g} %):")
    rows = [("venta", k, v, x) for k, (v, x) in a["ask_walls"].items()]
    rows += [("compra", k, v, x) for k, (v, x) in a["bid_walls"].items()]
    if not rows:
        print("  ninguno: el dinero está repartido sin tramos que destaquen")
    for side, k, v, x in sorted(rows, key=lambda r: -r[1]):
        print(f"  {side:<7} {k:>12,.0f} - {k + a['bucket']:<12,.0f} {millions(v):>9}  {x:4.1f}x la mediana  "
              f"{(k / mid - 1) * 100:+.1f} %")


def print_histogram(a, width=40):
    mid, bucket = a["mid"], a["bucket"]
    values = list(a["bid_buckets"].values()) + list(a["ask_buckets"].values())
    top = max(values) if values else 1
    print(f"\nLibro agrupado (cada fila {bucket:g} USDT; barra proporcional al dinero del tramo):")
    for k in sorted(a["ask_buckets"], reverse=True):
        v = a["ask_buckets"][k]
        flag = "  <- muro de venta" if k in a["ask_walls"] else ""
        print(f"  {k:>12,.0f}  venta   {millions(v):>9}  {'#' * max(1, round(v / top * width)):<{width}}{flag}")
    print(f"  {mid:>12,.2f}  ====== precio actual ======")
    for k in sorted(a["bid_buckets"], reverse=True):
        v = a["bid_buckets"][k]
        flag = "  <- muro de compra" if k in a["bid_walls"] else ""
        print(f"  {k:>12,.0f}  compra  {millions(v):>9}  {'#' * max(1, round(v / top * width)):<{width}}{flag}")


def volume_profile(client, symbol, days, bucket):
    """Volumen negociado (USDT) por tramo de precio en los últimos `days` días, con velas de 1h.
    El volumen de cada vela se reparte por igual entre los tramos que cubre su rango."""
    start = int((time.time() - days * 86400) * 1000)
    k = load_history(client, symbol, "1h", start)
    prof = {}
    for high, low, qv in zip(k["high"], k["low"], k["quote_volume"]):
        lo_k, hi_k = math.floor(low / bucket) * bucket, math.floor(high / bucket) * bucket
        n = int(round((hi_k - lo_k) / bucket)) + 1
        for i in range(n):
            key = lo_k + i * bucket
            prof[key] = prof.get(key, 0.0) + qv / n
    return prof, len(k["close"])


def print_profile(prof, candles, days, bucket, mid, width=40):
    if not prof:
        print("\nSin datos para el perfil de volumen.")
        return
    poc = max(prof, key=prof.get)
    total = sum(prof.values())
    nodes = sorted(prof.items(), key=lambda kv: -kv[1])[:6]
    print(f"\nPerfil de volumen de {days} días ({candles} velas 1h, tramos de {bucket:g} USDT):")
    print(f"  Nivel más negociado (POC): {poc:,.0f} - {poc + bucket:,.0f} con {millions(prof[poc])} "
          f"({prof[poc] / total * 100:.1f} % del total), a {(poc / mid - 1) * 100:+.1f} % del precio")
    print("  Nodos de alto volumen (donde más se ha operado; posibles soportes abajo y resistencias arriba):")
    for k, v in sorted(nodes, key=lambda kv: -kv[0]):
        role = "resistencia" if k > mid else "soporte" if k + bucket < mid else "precio actual"
        print(f"    {k:>12,.0f} - {k + bucket:<12,.0f} {millions(v):>9}  {(k / mid - 1) * 100:+6.1f} %  {role}")
    lo, hi = mid * 0.9, mid * 1.1
    shown = {k: v for k, v in prof.items() if lo <= k <= hi}
    top = max(shown.values()) if shown else 1
    print("  Histograma ±10 % alrededor del precio:")
    for k in sorted(shown, reverse=True):
        mark = "  <- precio actual" if k <= mid < k + bucket else ("  <- POC" if k == poc else "")
        print(f"    {k:>12,.0f}  {'#' * max(1, round(shown[k] / top * width)):<{width}}{mark}")


def nearest_wall(walls, mid, side):
    cands = [k for k in walls if (k < mid if side == "bid" else k > mid)]
    if not cands:
        return None
    k = max(cands) if side == "bid" else min(cands)
    return k, walls[k][0]


def watch(client, symbol, every, bucket, range_pct):
    prev = {"bid": {}, "ask": {}}
    print(f"Vigilando el libro de {symbol} cada {every}s (Ctrl+C para salir). "
          f"Se avisa de muros que aparecen o desaparecen.\n")
    while True:
        try:
            a = analyze(client.depth(symbol, WATCH_LEVELS), bucket, range_pct)
        except Exception as exc:  # red o API: se informa y se sigue
            print(f"  aviso: {exc!r}")
            time.sleep(every)
            continue
        now = datetime.now().strftime("%H:%M:%S")
        for side, walls, label in (("bid", a["bid_walls"], "compra"), ("ask", a["ask_walls"], "venta")):
            for k in set(walls) - set(prev[side]):
                print(f"[{now}] MURO NUEVO de {label} en {k:,.0f}: {millions(walls[k][0])} ({walls[k][1]:.1f}x)")
            for k in set(prev[side]) - set(walls):
                print(f"[{now}] muro de {label} en {k:,.0f} RETIRADO (tenía {millions(prev[side][k][0])})")
            prev[side] = walls
        b2, s2 = a["depth"][2]
        imb = (b2 - s2) / (b2 + s2) * 100 if b2 + s2 else 0
        nb, na = nearest_wall(a["bid_walls"], a["mid"], "bid"), nearest_wall(a["ask_walls"], a["mid"], "ask")
        fmt_wall = lambda w: f"{w[0]:,.0f} ({millions(w[1])}, {(w[0] / a['mid'] - 1) * 100:+.1f} %)" if w else "ninguno"
        print(f"[{now}] {a['mid']:,.2f} | ±2 %: compra {millions(b2)} / venta {millions(s2)} "
              f"({imb:+.0f} %) | muro compra: {fmt_wall(nb)} | muro venta: {fmt_wall(na)}", flush=True)
        time.sleep(every)


def main():
    parser = argparse.ArgumentParser(description="Muros del libro de órdenes y perfil de volumen (Binance Spot)")
    parser.add_argument("simbolo", nargs="?", default="BTCUSDT")
    parser.add_argument("--bucket", type=float, help="tamaño del tramo de precio en USDT (por defecto ~0,25 %% del precio)")
    parser.add_argument("--rango", type=float, default=5.0, help="porcentaje alrededor del precio a mostrar")
    parser.add_argument("--perfil", type=int, metavar="DIAS", help="añade el perfil de volumen de los últimos DIAS días")
    parser.add_argument("--vigilar", type=float, metavar="SEG", help="modo continuo: refresca cada SEG segundos")
    args = parser.parse_args()

    client = BinanceClient()
    symbol = args.simbolo.upper()
    if args.vigilar:
        try:
            watch(client, symbol, args.vigilar, args.bucket, args.rango)
        except KeyboardInterrupt:
            print("\nDetenido.")
        return

    a = analyze(client.depth(symbol, DEPTH_LEVELS), args.bucket, args.rango)
    print_summary(symbol, a)
    print_histogram(a)
    if args.perfil:
        prof, candles = volume_profile(client, symbol, args.perfil, a["bucket"])
        print_profile(prof, candles, args.perfil, a["bucket"], a["mid"])
    print("\nNota: el libro solo muestra órdenes límite visibles en Binance Spot en este instante. Un muro puede "
          "retirarse antes de que el precio llegue, y las órdenes stop y de mercado no aparecen.")


if __name__ == "__main__":
    main()
