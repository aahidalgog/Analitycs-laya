"""Motor de simulación compartido por el backtest y el paper trading.

La misma función Engine.process_bar() recorre el histórico en el backtest y procesa
cada vela nueva en vivo, de modo que ambos se comportan exactamente igual:
  - las señales se evalúan al cierre de la vela y se ejecutan en la apertura siguiente
  - el stop se ejecuta dentro de la vela en cuanto el mínimo lo toca
  - cada ejecución paga comisión y deslizamiento
"""
import math
import statistics
from dataclasses import asdict, dataclass

import indicators as ind
from data import candles_per_year, interval_ms

FEE_PCT = 0.1        # comisión taker spot estándar por operación
SLIPPAGE_PCT = 0.05  # deslizamiento estimado por orden a mercado


@dataclass
class Trade:
    symbol: str
    entry_time: int
    exit_time: int
    entry_price: float
    exit_price: float
    qty: float
    pnl: float
    pnl_pct: float
    reason: str

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, d):
        return cls(d["symbol"], int(d["entry_time"]), int(d["exit_time"]), float(d["entry_price"]),
                   float(d["exit_price"]), float(d["qty"]), float(d["pnl"]), float(d["pnl_pct"]),
                   d["reason"])


class Account:
    """Capital virtual asignado a un símbolo: efectivo, posición abierta y órdenes pendientes."""

    STATE_FIELDS = ("capital_inicial", "cash", "position", "pending_entry", "pending_exit",
                    "last_open_time")

    def __init__(self, symbol, capital, fee_pct=FEE_PCT, slippage_pct=SLIPPAGE_PCT):
        self.symbol = symbol
        self.capital_inicial = capital
        self.cash = capital
        self.fee = fee_pct / 100
        self.slip = slippage_pct / 100
        self.position = None       # qty, entry_price, entry_time, entry_fee, stop, highest_close
        self.pending_entry = None  # distancia del stop inicial de la compra que se hará en la próxima apertura
        self.pending_exit = None   # motivo de la venta que se hará en la próxima apertura
        self.last_open_time = None
        self.trades = []
        self.equity_curve = []     # (open_time, capital al cierre) por vela procesada

    def equity(self, price):
        return self.cash + (self.position["qty"] * price if self.position else 0.0)

    def open_long(self, time, price, stop_distance, risk_pct):
        price *= 1 + self.slip
        # tamaño por riesgo: si salta el stop inicial se pierde risk_pct % del capital
        qty_risk = self.cash * risk_pct / 100 / stop_distance
        qty_max = self.cash / (price * (1 + self.fee))  # todo el efectivo, sin apalancamiento
        qty = min(qty_risk, qty_max)
        cost = qty * price
        fee = cost * self.fee
        self.cash -= cost + fee
        self.position = {"qty": qty, "entry_price": price, "entry_time": time, "entry_fee": fee,
                         "stop": price - stop_distance, "highest_close": price}

    def close_long(self, time, price, reason):
        pos = self.position
        price *= 1 - self.slip
        proceeds = pos["qty"] * price
        fee = proceeds * self.fee
        self.cash += proceeds - fee
        cost = pos["qty"] * pos["entry_price"] + pos["entry_fee"]
        pnl = proceeds - fee - cost
        self.trades.append(Trade(self.symbol, pos["entry_time"], time, pos["entry_price"], price,
                                 pos["qty"], pnl, pnl / cost * 100, reason))
        self.position = None

    def to_dict(self):
        return {f: getattr(self, f) for f in self.STATE_FIELDS}

    @classmethod
    def from_dict(cls, symbol, d, fee_pct=FEE_PCT, slippage_pct=SLIPPAGE_PCT):
        acc = cls(symbol, d["capital_inicial"], fee_pct, slippage_pct)
        for f in cls.STATE_FIELDS:
            setattr(acc, f, d[f])
        return acc


class Engine:
    def __init__(self, strategy):
        self.strategy = strategy

    def process_bar(self, account, s, i, paused=False):
        """Procesa la vela i (ya cerrada) de las series `s` preparadas por la estrategia.

        1) ejecuta en la apertura las órdenes decididas al cierre anterior
        2) comprueba el stop dentro de la vela
        3) al cierre, actualiza el stop móvil y decide las órdenes para la próxima apertura
        Con paused=True no se abren posiciones nuevas, pero las abiertas se gestionan igual.
        """
        st = self.strategy
        t, o, l, c = s["open_time"][i], s["open"][i], s["low"][i], s["close"][i]
        pos = account.position

        if pos and account.pending_exit:
            account.close_long(t, o, account.pending_exit)
            pos = None
        account.pending_exit = None
        if account.pending_entry and not pos:
            account.open_long(t, o, account.pending_entry, st.p["riesgo_pct"])
            pos = account.position
        account.pending_entry = None

        if pos and l <= pos["stop"]:
            # si la vela abre ya por debajo del stop (hueco), se ejecuta en la apertura
            account.close_long(t, min(o, pos["stop"]), "stop")
            pos = None

        if pos:
            pos["highest_close"] = max(pos["highest_close"], c)
            dist = st.stop_distance(s, i)
            if not ind.isnan(dist):
                pos["stop"] = max(pos["stop"], pos["highest_close"] - dist)
            if st.exit_signal(s, i):
                account.pending_exit = "señal"
        elif not paused and st.entry_signal(s, i):
            dist = st.stop_distance(s, i)
            if not ind.isnan(dist):
                account.pending_entry = dist

        account.equity_curve.append((t, account.equity(c)))
        account.last_open_time = t


# --- métricas ---------------------------------------------------------------

def max_drawdown_pct(values):
    peak, mdd = -math.inf, 0.0
    for v in values:
        peak = max(peak, v)
        if peak > 0:
            mdd = max(mdd, (peak - v) / peak)
    return mdd * 100


def compute_metrics(equity_curve, trades, capital, interval):
    values = [e for _, e in equity_curve]
    m = {"velas": len(values), "operaciones": len(trades)}
    if not values:
        return m
    final = values[-1]
    step, cpy = interval_ms(interval), candles_per_year(interval)
    years = len(values) / cpy
    rets = [b / a - 1 for a, b in zip(values, values[1:]) if a > 0]

    m["equity_final"] = final
    m["retorno_pct"] = (final / capital - 1) * 100
    m["cagr_pct"] = ((final / capital) ** (1 / years) - 1) * 100 if years > 0 and final > 0 else ind.NAN
    m["max_dd_pct"] = max_drawdown_pct(values)
    sd = statistics.pstdev(rets) if len(rets) > 1 else 0.0
    m["sharpe"] = statistics.mean(rets) / sd * math.sqrt(cpy) if sd > 0 else ind.NAN

    wins = [t for t in trades if t.pnl > 0]
    losses = [t for t in trades if t.pnl <= 0]
    gross_profit = sum(t.pnl for t in wins)
    gross_loss = -sum(t.pnl for t in losses)
    m["acierto_pct"] = len(wins) / len(trades) * 100 if trades else ind.NAN
    m["factor_beneficio"] = (gross_profit / gross_loss if gross_loss > 0
                             else (math.inf if gross_profit > 0 else ind.NAN))
    m["media_op_pct"] = statistics.mean(t.pnl_pct for t in trades) if trades else ind.NAN
    m["media_gan_pct"] = statistics.mean(t.pnl_pct for t in wins) if wins else ind.NAN
    m["media_per_pct"] = statistics.mean(t.pnl_pct for t in losses) if losses else ind.NAN
    streak = worst = 0
    for t in trades:
        streak = streak + 1 if t.pnl <= 0 else 0
        worst = max(worst, streak)
    m["max_perdidas_seguidas"] = worst
    bars = [(t.exit_time - t.entry_time) / step for t in trades]
    m["velas_por_op"] = statistics.mean(bars) if bars else ind.NAN
    m["exposicion_pct"] = sum(b + 1 for b in bars) / len(values) * 100
    return m


def buy_and_hold(s, start, end, capital, fee_pct=FEE_PCT):
    """Comprar en la apertura de `start` y mantener hasta el cierre de `end-1`, con comisiones."""
    fee = fee_pct / 100
    entry = s["open"][start] * (1 + fee)
    curve = [(t, capital * c / entry) for t, c in zip(s["open_time"][start:end], s["close"][start:end])]
    final = capital * s["close"][end - 1] * (1 - fee) / entry
    return {"retorno_pct": (final / capital - 1) * 100,
            "max_dd_pct": max_drawdown_pct([e for _, e in curve]),
            "curva": curve}


def combine_equity_curves(curves, capitals):
    """Suma curvas de varios símbolos alineadas por tiempo. Antes de la primera vela de un
    símbolo cuenta su capital inicial; entre velas, su último valor conocido."""
    times = sorted({t for curve in curves for t, _ in curve})
    total = [0.0] * len(times)
    for curve, capital in zip(curves, capitals):
        lookup = dict(curve)
        last = capital
        for j, t in enumerate(times):
            last = lookup.get(t, last)
            total[j] += last
    return list(zip(times, total))
