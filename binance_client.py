"""Cliente mínimo de la API REST pública de Binance Spot (solo datos de mercado).

No usa ni necesita API key: todos los endpoints aquí son públicos y de solo lectura.
"""
import json
import os
import time

import requests

BASE_URL = os.environ.get("BINANCE_BASE_URL", "https://api.binance.com")


def drop_open_candle(raw):
    """Quita la última vela si todavía no ha cerrado (su close_time está en el futuro)."""
    if raw and raw[-1][6] > time.time() * 1000:
        return raw[:-1]
    return raw


def to_klines(raw):
    """Filas crudas de /api/v3/klines -> dict de listas con los campos numéricos."""
    return {
        "open_time": [k[0] for k in raw],
        "open": [float(k[1]) for k in raw],
        "high": [float(k[2]) for k in raw],
        "low": [float(k[3]) for k in raw],
        "close": [float(k[4]) for k in raw],
        "volume": [float(k[5]) for k in raw],
        "quote_volume": [float(k[7]) for k in raw],
    }


class BinanceClient:
    def __init__(self, base_url=BASE_URL, timeout=15, max_retries=4):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        self.session = requests.Session()

    def _get(self, path, params=None):
        url = f"{self.base_url}{path}"
        for attempt in range(self.max_retries):
            try:
                resp = self.session.get(url, params=params, timeout=self.timeout)
            except requests.RequestException:
                if attempt == self.max_retries - 1:
                    raise
                time.sleep(2 ** attempt)
                continue
            # 429 = límite de peso excedido, 418 = IP baneada temporalmente
            if resp.status_code in (418, 429):
                time.sleep(int(resp.headers.get("Retry-After", 2 ** (attempt + 1))))
                continue
            resp.raise_for_status()
            return resp.json()
        raise RuntimeError(f"Binance no respondió tras {self.max_retries} intentos: {path}")

    def usdt_symbols(self):
        """Pares spot contra USDT que están operativos: {symbol: baseAsset}."""
        info = self._get("/api/v3/exchangeInfo", {"permissions": "SPOT"})
        return {
            s["symbol"]: s["baseAsset"]
            for s in info["symbols"]
            if s["status"] == "TRADING" and s["quoteAsset"] == "USDT"
        }

    def tickers_24h(self):
        """{symbol: {"price", "change_pct", "quote_volume"}} de las últimas 24h."""
        return {
            t["symbol"]: {
                "price": float(t["lastPrice"]),
                "change_pct": float(t["priceChangePercent"]),
                "quote_volume": float(t["quoteVolume"]),
            }
            for t in self._get("/api/v3/ticker/24hr")
        }

    def book_tickers(self):
        """{symbol: (bid, ask)} con el mejor precio de compra y venta."""
        return {
            t["symbol"]: (float(t["bidPrice"]), float(t["askPrice"]))
            for t in self._get("/api/v3/ticker/bookTicker")
        }

    def depth(self, symbol, limit=1000):
        """Libro de órdenes: {"bids": [(precio, cantidad), ...], "asks": [...]} ordenados desde el
        mejor precio. limit admite hasta 5000 (peso 250 en la API; 1000 pesa 50)."""
        book = self._get("/api/v3/depth", {"symbol": symbol, "limit": limit})
        return {"bids": [(float(p), float(q)) for p, q in book["bids"]],
                "asks": [(float(p), float(q)) for p, q in book["asks"]]}

    def prices(self, symbols):
        """{symbol: último precio} de los símbolos indicados (una sola petición)."""
        param = json.dumps(list(symbols), separators=(",", ":"))
        return {t["symbol"]: float(t["price"])
                for t in self._get("/api/v3/ticker/price", {"symbols": param})}

    def tickers_24h_for(self, symbols):
        """Ticker de 24 h solo de los símbolos indicados (peso 2 por símbolo, frente a 80 del listado completo)."""
        param = json.dumps(list(symbols), separators=(",", ":"))
        return {
            t["symbol"]: {
                "price": float(t["lastPrice"]),
                "change_pct": float(t["priceChangePercent"]),
                "high": float(t["highPrice"]),
                "low": float(t["lowPrice"]),
                "quote_volume": float(t["quoteVolume"]),
            }
            for t in self._get("/api/v3/ticker/24hr", {"symbols": param})
        }

    def klines_raw(self, symbol, interval, limit=500, start_time=None, end_time=None):
        """Filas crudas de velas; start_time/end_time en milisegundos epoch (UTC)."""
        params = {"symbol": symbol, "interval": interval, "limit": limit}
        if start_time is not None:
            params["startTime"] = int(start_time)
        if end_time is not None:
            params["endTime"] = int(end_time)
        return self._get("/api/v3/klines", params)

    def klines(self, symbol, interval, limit=500, closed_only=True):
        """Velas OHLCV como dict de listas. Con closed_only se descarta la vela en formación."""
        raw = self.klines_raw(symbol, interval, limit)
        return to_klines(drop_open_candle(raw) if closed_only else raw)
