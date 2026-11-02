"""Backtest de la estrategia de tendencia sobre velas históricas de Binance.

Uso:
  python backtest.py                                     # BTC, ETH y SOL en 4h desde 2021
  python backtest.py --simbolos BTCUSDT --intervalo 1d --desde 2020-01-01 --operaciones
  python backtest.py --param entrada=ruptura --param stop_atr=2.5
  python backtest.py --validar                           # ajuste en muestra + prueba fuera de muestra
  python backtest.py --validar --guardar-base            # guarda estado/baseline.json para el paper trading

Todo es simulación: no se envía ninguna orden. Los resultados pasados no garantizan nada.
"""
import argparse
import itertools
import json
import math
import os
import statistics
import time
from bisect import bisect_left
from datetime import datetime, timezone

from binance_client import BinanceClient
from data import fmt_time, load_history, parse_date
from engine import (FEE_PCT, SLIPPAGE_PCT, Account, Engine, buy_and_hold, combine_equity_curves,
                    compute_metrics, max_drawdown_pct)
from strategy import PARAM_GRID, Strategy
from utils import fmt, fmt_pct, fmt_price, render_table

BASELINE_PATH = os.path.join("estado", "baseline.json")
MIN_TRADES = 5  # por debajo, una combinación no se considera evaluable en el ajuste


def parse_params(items):
    params = {}
    for item in items:
        key, _, raw = item.partition("=")
        if not raw:
            raise SystemExit(f"--param espera CLAVE=VALOR, no {item!r}")
        for cast in (int, float):
            try:
                params[key] = cast(raw)
                break
            except ValueError:
                continue
        else:
            params[key] = raw
    return params


# --- simulación ---------------------------------------------------------------

def run_prepared(strategy, s, symbol, capital, start=0, end=None):
    """Simula un símbolo sobre las series ya preparadas entre los índices [start, end)."""
    n = len(s["close"])
    start = max(strategy.warmup, start)
    end = n if end is None else min(end, n)
    acc = Account(symbol, capital)
    engine = Engine(strategy)
    for i in range(start, end):
        engine.process_bar(acc, s, i)
    bh = buy_and_hold(s, start, end, capital) if end > start else None
    return acc, bh


def simulate_all(strategy, data, capital_each, bounds=None):
    accounts, bhs = {}, {}
    for sym, k in data.items():
        start, end = bounds[sym] if bounds else (0, None)
        accounts[sym], bhs[sym] = run_prepared(strategy, strategy.prepare(k), sym, capital_each, start, end)
    return accounts, bhs


def portfolio_metrics(accounts, interval):
    curves = [a.equity_curve for a in accounts.values()]
    capitals = [a.capital_inicial for a in accounts.values()]
    trades = sorted((t for a in accounts.values() for t in a.trades), key=lambda t: t.exit_time)
    m = compute_metrics(combine_equity_curves(curves, capitals), trades, sum(capitals), interval)
    # la exposición de la cartera es la media de la de cada símbolo; sumarlas la sobrestimaría
    per_symbol = [compute_metrics(a.equity_curve, a.trades, a.capital_inicial, interval)
                  .get("exposicion_pct", math.nan) for a in accounts.values()]
    per_symbol = [x for x in per_symbol if not math.isnan(x)]
    if per_symbol:
        m["exposicion_pct"] = statistics.mean(per_symbol)
    return m


def portfolio_bh(bhs, capital_each):
    curves = [b["curva"] for b in bhs.values() if b]
    if not curves:
        return {"retorno_pct": math.nan, "max_dd_pct": math.nan}
    combined = combine_equity_curves(curves, [capital_each] * len(curves))
    values = [e for _, e in combined]
    return {"retorno_pct": (values[-1] / (capital_each * len(curves)) - 1) * 100,
            "max_dd_pct": max_drawdown_pct(values)}


# --- informes -----------------------------------------------------------------

COLS = ["símbolo", "retorno", "CAGR", "caída máx", "Sharpe", "ops", "acierto", "F.benef",
        "media/op", "exposición", "B&H ret", "B&H caída"]


def metrics_row(name, m, bh):
    return [name, fmt_pct(m.get("retorno_pct")), fmt_pct(m.get("cagr_pct")),
            fmt(m.get("max_dd_pct", math.nan)) + "%", fmt(m.get("sharpe", math.nan)),
            str(m.get("operaciones", 0)), fmt(m.get("acierto_pct", math.nan)) + "%",
            fmt(m.get("factor_beneficio", math.nan)), fmt_pct(m.get("media_op_pct")),
            fmt(m.get("exposicion_pct", math.nan)) + "%",
            fmt_pct(bh["retorno_pct"]) if bh else "-",
            (fmt(bh["max_dd_pct"]) + "%") if bh else "-"]


def report(title, accounts, bhs, interval, capital_each, show_trades=False):
    print(f"\n=== {title} ===")
    rows, results = [], {}
    for sym, acc in accounts.items():
        m = compute_metrics(acc.equity_curve, acc.trades, capital_each, interval)
        bh = bhs[sym]
        results[sym] = {**m, "bh_retorno_pct": bh["retorno_pct"], "bh_max_dd_pct": bh["max_dd_pct"],
                        "posicion_abierta": acc.position is not None}
        rows.append(metrics_row(sym, m, bh))
    combined = portfolio_metrics(accounts, interval)
    combined_bh = portfolio_bh(bhs, capital_each)
    rows.append(metrics_row("CARTERA", combined, combined_bh))
    print(render_table(COLS, rows))
    open_syms = [sym for sym, acc in accounts.items() if acc.position]
    if open_syms:
        print(f"Posición abierta al final (valorada a mercado): {', '.join(open_syms)}")
    if show_trades:
        for sym, acc in accounts.items():
            print_trades(sym, acc.trades)
    return results, {**combined, "bh_retorno_pct": combined_bh["retorno_pct"],
                     "bh_max_dd_pct": combined_bh["max_dd_pct"]}


def print_trades(symbol, trades, last=15):
    print(f"\nÚltimas operaciones de {symbol} ({len(trades)} en total):")
    if not trades:
        print("  ninguna")
        return
    cols = ["entrada", "salida", "precio entrada", "precio salida", "resultado", "motivo"]
    rows = [[fmt_time(t.entry_time), fmt_time(t.exit_time), fmt_price(t.entry_price),
             fmt_price(t.exit_price), fmt_pct(t.pnl_pct), t.reason] for t in trades[-last:]]
    print(render_table(cols, rows))


# --- validación: ajuste en muestra / prueba fuera de muestra -------------------

def score(m):
    """Retorno por unidad de caída máxima; inevaluable con muy pocas operaciones."""
    if m.get("operaciones", 0) < MIN_TRADES:
        return -math.inf
    return m["retorno_pct"] / max(m["max_dd_pct"], 1.0)


def validate(default, data, capital_each, interval, frac, show_trades):
    t0 = min(k["open_time"][0] for k in data.values())
    t1 = max(k["open_time"][-1] for k in data.values())
    split_time = t0 + frac * (t1 - t0)
    split = {sym: bisect_left(k["open_time"], split_time) for sym, k in data.items()}
    in_bounds = {sym: (0, split[sym]) for sym in data}
    out_bounds = {sym: (split[sym], None) for sym in data}
    print(f"\nAjuste: {fmt_time(t0)} -> {fmt_time(split_time)}   Prueba: {fmt_time(split_time)} -> {fmt_time(t1)}")

    combos = [dict(zip(PARAM_GRID, vals)) for vals in itertools.product(*PARAM_GRID.values())]
    prepared = {}
    results = []
    started = time.time()
    for n, combo in enumerate(combos, 1):
        try:
            strat = Strategy(**{**default.p, **combo})
        except ValueError:
            continue  # combinación incoherente (p. ej. ema_rapida >= ema_lenta)
        key = (strat.p["ema_rapida"], strat.p["ema_lenta"])
        if key not in prepared:
            prepared[key] = {sym: strat.prepare(k) for sym, k in data.items()}
        in_acc, out_acc = {}, {}
        for sym in data:
            s = prepared[key][sym]
            in_acc[sym], _ = run_prepared(strat, s, sym, capital_each, *in_bounds[sym])
            out_acc[sym], _ = run_prepared(strat, s, sym, capital_each, *out_bounds[sym])
        in_scores = [score(compute_metrics(a.equity_curve, a.trades, capital_each, interval))
                     for a in in_acc.values()]
        results.append({"combo": combo, "score": statistics.mean(in_scores),
                        "in": portfolio_metrics(in_acc, interval),
                        "out": portfolio_metrics(out_acc, interval)})
        if n % 10 == 0 or n == len(combos):
            print(f"  evaluadas {n}/{len(combos)} combinaciones ({time.time() - started:.0f}s)", flush=True)

    best = max(results, key=lambda r: r["score"])
    if best["score"] == -math.inf:
        print("\nAVISO: ninguna combinación alcanza 5 operaciones por símbolo en el ajuste; "
              "se mantienen los parámetros por defecto.")
        chosen = dict(default.p)
    else:
        chosen = {**default.p, **best["combo"]}
        print(f"\nMejor combinación en el ajuste: {best['combo']}  "
              f"(cartera: {fmt_pct(best['in']['retorno_pct'])}, caída {fmt(best['in']['max_dd_pct'])}%, "
              f"{best['in']['operaciones']} ops)")

    # robustez: ¿la mayoría de combinaciones funciona, o solo la "ganadora"?
    in_pos = sum(r["in"]["retorno_pct"] > 0 for r in results) / len(results) * 100
    out_pos = sum(r["out"]["retorno_pct"] > 0 for r in results) / len(results) * 100
    out_median = statistics.median(r["out"]["retorno_pct"] for r in results)
    print(f"Robustez de la rejilla ({len(results)} combinaciones): rentables en ajuste {in_pos:.0f}%, "
          f"en prueba {out_pos:.0f}%; mediana del retorno en prueba {fmt_pct(out_median)}")

    tuned = Strategy(**chosen)
    acc_t, bh_t = simulate_all(tuned, data, capital_each, out_bounds)
    acc_d, bh_d = simulate_all(default, data, capital_each, out_bounds)
    res_t, comb_t = report("FUERA DE MUESTRA con parámetros ajustados", acc_t, bh_t, interval,
                           capital_each, show_trades)
    res_d, comb_d = report("FUERA DE MUESTRA con parámetros por defecto", acc_d, bh_d, interval,
                           capital_each)

    print("\nLectura:")
    bh_ret = comb_t["bh_retorno_pct"]
    if comb_t["retorno_pct"] <= 0:
        print("  - La estrategia ajustada PIERDE fuera de muestra: no está validada con estos datos.")
    elif comb_t["retorno_pct"] < bh_ret and comb_t["max_dd_pct"] < comb_t["bh_max_dd_pct"]:
        print("  - Gana menos que comprar y mantener, pero con menor caída máxima: "
              "su ventaja es de riesgo, no de rentabilidad.")
    elif comb_t["retorno_pct"] >= bh_ret:
        print("  - Supera a comprar y mantener fuera de muestra con estos parámetros.")
    else:
        print("  - Gana menos que comprar y mantener y no reduce la caída: sin ventaja clara.")
    if out_pos < 50:
        print("  - Menos de la mitad de las combinaciones son rentables en la prueba: el resultado "
              "depende mucho de los parámetros (riesgo de sobreajuste).")
    if abs(comb_t["retorno_pct"] - comb_d["retorno_pct"]) < 1e-9:
        print("  - Los parámetros ajustados coinciden con los de defecto.")
    elif comb_t["retorno_pct"] < comb_d["retorno_pct"]:
        print("  - Los parámetros por defecto lo hacen MEJOR que los ajustados fuera de muestra: "
              "el ajuste no aporta.")

    return {"params": chosen, "ajuste": {"desde": fmt_time(t0), "hasta": fmt_time(split_time),
                                          "mejor": best["in"] if best["score"] > -math.inf else None,
                                          "rejilla_rentable_pct": in_pos},
            "fuera_de_muestra": {"desde": fmt_time(split_time), "hasta": fmt_time(t1),
                                 "por_simbolo": res_t, "combinado": comb_t,
                                 "rejilla_rentable_pct": out_pos, "mediana_rejilla_pct": out_median}}


# --- programa -------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Backtest de la estrategia de tendencia (Binance Spot)")
    parser.add_argument("--simbolos", nargs="+", default=["BTCUSDT", "ETHUSDT", "SOLUSDT"])
    parser.add_argument("--intervalo", default="4h")
    parser.add_argument("--desde", default="2021-01-01", help="fecha inicial UTC (AAAA-MM-DD)")
    parser.add_argument("--hasta", help="fecha final UTC; por defecto, hoy")
    parser.add_argument("--capital", type=float, default=10_000,
                        help="capital virtual total, repartido a partes iguales entre símbolos")
    parser.add_argument("--param", action="append", default=[], metavar="CLAVE=VALOR",
                        help="sobrescribe un parámetro de la estrategia (repetible)")
    parser.add_argument("--validar", action="store_true",
                        help="ajusta en la primera parte del periodo y prueba en la última")
    parser.add_argument("--ajuste", type=float, default=0.7,
                        help="fracción del periodo dedicada al ajuste con --validar")
    parser.add_argument("--operaciones", action="store_true", help="lista las últimas operaciones")
    parser.add_argument("--guardar-base", action="store_true",
                        help=f"guarda parámetros y métricas en {BASELINE_PATH} para el paper trading")
    args = parser.parse_args()

    strategy = Strategy(**parse_params(args.param))
    client = BinanceClient()
    start_ms = parse_date(args.desde)
    end_ms = parse_date(args.hasta) if args.hasta else None

    data = {}
    for sym in args.simbolos:
        print(f"Cargando {sym} {args.intervalo}...", flush=True)
        k = load_history(client, sym, args.intervalo, start_ms, end_ms)
        if len(k["close"]) < strategy.warmup + 50:
            print(f"  {sym}: solo {len(k['close'])} velas, insuficientes; se omite")
            continue
        data[sym] = k
    if not data:
        raise SystemExit("Sin datos suficientes para ningún símbolo.")
    capital_each = args.capital / len(data)

    t0 = min(k["open_time"][0] for k in data.values())
    t1 = max(k["open_time"][-1] for k in data.values())
    print(f"\nPeriodo {fmt_time(t0)} -> {fmt_time(t1)} UTC · velas {args.intervalo} · "
          f"capital {args.capital:,.0f} USDT ({capital_each:,.0f} por símbolo) · "
          f"comisión {FEE_PCT}% + deslizamiento {SLIPPAGE_PCT}% por operación")
    print(strategy.describe())

    baseline = {"creado": datetime.now(timezone.utc).isoformat(timespec="minutes"),
                "intervalo": args.intervalo, "simbolos": list(data), "capital": args.capital,
                "fee_pct": FEE_PCT, "slippage_pct": SLIPPAGE_PCT,
                "desde": fmt_time(t0), "hasta": fmt_time(t1)}
    if args.validar:
        baseline.update(validate(strategy, data, capital_each, args.intervalo, args.ajuste,
                                 args.operaciones))
    else:
        accounts, bhs = simulate_all(strategy, data, capital_each)
        per_symbol, combined = report("RESULTADO EN TODO EL PERIODO", accounts, bhs, args.intervalo,
                                      capital_each, args.operaciones)
        baseline.update({"params": strategy.p, "por_simbolo": per_symbol, "combinado": combined})

    if args.guardar_base:
        os.makedirs(os.path.dirname(BASELINE_PATH), exist_ok=True)
        with open(BASELINE_PATH, "w", encoding="utf-8") as fh:
            json.dump(baseline, fh, indent=2, ensure_ascii=False)
        print(f"\nBase guardada en {BASELINE_PATH}")


if __name__ == "__main__":
    main()
