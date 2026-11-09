"""Panel web local del paper trading: operaciones, resultados y posiciones en tiempo real.

Sirve una página en http://localhost:8750 que se actualiza sola cada pocos segundos
leyendo los archivos de la carpeta de estado y los precios públicos de Binance.
Solo lee: no modifica el estado ni envía órdenes.

Uso:
  python dashboard.py                                  # abre el navegador en http://localhost:8750
  python dashboard.py --puerto 8800 --estado estado --sin-navegador
"""
import argparse
import json
import math
import os
import threading
import time
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from binance_client import BinanceClient
from data import interval_ms
from engine import combine_equity_curves, max_drawdown_pct
from paper_trader import DD_ALERT_FACTOR, Store

HTML_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard.html")
PRICE_CACHE_SECONDS = 3     # los precios se piden a Binance como mucho cada 3 s
SPARK_CACHE_SECONDS = 60    # las minigráficas de 24 h se renuevan cada minuto
SPARK_INTERVAL, SPARK_POINTS = "5m", 288  # 24 h en velas de 5 minutos
STALE_MINUTES = 15          # minutos tras un cierre de vela sin procesar => "sin actualizar"
MAX_CURVE_POINTS = 1500
MAX_TRADES = 500
SENTIMENT_STALE_HOURS = 9   # dos lecturas de 4 h sin novedades => la tarjeta de sentimiento avisa


def clean(obj):
    """Convierte NaN e infinito en null: JSON.parse del navegador no los admite."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [clean(v) for v in obj]
    return obj


def downsample(curve, limit=MAX_CURVE_POINTS):
    if len(curve) <= limit:
        return curve
    stride = math.ceil(len(curve) / limit)
    out = curve[::stride]
    if out[-1] != curve[-1]:
        out.append(curve[-1])
    return out


def period_summary(trades, now_ms):
    day_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000
    windows = {"hoy": day_start, "7 días": now_ms - 7 * 86_400_000,
               "30 días": now_ms - 30 * 86_400_000, "total": 0}
    out = {}
    for name, since in windows.items():
        sel = [t for t in trades if t.exit_time >= since]
        out[name] = {"operaciones": len(sel), "ganadas": sum(t.pnl > 0 for t in sel),
                     "perdidas": sum(t.pnl <= 0 for t in sel), "pnl": sum(t.pnl for t in sel)}
    return out


class DashboardData:
    """Construye la respuesta de /api/estado a partir de los archivos y los precios en vivo."""

    def __init__(self, store, client):
        self.store = store
        self.client = client
        self._tickers, self._tickers_at, self._ticker_error = {}, 0.0, None
        self._sparks, self._sparks_at = {}, 0.0
        self._lock = threading.Lock()

    def market(self, symbols):
        """Tickers de 24 h (renovados cada pocos segundos) y cierres de 5 min de las últimas
        24 h para las minigráficas (renovados cada minuto)."""
        with self._lock:
            now = time.time()
            if now - self._tickers_at > PRICE_CACHE_SECONDS:
                try:
                    self._tickers = self.client.tickers_24h_for(symbols)
                    self._ticker_error = None
                except Exception as exc:  # sin red: se sigue con el último cierre conocido
                    self._ticker_error = repr(exc)
                self._tickers_at = now
            if now - self._sparks_at > SPARK_CACHE_SECONDS:
                for sym in symbols:
                    try:
                        k = self.client.klines(sym, SPARK_INTERVAL, limit=SPARK_POINTS, closed_only=False)
                        self._sparks[sym] = {"desde": k["open_time"][0], "cierres": k["close"]}
                    except Exception:
                        pass  # se conserva la última minigráfica conocida
                self._sparks_at = now
            return dict(self._tickers), dict(self._sparks), self._ticker_error

    def sentiment(self):
        """Última lectura de sentimiento.py (sentimiento.json en la carpeta de estado), si existe.
        Es contexto: el paper trading no la usa para decidir."""
        path = os.path.join(self.store.folder, "sentimiento.json")
        if not os.path.exists(path):
            return None
        try:
            with open(path, encoding="utf-8") as fh:
                reading = json.load(fh)
            age_h = (time.time() - datetime.fromisoformat(reading["fecha"]).timestamp()) / 3600
        except (OSError, ValueError, KeyError):
            return None
        reading["antiguedad_horas"] = age_h
        reading["desactualizado"] = age_h > SENTIMENT_STALE_HOURS
        return reading

    def build(self):
        if not self.store.exists():
            return {"error": f"No hay paper trading en la carpeta '{self.store.folder}'. "
                             f"Ejecuta paper_trader.py para iniciarlo."}
        state = self.store.load_state()
        trades = self.store.read_trades()
        curves = self.store.read_equity()
        symbols, interval = state["simbolos"], state["intervalo"]
        step = interval_ms(interval)
        now_ms = time.time() * 1000
        tickers, sparks, price_error = self.market(symbols)

        cuentas, posiciones, mercado, total = {}, [], {}, 0.0
        for sym in symbols:
            acc = state["cuentas"][sym]
            ultimo = state["ultimo"].get(sym) or {}
            ticker = tickers.get(sym) or {}
            price = ticker.get("price") or ultimo.get("precio")
            last_close = ultimo.get("precio")
            mercado[sym] = {
                "precio": price, "cambio_24h_pct": ticker.get("change_pct"),
                "max_24h": ticker.get("high"), "min_24h": ticker.get("low"),
                "volumen_24h": ticker.get("quote_volume"), "cierre_vela": last_close,
                "desde_cierre_pct": (price / last_close - 1) * 100 if price and last_close else None,
                "minigrafica": sparks.get(sym),
            }
            pos = acc["position"]
            value = pos["qty"] * price if pos and price else 0.0
            equity = acc["cash"] + value
            total += equity
            sym_trades = [t for t in trades if t.symbol == sym]
            wins = [t for t in sym_trades if t.pnl > 0]
            cuentas[sym] = {
                "capital_inicial": acc["capital_inicial"], "capital": equity, "precio": price,
                "regimen": ultimo.get("regimen"), "emas": ultimo.get("emas"), "adx": ultimo.get("adx"),
                "posicion": pos is not None,
                "pendiente": "compra" if acc["pending_entry"] else ("venta" if acc["pending_exit"] else None),
                "operaciones": len(sym_trades), "ganadas": len(wins),
                "perdidas": len(sym_trades) - len(wins),
                "acierto_pct": len(wins) / len(sym_trades) * 100 if sym_trades else None,
                "realizado": sum(t.pnl for t in sym_trades),
            }
            if pos and price:
                cost = pos["qty"] * pos["entry_price"] + pos["entry_fee"]
                posiciones.append({"symbol": sym, "qty": pos["qty"], "entrada": pos["entry_price"],
                                   "entry_time": pos["entry_time"], "stop": pos["stop"], "precio": price,
                                   "valor": value, "pnl": value - cost, "pnl_pct": (value / cost - 1) * 100,
                                   "hasta_stop_pct": (pos["stop"] / price - 1) * 100})

        combined = combine_equity_curves([curves.get(s, []) for s in symbols],
                                         [state["cuentas"][s]["capital_inicial"] for s in symbols])
        created_ms = datetime.fromisoformat(state["creado"]).timestamp() * 1000
        curve = [[t, e] for t, e in combined]
        if not curve or curve[0][0] > created_ms:
            curve.insert(0, [created_ms, state["capital_inicial"]])
        curve.append([now_ms, total])  # punto en vivo a precio de mercado

        wins = [t for t in trades if t.pnl > 0]
        losses = [t for t in trades if t.pnl <= 0]
        gross_profit, gross_loss = sum(t.pnl for t in wins), -sum(t.pnl for t in losses)
        resumen = {
            "capital": total, "capital_inicial": state["capital_inicial"],
            "realizado": sum(t.pnl for t in trades), "no_realizado": sum(p["pnl"] for p in posiciones),
            "operaciones": len(trades), "ganadas": len(wins), "perdidas": len(losses),
            "acierto_pct": len(wins) / len(trades) * 100 if trades else None,
            "factor_beneficio": gross_profit / gross_loss if gross_loss > 0 else None,
            "max_dd_pct": max_drawdown_pct([v for _, v in curve]),
            "velas": len(combined),
        }

        referencia = None
        baseline = self.store.load_baseline()
        if baseline:
            if baseline.get("fuera_de_muestra"):
                oos = baseline["fuera_de_muestra"]
                ref, label = oos["combinado"], f"backtest fuera de muestra {oos['desde']} a {oos['hasta']}"
            else:
                ref, label = baseline["combinado"], f"backtest {baseline['desde']} a {baseline['hasta']}"
            referencia = {"etiqueta": label, "retorno_pct": ref.get("retorno_pct"),
                          "max_dd_pct": ref.get("max_dd_pct"), "acierto_pct": ref.get("acierto_pct"),
                          "factor_beneficio": ref.get("factor_beneficio"), "operaciones": ref.get("operaciones"),
                          "umbral_dd_pct": DD_ALERT_FACTOR * ref["max_dd_pct"] if ref.get("max_dd_pct") else None,
                          "mismos_parametros": baseline.get("params") == state["params"]}

        last_candle = max((u["vela"] for u in state["ultimo"].values()), default=None)
        next_close = last_candle + 2 * step if last_candle else None
        return {
            "generado": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "estado": {
                "creado": state["creado"], "simbolos": symbols, "intervalo": interval,
                "capital_inicial": state["capital_inicial"], "pausado": state["pausado"],
                "ultimo_ciclo": state["ultimo_ciclo"], "ultima_vela": last_candle,
                "proximo_cierre_ms": next_close,
                "desactualizado": bool(next_close and now_ms > next_close + STALE_MINUTES * 60_000),
                "carpeta": self.store.folder,
            },
            "resumen": resumen,
            "mercado": mercado,
            "cuentas": cuentas,
            "posiciones": posiciones,
            "periodos": period_summary(trades, now_ms),
            "operaciones": [t.to_dict() for t in sorted(trades, key=lambda t: t.exit_time, reverse=True)[:MAX_TRADES]],
            "curva": downsample(curve),
            "referencia": referencia,
            "sentimiento": self.sentiment(),
            "precios": {"error": price_error},
        }


class Handler(BaseHTTPRequestHandler):
    data = None  # DashboardData, asignado al arrancar

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            with open(HTML_PATH, "rb") as fh:
                self._send(200, "text/html; charset=utf-8", fh.read())
        elif path == "/api/estado":
            try:
                payload = self.data.build()
            except Exception as exc:  # un archivo a medio escribir no debe tumbar el panel
                payload = {"error": f"No se pudo leer el estado: {exc!r}"}
            body = json.dumps(clean(payload), ensure_ascii=False).encode("utf-8")
            self._send(200, "application/json; charset=utf-8", body)
        else:
            self._send(404, "text/plain; charset=utf-8", b"no encontrado")

    def _send(self, code, content_type, body):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass  # sin una línea por cada refresco automático


def main():
    parser = argparse.ArgumentParser(description="Panel web local del paper trading")
    parser.add_argument("--estado", default="estado", help="carpeta de estado del paper trading")
    parser.add_argument("--puerto", type=int, default=8750)
    parser.add_argument("--sin-navegador", action="store_true", help="no abrir el navegador al arrancar")
    args = parser.parse_args()

    Handler.data = DashboardData(Store(args.estado), BinanceClient())
    server = ThreadingHTTPServer(("127.0.0.1", args.puerto), Handler)  # solo accesible desde este equipo
    url = f"http://localhost:{args.puerto}"
    print(f"Panel en {url} (carpeta de estado: {args.estado}). Ctrl+C para salir.", flush=True)
    if not args.sin_navegador:
        threading.Timer(0.5, webbrowser.open, args=[url]).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nPanel detenido.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
