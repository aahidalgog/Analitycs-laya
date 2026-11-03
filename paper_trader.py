"""Paper trading: ejecuta la estrategia en vivo con dinero virtual y la valida en continuo.

Usa el mismo motor que el backtest (engine.Engine.process_bar): en cada cierre de vela
descarga las velas de cada símbolo, procesa las que son nuevas y guarda el estado en disco.
No envía ninguna orden a Binance; solo lee datos públicos.

Uso:
  python paper_trader.py                    # bucle continuo con los símbolos/parámetros de la base
  python paper_trader.py --simbolos BTCUSDT ETHUSDT --intervalo 4h --capital 5000
  python paper_trader.py --una-vez          # un solo ciclo (para el Programador de tareas)
  python paper_trader.py --informe          # métricas en vivo frente al backtest
  python paper_trader.py --pausar           # no abrir posiciones nuevas (las abiertas se gestionan)
  python paper_trader.py --reanudar
  python paper_trader.py --reiniciar        # archiva el estado actual; la siguiente ejecución empieza de cero

Los parámetros de la estrategia se toman de estado/baseline.json si existe (creado con
`backtest.py --guardar-base`); si no, de los valores por defecto de strategy.py.
"""
import argparse
import csv
import json
import os
import shutil
import time
from datetime import datetime, timezone

import indicators as ind
from binance_client import BinanceClient
from data import fmt_time, interval_ms
from engine import Account, Engine, Trade, combine_equity_curves, compute_metrics
from strategy import Strategy
from utils import fmt, fmt_pct, fmt_price, render_table

DEFAULT_SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
WINDOW = 1000        # velas por ciclo (máximo de la API): cubre el calentamiento y cortes largos
RETRY_SECONDS = 60   # espera tras un error de red antes de reintentar
WAIT_CHUNK_SECONDS = 30   # la espera hasta la siguiente vela se hace en tramos cortos comprobando el reloj real
LATE_WARN_SECONDS = 120   # retraso del ciclo a partir del cual se anota en el registro
MIN_TRADES_JUDGE = 20  # operaciones mínimas para comparar acierto y beneficio con el backtest
DD_ALERT_FACTOR = 1.5  # caída en vivo > 1,5 x caída del backtest => alerta
TRADE_FIELDS = ["symbol", "entry_time", "exit_time", "entry_price", "exit_price", "qty", "pnl",
                "pnl_pct", "reason", "entry_date", "exit_date"]
EQUITY_FIELDS = ["open_time", "symbol", "equity"]


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    """Archivos del paper trading en una carpeta: estado, operaciones, capital, registro y base."""

    def __init__(self, folder):
        self.folder = folder
        self.state_path = os.path.join(folder, "paper_state.json")
        self.trades_path = os.path.join(folder, "paper_trades.csv")
        self.equity_path = os.path.join(folder, "paper_equity.csv")
        self.log_path = os.path.join(folder, "paper_log.txt")
        self.baseline_path = os.path.join(folder, "baseline.json")

    def exists(self):
        return os.path.exists(self.state_path)

    def load_state(self):
        with open(self.state_path, encoding="utf-8") as fh:
            return json.load(fh)

    def save_state(self, state):
        os.makedirs(self.folder, exist_ok=True)
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2, ensure_ascii=False)
        os.replace(tmp, self.state_path)  # escritura atómica: nunca queda un estado a medias

    def load_baseline(self):
        if not os.path.exists(self.baseline_path):
            return None
        with open(self.baseline_path, encoding="utf-8") as fh:
            return json.load(fh)

    def _append_csv(self, path, fields, rows):
        if not rows:
            return
        os.makedirs(self.folder, exist_ok=True)
        new = not os.path.exists(path)
        with open(path, "a", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=fields)
            if new:
                writer.writeheader()
            writer.writerows(rows)

    def append_trades(self, trades):
        self._append_csv(self.trades_path, TRADE_FIELDS,
                         [{**t.to_dict(), "entry_date": fmt_time(t.entry_time),
                           "exit_date": fmt_time(t.exit_time)} for t in trades])

    def append_equity(self, rows):
        self._append_csv(self.equity_path, EQUITY_FIELDS,
                         [{"open_time": t, "symbol": s, "equity": e} for t, s, e in rows])

    def read_trades(self):
        if not os.path.exists(self.trades_path):
            return []
        with open(self.trades_path, newline="", encoding="utf-8") as fh:
            return [Trade.from_dict(r) for r in csv.DictReader(fh)]

    def read_equity(self):
        """{símbolo: [(open_time, capital), ...]}"""
        curves = {}
        if not os.path.exists(self.equity_path):
            return curves
        with open(self.equity_path, newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                curves.setdefault(r["symbol"], []).append((int(r["open_time"]), float(r["equity"])))
        return curves

    def log(self, msg):
        line = f"[{now_iso()}] {msg}"
        print(line, flush=True)
        os.makedirs(self.folder, exist_ok=True)
        with open(self.log_path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def archive(self):
        """Mueve los archivos actuales a una subcarpeta con fecha; no borra nada."""
        dest = os.path.join(self.folder, f"archivo_{datetime.now():%Y%m%d_%H%M%S}")
        moved = False
        for path in (self.state_path, self.trades_path, self.equity_path, self.log_path):
            if os.path.exists(path):
                os.makedirs(dest, exist_ok=True)
                shutil.move(path, dest)
                moved = True
        return dest if moved else None


# --- ciclo de mercado ---------------------------------------------------------

def new_state(symbols, interval, capital, params):
    each = capital / len(symbols)
    return {"creado": now_iso(), "simbolos": symbols, "intervalo": interval,
            "capital_inicial": capital, "params": params, "pausado": False,
            "cuentas": {s: Account(s, each).to_dict() for s in symbols},
            "ultimo": {}, "ultimo_ciclo": None}


def snapshot(s, i, acc):
    """Lectura del mercado y de la cuenta en la última vela cerrada."""
    price = s["close"][i]
    pos = acc.position
    return {"vela": s["open_time"][i], "precio": price,
            "regimen": "alcista" if price > s["ema_t"][i] else "bajista",
            "adx": s["adx"][i],
            "emas": "alcista" if s["ema_f"][i] > s["ema_s"][i] else "bajista",
            "entrada": pos["entry_price"] if pos else None,
            "stop": pos["stop"] if pos else None,
            "pnl_pct": (price / pos["entry_price"] - 1) * 100 if pos else None,
            "pendiente": "compra" if acc.pending_entry else ("venta" if acc.pending_exit else None),
            "capital": acc.equity(price)}


def cycle(state, store, client):
    """Descarga velas, procesa las nuevas con el motor y guarda el estado. Devuelve los
    open_time de las últimas velas cerradas (para calcular el próximo cierre)."""
    strategy = Strategy(**state["params"])
    engine = Engine(strategy)
    step = interval_ms(state["intervalo"])
    last_times = []
    for sym in state["simbolos"]:
        prev_pos = state["cuentas"][sym]["position"]
        acc = Account.from_dict(sym, state["cuentas"][sym])
        k = client.klines(sym, state["intervalo"], limit=WINDOW)
        times, n = k["open_time"], len(k["close"])
        if n <= strategy.warmup:
            store.log(f"{sym}: historial insuficiente ({n} velas); se omite en este ciclo")
            continue
        s = strategy.prepare(k)
        if acc.last_open_time is None:
            # arranca en liquidez: no reconstruye operaciones que habrían ocurrido antes
            acc.last_open_time = times[-1]
            store.log(f"{sym}: inicio en liquidez; la primera vela evaluada cierra en "
                      f"{fmt_time(times[-1] + 2 * step)} UTC")
        else:
            if times[0] > acc.last_open_time + step:
                store.log(f"{sym}: AVISO, hay velas sin procesar anteriores a {fmt_time(times[0])}")
            for i in range(strategy.warmup, n):
                if times[i] > acc.last_open_time:
                    engine.process_bar(acc, s, i, paused=state["pausado"])
        for t in acc.trades:
            store.log(f"{sym}: VENTA ({t.reason}) {fmt_time(t.entry_time)} -> {fmt_time(t.exit_time)}  "
                      f"{fmt_price(t.entry_price)} -> {fmt_price(t.exit_price)}  {fmt_pct(t.pnl_pct)}")
        if acc.position and (prev_pos is None or acc.position["entry_time"] != prev_pos["entry_time"]):
            store.log(f"{sym}: COMPRA a {fmt_price(acc.position['entry_price'])}, "
                      f"stop inicial {fmt_price(acc.position['stop'])}")
        store.append_trades(acc.trades)
        store.append_equity([(t, sym, e) for t, e in acc.equity_curve])
        state["cuentas"][sym] = acc.to_dict()
        state["ultimo"][sym] = snapshot(s, n - 1, acc)
        last_times.append(times[-1])
    state["ultimo_ciclo"] = now_iso()
    store.save_state(state)
    return last_times


def print_status(state):
    cols = ["símbolo", "precio", "régimen", "ADX", "EMAs", "posición", "stop", "P&L", "capital"]
    rows, total, last_candle = [], 0.0, None
    for sym in state["simbolos"]:
        u = state["ultimo"].get(sym)
        if not u:
            continue
        total += u["capital"]
        last_candle = max(last_candle or 0, u["vela"])  # apertura de la última vela procesada
        if u["entrada"]:
            position = f"compra a {fmt_price(u['entrada'])}"
        elif u["pendiente"] == "compra":
            position = "compra en próxima apertura"
        else:
            position = "-"
        rows.append([sym, fmt_price(u["precio"]), u["regimen"], fmt(u["adx"]), u["emas"], position,
                     fmt_price(u["stop"]) if u["stop"] else "-",
                     fmt_pct(u["pnl_pct"]) if u["pnl_pct"] is not None else "-",
                     f"{u['capital']:,.2f}"])
    if not rows:
        print("Sin datos de mercado todavía.")
        return
    change = (total / state["capital_inicial"] - 1) * 100
    print(f"\nPaper trading · velas {state['intervalo']} · última vela cerrada "
          f"{fmt_time(last_candle + interval_ms(state['intervalo']))} UTC · capital {total:,.2f} USDT ({fmt_pct(change)}) · "
          f"{'PAUSADO (sin compras nuevas)' if state['pausado'] else 'activo'}")
    print(render_table(cols, rows))


def wait_until(target):
    """Duerme hasta `target` (segundos de epoch) comprobando el reloj real en tramos cortos.
    En Windows, time.sleep no avanza mientras el equipo está suspendido: una sola espera larga
    despertaría tan tarde como durase la suspensión. Devuelve los segundos de retraso al despertar."""
    while True:
        remaining = target - time.time()
        if remaining <= 0:
            return -remaining
        time.sleep(min(remaining, WAIT_CHUNK_SECONDS))


def run_loop(store, client, once):
    while True:
        state = store.load_state()  # releer permite que --pausar/--reanudar actúen sobre el bucle
        try:
            last_times = cycle(state, store, client)
            print_status(state)
        except Exception as exc:  # errores de red o de la API: se registran y se reintenta
            store.log(f"error en el ciclo: {exc!r}")
            if once:
                raise
            time.sleep(RETRY_SECONDS)
            continue
        if once:
            return
        step = interval_ms(state["intervalo"])
        # la vela en curso abrió en última+step y cierra en última+2·step
        next_close = max(last_times) + 2 * step if last_times else time.time() * 1000 + step
        target = max(next_close / 1000 + 5, time.time() + 5)
        print(f"Próximo cierre de vela: {fmt_time(next_close)} UTC; esperando {(target - time.time()) / 60:.1f} min "
              f"(Ctrl+C para salir)", flush=True)
        late = wait_until(target)
        if late > LATE_WARN_SECONDS:
            store.log(f"ciclo retrasado {late / 60:.0f} min (equipo suspendido o sin CPU); se procesan las velas pendientes")


# --- informe de validación ----------------------------------------------------

def compare_row(name, live, expected, fmt_fn, judge):
    lv = live if live is not None else ind.NAN
    ev = expected if expected is not None else ind.NAN
    return [name, fmt_fn(lv), fmt_fn(ev), judge(lv, ev)]


def report(store):
    if not store.exists():
        raise SystemExit("No hay estado de paper trading todavía; ejecuta primero paper_trader.py.")
    state = store.load_state()
    trades = store.read_trades()
    curves = store.read_equity()
    interval, capital = state["intervalo"], state["capital_inicial"]
    days = (datetime.now(timezone.utc) - datetime.fromisoformat(state["creado"])).total_seconds() / 86400

    print("=== Paper trading: informe de validación ===")
    print(f"Inicio {state['creado']} · {days:.1f} días en marcha · último ciclo {state['ultimo_ciclo']}")
    print_status(state)

    baseline = store.load_baseline()
    expected, label = None, None
    if baseline:
        if baseline.get("fuera_de_muestra"):
            oos = baseline["fuera_de_muestra"]
            expected, label = oos["combinado"], f"backtest fuera de muestra {oos['desde']} -> {oos['hasta']}"
        else:
            expected, label = baseline["combinado"], f"backtest {baseline['desde']} -> {baseline['hasta']}"
        if baseline.get("params") != state["params"]:
            print("\nAVISO: los parámetros de baseline.json no son los que usa este paper trading.")
    exp = expected or {}

    if not curves:
        print("\nAún no se ha procesado ninguna vela cerrada: no hay métricas en vivo que comparar.")
        if expected:
            print(f"Referencia ({label}): retorno {fmt_pct(exp['retorno_pct'])}, caída máxima "
                  f"{fmt(exp['max_dd_pct'])}%, {exp['operaciones']} operaciones, acierto "
                  f"{fmt(exp['acierto_pct'])}%, factor beneficio {fmt(exp['factor_beneficio'])}")
        return
    symbols = state["simbolos"]
    combined = combine_equity_curves([curves.get(s, []) for s in symbols],
                                     [state["cuentas"][s]["capital_inicial"] for s in symbols])
    live = compute_metrics(combined, trades, capital, interval)
    enough = live["operaciones"] >= MIN_TRADES_JUDGE

    def judge_dd(lv, ev):
        if ind.isnan(ev):
            return "sin referencia"
        return "ALERTA" if lv > DD_ALERT_FACTOR * ev else f"OK (umbral {DD_ALERT_FACTOR * ev:.1f}%)"

    def judge_better_high(lv, ev):
        if not enough:
            return f"pocas operaciones (mín. {MIN_TRADES_JUDGE})"
        if ind.isnan(ev) or ind.isnan(lv):
            return "sin referencia"
        return "OK" if lv >= 0.7 * ev else "por debajo"

    pct = lambda v: fmt(v) + "%" if not ind.isnan(v) else "-"
    rows = [
        ["velas procesadas", str(live["velas"]), str(exp.get("velas", "-")), ""],
        ["operaciones cerradas", str(live["operaciones"]), str(exp.get("operaciones", "-")), ""],
        compare_row("retorno", live["retorno_pct"], exp.get("retorno_pct"), fmt_pct, lambda a, b: ""),
        compare_row("caída máxima", live["max_dd_pct"], exp.get("max_dd_pct"), pct, judge_dd),
        compare_row("acierto", live["acierto_pct"], exp.get("acierto_pct"), pct, judge_better_high),
        compare_row("factor beneficio", live["factor_beneficio"], exp.get("factor_beneficio"), fmt,
                    judge_better_high),
        compare_row("media por operación", live["media_op_pct"], exp.get("media_op_pct"), fmt_pct,
                    judge_better_high),
    ]
    print(f"\nComparación con {label or 'el backtest (no hay baseline.json)'}:")
    print(render_table(["métrica", "en vivo", "backtest", "estado"], rows))

    alerts, notes = [], []
    if expected and live["max_dd_pct"] > DD_ALERT_FACTOR * expected["max_dd_pct"]:
        alerts.append("la caída máxima en vivo supera 1,5 veces la del backtest: PAUSAR las compras "
                      "y revisar si el mercado ha cambiado de régimen")
    if enough:
        if live["media_op_pct"] < 0 or (not ind.isnan(live["factor_beneficio"]) and live["factor_beneficio"] < 1):
            alerts.append("con 20+ operaciones el resultado medio es negativo: la estrategia no "
                          "replica el backtest en vivo")
    else:
        notes.append(f"aún hay pocas operaciones ({live['operaciones']}) para juzgar la rentabilidad")
    if days < 30:
        notes.append("menos de 30 días en marcha: el periodo es corto")
    if not expected:
        notes.append("no hay baseline.json: ejecuta backtest.py --validar --guardar-base para tener referencia")

    print("\nVeredicto: " + ("REVISAR" if alerts else "SEGUIR"))
    for a in alerts:
        print(f"  ! {a}")
    for n in notes:
        print(f"  - {n}")


# --- programa -----------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Paper trading de la estrategia de tendencia (Binance Spot)")
    parser.add_argument("--simbolos", nargs="+", help="pares a operar (por defecto: los de la base o BTC/ETH/SOL)")
    parser.add_argument("--intervalo", help="intervalo de vela (por defecto: el de la base o 4h)")
    parser.add_argument("--capital", type=float, default=10_000, help="capital virtual total")
    parser.add_argument("--estado", default="estado", help="carpeta de estado, registros y base")
    parser.add_argument("--una-vez", action="store_true", help="procesa un ciclo y termina")
    parser.add_argument("--informe", action="store_true", help="muestra la validación y termina")
    parser.add_argument("--pausar", action="store_true", help="bloquea las compras nuevas")
    parser.add_argument("--reanudar", action="store_true", help="vuelve a permitir compras")
    parser.add_argument("--reiniciar", action="store_true", help="archiva el estado actual y termina")
    args = parser.parse_args()

    store = Store(args.estado)
    if args.informe:
        report(store)
        return
    if args.reiniciar:
        dest = store.archive()
        print(f"Estado archivado en {dest}" if dest else "No había estado que archivar.")
        return
    if args.pausar or args.reanudar:
        if not store.exists():
            raise SystemExit("No hay estado de paper trading todavía.")
        state = store.load_state()
        state["pausado"] = bool(args.pausar)
        store.save_state(state)
        store.log("compras nuevas PAUSADAS" if args.pausar else "compras nuevas REANUDADAS")
        return

    if store.exists():
        state = store.load_state()
        if args.simbolos and sorted(args.simbolos) != sorted(state["simbolos"]):
            print(f"AVISO: ya hay un paper trading en marcha con {state['simbolos']}; "
                  f"para cambiar de símbolos usa --reiniciar primero.")
    else:
        baseline = store.load_baseline() or {}
        symbols = [s.upper() for s in args.simbolos] if args.simbolos else baseline.get("simbolos", DEFAULT_SYMBOLS)
        interval = args.intervalo or baseline.get("intervalo", "4h")
        params = baseline.get("params") or Strategy().p
        Strategy(**params)  # valida los parámetros antes de guardar nada
        state = new_state(symbols, interval, args.capital, params)
        store.save_state(state)
        store.log(f"nuevo paper trading: {symbols} en {interval}, capital {args.capital:,.0f} USDT, "
                  f"parámetros {'de la base' if baseline else 'por defecto'}")
        print(Strategy(**params).describe())

    try:
        run_loop(store, BinanceClient(), args.una_vez)
    except KeyboardInterrupt:
        print("\nDetenido. El estado queda guardado; al volver a ejecutar continúa donde se quedó.")


if __name__ == "__main__":
    main()
