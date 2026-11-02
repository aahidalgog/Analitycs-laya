"""Indicadores técnicos en Python puro sobre velas (dict de listas: open, high, low, close...).

Las funciones *_series devuelven una lista alineada con las velas, con NaN en las
posiciones donde aún no hay historial suficiente para que el indicador sea fiable.
Las versiones escalares devuelven el valor de la última vela (o NaN).
"""
import math

NAN = float("nan")


def isnan(x):
    return isinstance(x, float) and math.isnan(x)


def _ewm(values, alpha):
    """Media exponencial recursiva, sembrada con el primer valor."""
    out = []
    prev = None
    for v in values:
        prev = v if prev is None else alpha * v + (1 - alpha) * prev
        out.append(prev)
    return out


def _wilder(values, period):
    return _ewm(values, 1 / period)


def _mask(series, valid_from):
    """Sustituye por NaN las posiciones anteriores a valid_from (historial insuficiente)."""
    cut = min(valid_from, len(series))
    return [NAN] * cut + series[cut:]


def _last(series):
    return series[-1] if series else NAN


# --- medias y osciladores ---------------------------------------------------

def ema_series(values, period):
    # exigir `period` velas evita dar por buena una EMA200 calculada con 30
    return _mask(_ewm(values, 2 / (period + 1)), period - 1)


def ema(values, period):
    return _last(ema_series(values, period))


def rsi_series(close, period=14):
    if len(close) < 2:
        return [NAN] * len(close)
    deltas = [b - a for a, b in zip(close, close[1:])]
    gains = _wilder([max(d, 0.0) for d in deltas], period)
    losses = _wilder([max(-d, 0.0) for d in deltas], period)
    out = [NAN]
    for g, l in zip(gains, losses):
        if l == 0:
            out.append(100.0 if g > 0 else 50.0)
        else:
            out.append(100 - 100 / (1 + g / l))
    return _mask(out, period)


def rsi(close, period=14):
    return _last(rsi_series(close, period))


# --- volatilidad y tendencia -------------------------------------------------

def true_ranges(k):
    high, low, close = k["high"], k["low"], k["close"]
    if not close:
        return []
    trs = [high[0] - low[0]]
    for i in range(1, len(close)):
        trs.append(max(high[i] - low[i], abs(high[i] - close[i - 1]), abs(low[i] - close[i - 1])))
    return trs


def atr_series(k, period=14):
    return _mask(_wilder(true_ranges(k), period), period)


def atr_pct_series(k, period=14):
    """ATR como % del precio: volatilidad comparable entre monedas."""
    return [NAN if isnan(a) or c == 0 else a / c * 100
            for a, c in zip(atr_series(k, period), k["close"])]


def atr_pct(k, period=14):
    return _last(atr_pct_series(k, period))


def adx_series(k, period=14):
    """Fuerza de la tendencia (no su dirección). >25 suele considerarse tendencia."""
    high, low = k["high"], k["low"]
    if not high:
        return []
    plus_dm, minus_dm = [0.0], [0.0]
    for i in range(1, len(high)):
        up, down = high[i] - high[i - 1], low[i - 1] - low[i]
        plus_dm.append(up if up > down and up > 0 else 0.0)
        minus_dm.append(down if down > up and down > 0 else 0.0)
    # DI+ = 100·DM+/ATR y DI- = 100·DM-/ATR: el ATR se cancela en el cociente del DX
    plus, minus = _wilder(plus_dm, period), _wilder(minus_dm, period)
    dx = [100 * abs(p - m) / (p + m) if p + m > 0 else 0.0 for p, m in zip(plus, minus)]
    return _mask(_wilder(dx, period), 3 * period - 1)


def adx(k, period=14):
    return _last(adx_series(k, period))


def rolling_max_prev(values, n):
    """Máximo de las n velas ANTERIORES a cada posición (sin incluir la actual)."""
    out = [NAN] * len(values)
    for i in range(n, len(values)):
        out[i] = max(values[i - n:i])
    return out


def pct_return(close, periods):
    if len(close) <= periods or close[-1 - periods] == 0:
        return NAN
    return (close[-1] / close[-1 - periods] - 1) * 100
