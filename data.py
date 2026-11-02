"""Historial de velas de Binance con caché local en disco (carpeta data/)."""
import json
import os
import time
from datetime import datetime, timezone

from binance_client import drop_open_candle, to_klines

_UNIT_MS = {"s": 1_000, "m": 60_000, "h": 3_600_000, "d": 86_400_000, "w": 604_800_000}
MAX_LIMIT = 1000  # máximo de velas por petición en /api/v3/klines


def interval_ms(interval):
    return int(interval[:-1]) * _UNIT_MS[interval[-1]]


def candles_per_year(interval):
    return 365 * 86_400_000 / interval_ms(interval)


def parse_date(text):
    """'2024-01-31' o '2024-01-31 12:00' (UTC) -> milisegundos epoch."""
    for pattern in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(text, pattern).replace(tzinfo=timezone.utc)
            return int(dt.timestamp() * 1000)
        except ValueError:
            continue
    raise ValueError(f"fecha no válida: {text!r} (usa AAAA-MM-DD)")


def fmt_time(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def load_history(client, symbol, interval, start_ms, end_ms=None, cache_dir="data"):
    """Velas cerradas entre start_ms y end_ms (UTC). Descarga solo lo que falta en la caché."""
    os.makedirs(cache_dir, exist_ok=True)
    path = os.path.join(cache_dir, f"{symbol}_{interval}.json")
    cache = {"start": start_ms, "rows": []}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            cache = json.load(fh)
        if cache["start"] > start_ms:
            cache = {"start": start_ms, "rows": []}  # se pidió más atrás de lo cacheado: descarga completa

    rows = cache["rows"]
    step = interval_ms(interval)
    now_ms = int(time.time() * 1000)
    stop_at = min(end_ms, now_ms) if end_ms else now_ms
    cursor = rows[-1][0] + step if rows else start_ms
    fetched = False
    while cursor < stop_at:
        batch = drop_open_candle(client.klines_raw(symbol, interval, MAX_LIMIT, start_time=cursor))
        if rows:
            batch = [r for r in batch if r[0] > rows[-1][0]]
        if not batch:
            break
        rows.extend(batch)
        fetched = True
        cursor = batch[-1][0] + step
        if len(batch) < MAX_LIMIT:
            break
        time.sleep(0.1)  # cortesía con el límite de peso de la API

    if fetched:
        # escritura atómica: dos procesos a la vez no pueden dejar el archivo a medias
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(cache, fh)
        os.replace(tmp, path)

    selected = [r for r in rows if r[0] >= start_ms and (end_ms is None or r[0] <= end_ms)]
    return to_klines(selected)
