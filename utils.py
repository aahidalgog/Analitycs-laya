"""Utilidades de formato compartidas por los scripts."""
import time
import math

from indicators import isnan


def fmt(value):
    """Número compacto (4 cifras significativas) o '-' si falta el dato."""
    if isinstance(value, float):
        if isnan(value):
            return "-"
        if math.isinf(value):
            return "inf"
        return f"{value:,.4g}"
    return str(value)


def fmt_pct(value):
    if value is None or isnan(value):
        return "-"
    return f"{value:+.2f}%"


def fmt_price(price):
    """Precio legible sin notación científica: 82,138.40 · 1.3064 · 0.000004220."""
    if price is None or isnan(price) or price <= 0:
        return fmt(price)
    if price >= 1000:
        return f"{price:,.2f}"
    if price >= 1:
        return f"{price:.4f}"
    return f"{price:.{3 - math.floor(math.log10(price))}f}"  # 4 cifras significativas


def render_table(cols, rows):
    """Tabla de texto: primera columna a la izquierda, el resto a la derecha. rows = listas de str."""
    widths = [max([len(c)] + [len(r[i]) for r in rows]) for i, c in enumerate(cols)]
    lines = []
    for line in [cols] + rows:
        lines.append("  ".join(v.ljust(w) if i == 0 else v.rjust(w)
                               for i, (v, w) in enumerate(zip(line, widths))))
    return "\n".join(lines)


def wait_until(target, chunk=30):
    """Duerme hasta `target` (segundos de epoch) comprobando el reloj real en tramos de `chunk` segundos.
    En Windows, time.sleep no avanza mientras el equipo está suspendido: una sola espera larga despertaría
    tan tarde como durase la suspensión. Devuelve los segundos de retraso al despertar."""
    while True:
        remaining = target - time.time()
        if remaining <= 0:
            return -remaining
        time.sleep(min(remaining, chunk))
