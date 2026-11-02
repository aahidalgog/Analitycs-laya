"""Estrategia de seguimiento de tendencia, solo largos (mercado spot).

Reglas, todas evaluadas sobre velas cerradas del mismo intervalo:

  Régimen:      cierre > EMA(ema_tendencia)         -> solo se compra con el mercado alcista
  Fuerza:       ADX(adx_periodo) >= adx_min          -> evita mercados laterales
  Disparador:   "cruce":   EMA(ema_rapida) > EMA(ema_lenta)
                "ruptura": cierre > máximo de las ruptura_n velas anteriores
  Compra:       cuando las tres condiciones se cumplen a la vez y NO se cumplían
                en la vela anterior (así no se recompra nada más saltar un stop)
  Stop inicial: entrada - stop_atr * ATR(atr_periodo)
  Stop móvil:   máximo cierre desde la entrada - stop_atr * ATR; solo sube, nunca baja
  Venta:        EMA(ema_rapida) < EMA(ema_lenta), o el stop
  Tamaño:       se arriesga riesgo_pct % del capital hasta el stop inicial,
                con un máximo del 100 % del capital (sin apalancamiento)
  Ejecución:    señales al cierre de la vela, órdenes en la apertura de la siguiente;
                el stop se ejecuta dentro de la vela cuando el mínimo lo toca
"""
import indicators as ind

DEFAULT_PARAMS = {
    "entrada": "cruce",     # "cruce" o "ruptura"
    "ema_rapida": 20,
    "ema_lenta": 50,
    "ema_tendencia": 200,
    "adx_min": 20,
    "adx_periodo": 14,
    "ruptura_n": 20,
    "atr_periodo": 14,
    "stop_atr": 3.0,
    "riesgo_pct": 2.0,      # % del capital que se pierde si salta el stop inicial
}

# Rejilla para el ajuste en la muestra de entrenamiento (54 combinaciones)
PARAM_GRID = {
    "ema_rapida": [10, 20, 30],
    "ema_lenta": [50, 100],
    "stop_atr": [2.0, 3.0, 4.0],
    "adx_min": [0, 20, 25],
}


class Strategy:
    def __init__(self, **params):
        unknown = set(params) - set(DEFAULT_PARAMS)
        if unknown:
            raise ValueError(f"parámetros desconocidos: {sorted(unknown)}")
        self.p = {**DEFAULT_PARAMS, **params}
        p = self.p
        if not p["ema_rapida"] < p["ema_lenta"] < p["ema_tendencia"]:
            raise ValueError("se requiere ema_rapida < ema_lenta < ema_tendencia")
        if p["entrada"] not in ("cruce", "ruptura"):
            raise ValueError("entrada debe ser 'cruce' o 'ruptura'")

    @property
    def warmup(self):
        """Velas necesarias antes de la primera señal fiable."""
        p = self.p
        return max(p["ema_tendencia"], 3 * p["adx_periodo"], p["atr_periodo"] + 1, p["ruptura_n"] + 1) + 1

    def prepare(self, k):
        """Calcula todas las series que necesitan las señales."""
        p = self.p
        close = k["close"]
        return {
            "open_time": k["open_time"], "open": k["open"], "high": k["high"],
            "low": k["low"], "close": close,
            "ema_f": ind.ema_series(close, p["ema_rapida"]),
            "ema_s": ind.ema_series(close, p["ema_lenta"]),
            "ema_t": ind.ema_series(close, p["ema_tendencia"]),
            "adx": ind.adx_series(k, p["adx_periodo"]),
            "atr": ind.atr_series(k, p["atr_periodo"]),
            "hh": ind.rolling_max_prev(k["high"], p["ruptura_n"]),
        }

    def conditions(self, s, i):
        """(régimen, fuerza, disparador) en la vela i; con NaN cada comparación da False."""
        p = self.p
        regime = s["close"][i] > s["ema_t"][i]
        strength = s["adx"][i] >= p["adx_min"]
        if p["entrada"] == "cruce":
            trigger = s["ema_f"][i] > s["ema_s"][i]
        else:
            trigger = s["close"][i] > s["hh"][i]
        return regime, strength, trigger

    def entry_signal(self, s, i):
        return i >= 1 and all(self.conditions(s, i)) and not all(self.conditions(s, i - 1))

    def exit_signal(self, s, i):
        return s["ema_f"][i] < s["ema_s"][i]

    def stop_distance(self, s, i):
        d = self.p["stop_atr"] * s["atr"][i]
        return d if d > 0 else ind.NAN

    def describe(self):
        p = self.p
        if p["entrada"] == "cruce":
            trigger = f"EMA{p['ema_rapida']} por encima de EMA{p['ema_lenta']}"
        else:
            trigger = f"cierre por encima del máximo de las {p['ruptura_n']} velas anteriores"
        return "\n".join([
            "Compra cuando se cumplen a la vez (y no se cumplían en la vela anterior):",
            f"  - régimen alcista: cierre > EMA{p['ema_tendencia']}",
            f"  - tendencia con fuerza: ADX({p['adx_periodo']}) >= {p['adx_min']}",
            f"  - disparador: {trigger}",
            f"Vende cuando EMA{p['ema_rapida']} cae por debajo de EMA{p['ema_lenta']}, o al saltar el stop",
            f"Stop: {p['stop_atr']} x ATR({p['atr_periodo']}) bajo el máximo cierre desde la entrada (solo sube)",
            f"Tamaño: arriesga el {p['riesgo_pct']}% del capital hasta el stop inicial (máx. 100%, sin apalancamiento)",
            "Ejecución: señales al cierre de vela y órdenes en la apertura siguiente, con comisión y deslizamiento",
        ])
