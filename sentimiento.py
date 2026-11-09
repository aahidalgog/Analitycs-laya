"""Capa de sentimiento y posicionamiento del mercado (Binance Spot, BTC/ETH/SOL).

Fuentes públicas, sin claves:
  - Índice Fear & Greed de alternative.me (diario desde 2018-02).
  - Funding de los perpetuos USDT-M de Binance (cada 8 h desde 2019-09) y ratio de cuentas largas/cortas (30 días).
  - Titulares por RSS (Google News, Cointelegraph, Decrypt, Bitcoin Magazine, CoinDesk) clasificados con Laya.

Cada lectura incluye además la puntuación compuesta (-100..+100) y las banderas de posicionamiento del skill
sentiment-analysis; son contexto, no bloquean compras.

Usos:
  sentimiento.py              lectura actual; la guarda en estado/sentimiento.csv, titulares.csv y sentimiento.json
  sentimiento.py --validar    ¿anticipan los retornos F&G y funding? ¿mejoran la estrategia como filtro de entradas?
  sentimiento.py --cada 4     lectura cada 4 horas en bucle (con --sin-laya, sin clasificar titulares)
"""
import argparse
import csv
import gc
import html
import io
import json
import math
import os
import re
import statistics
import sys
import time
import xml.etree.ElementTree as ET
from bisect import bisect_left, bisect_right
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import requests

from backtest import portfolio_bh, portfolio_metrics, run_prepared
from binance_client import BinanceClient
from data import fmt_time, interval_ms, load_history, parse_date
from strategy import DEFAULT_PARAMS, Strategy
from utils import fmt, fmt_pct, render_table, wait_until

SYMBOLS = ["BTCUSDT", "ETHUSDT", "SOLUSDT"]
INTERVAL = "4h"
STEP = interval_ms(INTERVAL)
DAY = 86_400_000
HISTORY_START = "2017-01-01"   # misma caché de velas que las validaciones del backtest
FNG_URL = "https://api.alternative.me/fng/?limit=0&format=json"
FAPI = "https://fapi.binance.com"
FUNDING_START = "2019-09-01"
FEEDS = {
    "Google News": "https://news.google.com/rss/search?q=bitcoin+OR+ethereum+OR+solana+OR+crypto&hl=en-US&gl=US&ceid=US:en",
    "Cointelegraph": "https://cointelegraph.com/rss",
    "Decrypt": "https://decrypt.co/feed",
    "Bitcoin Magazine": "https://bitcoinmagazine.com/feed",
    "CoinDesk": "https://www.coindesk.com/arc/outboundfeeds/rss/",
}
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; trading-sentimiento/1.0)"}
HEADLINE_HOURS = 48
CACHE_HOURS = 1
LAYA_MODEL = "convaiinnovations/laya"
FUNDING_WINDOW = 9       # liquidaciones de 8 h = 3 días
HORIZONS = (1, 7, 30)    # días hacia delante
MIN_READINGS = 30
ATOM = "{http://www.w3.org/2005/Atom}"

# Rangos (lo, hi, nombre): un valor v pertenece al rango si lo < v <= hi.
FNG_BUCKETS = [(-1, 24, "miedo extremo (0-24)"), (24, 44, "miedo (25-44)"), (44, 55, "neutral (45-55)"),
               (55, 75, "codicia (56-75)"), (75, 100, "codicia extrema (76-100)")]
FUNDING_BUCKETS = [(-math.inf, -0.01, "negativo (<= -0,01 %)"), (-0.01, 0.0, "algo negativo"),
                   (0.0, 0.01, "normal (0 a 0,01 %)"), (0.01, 0.03, "alto (0,01 a 0,03 %)"),
                   (0.03, math.inf, "muy alto (> 0,03 %)")]
ASSET_WORDS = {"BTCUSDT": {"bitcoin", "btc"}, "ETHUSDT": {"ethereum", "ether", "eth"}, "SOLUSDT": {"solana", "sol"}}

# Filtros de entrada definidos a priori (umbrales habituales, sin optimizar). Reciben el F&G del día y la media
# de 3 días del funding del símbolo en % por 8 h; None cuando no hay dato, y entonces no bloquean.
FILTERS = {
    "sin codicia extrema (F&G >= 76)": lambda fng, fund: fng is None or fng < 76,
    "sin miedo extremo (F&G <= 24)": lambda fng, fund: fng is None or fng > 24,
    "sin funding muy alto (> 0,03 %)": lambda fng, fund: fund is None or fund <= 0.03,
    "sin funding negativo (< 0)": lambda fng, fund: fund is None or fund >= 0,
    "combinado: ni codicia extrema ni funding muy alto":
        lambda fng, fund: (fng is None or fng < 76) and (fund is None or fund <= 0.03),
}

# Preguntas para Laya (clasificador, no generativo). Preguntas "choice" porque "noul" tiende a seguir las etiquetas
# en vez del texto y "score" es su tipo más débil, según la ficha del modelo. La redacción corta se eligió con una
# prueba de 30 titulares etiquetados (26/30 aciertos frente a 18/30 de una redacción larga con palabras clave) y
# otra de 20 titulares de mercado frente a ajenos (16/20 frente a 12/20).
QUESTIONS = {
    "efecto": {"type": "choice",
               "instructions": "Is this headline good news or bad news for cryptocurrency prices?",
               "criteria": {"bullish": "good news for crypto prices", "bearish": "bad news for crypto prices",
                            "neutral": "not news that moves prices"}},
    "alcance": {"type": "choice",
                "instructions": "Could this news move the price of Bitcoin, Ethereum or Solana?",
                "criteria": {"market": "yes, it is relevant to their prices",
                             "other": "no, it is irrelevant to their prices"}},
}
READING_FIELDS = (["fecha", "fng", "fng_clase", "fng_media7"]
                  + [f"{p}_{s}" for s in SYMBOLS for p in ("funding", "ratio_ls")]
                  + ["titulares", "alcistas", "bajistas", "neutrales", "puntuacion"]
                  + [f"puntuacion_{s}" for s in SYMBOLS]
                  + ["velocidad"] + [f"compuesto_{s}" for s in SYMBOLS] + ["banderas"])
# Puntuación compuesta y banderas de posicionamiento (metodología del skill sentiment-analysis). Son contexto:
# en el histórico (--validar) ningún filtro de sentimiento mejora la estrategia.
COMPOSITE_WEIGHTS = {"social": 0.30, "velocidad": 0.15, "fng": 0.30, "funding": 0.25}
COMPOSITE_LABELS = [(-70, "miedo extremo"), (-30, "miedo"), (30, "neutral"), (70, "codicia")]  # > 70: codicia extrema
VELOCITY_DAYS = 7            # lecturas anteriores que forman la base de la velocidad de menciones
VELOCITY_MIN_READINGS = 3
CROWDED_LS = 2.0             # ratio de cuentas largas/cortas a partir del cual el skill habla de largos apiñados
CROWDED_LS_SHORT = 0.5
CROWDED_FUNDING = 0.05       # % por 8 h; con el ratio apiñado, riesgo de liquidaciones en cadena o de short squeeze
TITULAR_FIELDS = ["lectura", "publicado", "fuente", "titulo", "etiqueta", "confianza",
                  "p_alcista", "p_bajista", "p_neutral", "p_mercado", "activos"]


# --- datos --------------------------------------------------------------------

def get_json(url, params=None, timeout=25):
    resp = requests.get(url, params=params, headers=HEADERS, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def _read_cache(path):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    return None


def _write_cache(path, obj):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh)
    os.replace(tmp, path)


def load_fng(cache_dir="data"):
    """[(día_ms, valor)] ascendente. Es pequeño: se descarga entero si la caché tiene más de una hora."""
    path = os.path.join(cache_dir, "fear_greed.json")
    cache = _read_cache(path)
    if cache and time.time() * 1000 - cache["fetched"] < CACHE_HOURS * 3_600_000:
        return [tuple(r) for r in cache["rows"]]
    data = get_json(FNG_URL)["data"]
    rows = sorted((int(d["timestamp"]) * 1000, int(d["value"])) for d in data)
    _write_cache(path, {"fetched": int(time.time() * 1000), "rows": rows})
    return rows


def load_funding(symbol, cache_dir="data"):
    """[(hora_ms, tasa en % por 8 h)] ascendente; descarga solo lo que falta desde la última liquidación cacheada."""
    path = os.path.join(cache_dir, f"funding_{symbol}.json")
    cache = _read_cache(path) or {"rows": []}
    rows = [tuple(r) for r in cache["rows"]]
    cursor = rows[-1][0] + 1 if rows else parse_date(FUNDING_START)
    fetched = False
    while True:
        batch = get_json(f"{FAPI}/fapi/v1/fundingRate", {"symbol": symbol, "startTime": cursor, "limit": 1000})
        batch = [(int(b["fundingTime"]), float(b["fundingRate"]) * 100) for b in batch
                 if int(b["fundingTime"]) >= cursor]
        if not batch:
            break
        rows.extend(batch)
        fetched = True
        cursor = batch[-1][0] + 1
        if len(batch) < 1000:
            break
        time.sleep(0.1)
    if fetched:
        _write_cache(path, {"rows": rows})
    return rows


def load_long_short(symbol, period="4h", limit=180):
    """Ratio de cuentas largas/cortas de los últimos 30 días: [(hora_ms, ratio, % cuentas largas)]."""
    data = get_json(f"{FAPI}/futures/data/globalLongShortAccountRatio",
                    {"symbol": symbol, "period": period, "limit": limit})
    return [(int(d["timestamp"]), float(d["longShortRatio"]), float(d["longAccount"]) * 100) for d in data]


def trailing_mean(rows, window):
    """Media de los últimos `window` valores en cada punto: [(hora_ms, media)]."""
    out, acc = [], []
    for t, v in rows:
        acc.append(v)
        if len(acc) > window:
            acc.pop(0)
        out.append((t, sum(acc) / len(acc)))
    return out


def bucket_name(value, buckets):
    for lo, hi, name in buckets:
        if lo < value <= hi:
            return name
    return "-"


class Timeline:
    """Serie temporal consultable: valor vigente en un instante (el último con marca <= t)."""

    def __init__(self, rows):
        self.times = [r[0] for r in rows]
        self.values = [r[1] for r in rows]

    def at(self, t):
        j = bisect_right(self.times, t) - 1
        return self.values[j] if j >= 0 else None


class Prices:
    """Aperturas de las velas 4h para medir retornos hacia delante desde un instante."""

    def __init__(self, k):
        self.times, self.opens = k["open_time"], k["open"]

    def forward(self, t, days):
        """Retorno % entre la primera vela que abre en o después de t y la que abre `days` días más tarde."""
        j0 = bisect_left(self.times, t)
        j1 = bisect_left(self.times, t + days * DAY)
        if j1 >= len(self.times) or self.times[j0] - t > STEP:
            return None
        return (self.opens[j1] / self.opens[j0] - 1) * 100


# --- titulares y Laya -----------------------------------------------------------

def assets_in(title):
    words = set(re.findall(r"[a-z]+", title.lower()))
    return [sym for sym, ws in ASSET_WORDS.items() if words & ws]


def _parse_time(text):
    if not text:
        return None
    try:
        return int(parsedate_to_datetime(text).timestamp() * 1000)
    except (TypeError, ValueError):
        pass
    try:
        return int(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None


def fetch_headlines(hours=HEADLINE_HOURS):
    """Titulares de las últimas `hours` horas de todas las fuentes RSS, sin duplicados, más recientes primero."""
    cutoff = time.time() * 1000 - hours * 3_600_000
    seen, items = set(), []
    for source, url in FEEDS.items():
        try:
            resp = requests.get(url, headers=HEADERS, timeout=25)
            resp.raise_for_status()
            root = ET.fromstring(resp.content)
        except Exception as exc:  # una fuente caída no debe tumbar la lectura
            print(f"  aviso: {source} no disponible ({exc.__class__.__name__})")
            continue
        for item in root.iter():
            if item.tag not in ("item", ATOM + "entry"):
                continue
            title = (item.findtext("title") or item.findtext(ATOM + "title") or "").strip()
            published = _parse_time(item.findtext("pubDate") or item.findtext(ATOM + "published")
                                    or item.findtext(ATOM + "updated"))
            if not title or (published is not None and published < cutoff):
                continue
            publisher = source
            if source == "Google News" and " - " in title:
                title, publisher = title.rsplit(" - ", 1)
            title = html.unescape(title).strip()
            key = re.sub(r"[^a-z0-9]+", "", title.lower())[:80]
            if not key or key in seen:
                continue
            seen.add(key)
            items.append({"fuente": publisher.strip(), "titulo": title, "publicado": published,
                          "activos": assets_in(title)})
    items.sort(key=lambda h: h["publicado"] or 0, reverse=True)
    return items


def load_laya():
    os.environ.setdefault("USE_TF", "0")  # transformers sondea TensorFlow al importar y puede colgarse
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    import laya  # importación tardía: torch tarda varios segundos y --validar no lo necesita
    t0 = time.time()
    agent = laya.load(LAYA_MODEL)
    print(f"Laya cargado en {time.time() - t0:.0f} s ({LAYA_MODEL}, CPU)")
    return agent


def classify(agent, headlines):
    """Añade a cada titular las probabilidades de efecto (alcista/bajista/neutral) y de alcance de mercado."""
    states = [h["titulo"] for h in headlines]
    results = None
    if hasattr(agent, "predict_batch"):
        try:
            results = agent.predict_batch(states, QUESTIONS)
        except Exception as exc:
            print(f"  aviso: predict_batch falló ({exc.__class__.__name__}); se clasifica uno a uno")
    if results is None:
        results = [agent.predict(s, QUESTIONS) for s in states]
    for h, r in zip(headlines, results):
        answers = r["answers"]
        pe, pa = answers["efecto"]["probabilities"], answers["alcance"]["probabilities"]
        h.update(etiqueta=answers["efecto"]["choice"], confianza=answers["efecto"].get("confidence"),
                 p_alcista=pe["bullish"], p_bajista=pe["bearish"], p_neutral=pe["neutral"], p_mercado=pa["market"])
    return headlines


def weighted_score(headlines):
    """(p_alcista - p_bajista) ponderado por la probabilidad de que el titular sea de mercado; de -1 a +1."""
    total = sum(h["p_mercado"] for h in headlines)
    if not headlines or total == 0:
        return None
    return sum(h["p_mercado"] * (h["p_alcista"] - h["p_bajista"]) for h in headlines) / total


def aggregate(headlines):
    counts = {k: sum(h["etiqueta"] == k for h in headlines) for k in ("bullish", "bearish", "neutral")}
    return {"titulares": len(headlines), "puntuacion": weighted_score(headlines),
            "alcistas": counts["bullish"], "bajistas": counts["bearish"], "neutrales": counts["neutral"],
            "por_activo": {sym: weighted_score([h for h in headlines if sym in h["activos"]]) for sym in SYMBOLS},
            "n_activo": {sym: sum(sym in h["activos"] for h in headlines) for sym in SYMBOLS}}


def composite_score(polarity, velocity, fng, funding_pct):
    """Puntuación compuesta del skill sentiment-analysis, de -100 (miedo extremo) a +100 (codicia extrema):
    0,30 polaridad de titulares + 0,15 velocidad de menciones + 0,30 Fear & Greed + 0,25 funding invertido
    (funding alto = codicia). Cada componente va de -1 a +1; el funding se expresa en % por 8 h, la escala que
    documenta el skill. Sin titulares clasificados la polaridad cuenta como neutra."""
    s_social = max(-1.0, min(1.0, polarity or 0.0))
    s_velocity = min((velocity or 1.0) / 10.0, 1.0)
    s_fng = (fng - 50) / 50.0
    s_funding = max(-1.0, min(1.0, -10.0 * (funding_pct or 0.0)))
    w = COMPOSITE_WEIGHTS
    raw = w["social"] * s_social + w["velocidad"] * s_velocity + w["fng"] * s_fng + w["funding"] * s_funding
    return round(raw * 100, 1)


def composite_label(score):
    for limit, name in COMPOSITE_LABELS:
        if score <= limit:
            return name
    return "codicia extrema"


def mention_velocity(path, now, n_headlines):
    """Titulares de la ventana actual frente a la media de las lecturas de los últimos VELOCITY_DAYS días
    (1,0 si hay menos de VELOCITY_MIN_READINGS lecturas). Sustituye a la velocidad de menciones del skill,
    que necesitaría redes sociales."""
    if not os.path.exists(path):
        return 1.0
    since = now.timestamp() - VELOCITY_DAYS * 86_400
    base = []
    with open(path, encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            try:
                if datetime.fromisoformat(row["fecha"]).timestamp() >= since and float(row["titulares"]) > 0:
                    base.append(float(row["titulares"]))
            except (KeyError, ValueError):
                continue
    if len(base) < VELOCITY_MIN_READINGS:
        return 1.0
    return n_headlines / statistics.mean(base)


def positioning_flags(reading):
    """Banderas de posicionamiento del skill: largos apiñados (ratio de cuentas largas/cortas > 2; con funding
    > 0,05 %/8h, riesgo de liquidaciones en cadena) y cortos apiñados (ratio < 0,5; con funding < -0,05 %,
    riesgo de short squeeze)."""
    flags = []
    for sym in SYMBOLS:
        ratio, funding = reading.get(f"ratio_ls_{sym}"), reading.get(f"funding_{sym}")
        if ratio is None:
            continue
        if ratio > CROWDED_LS:
            extra = " y funding alto: riesgo de liquidaciones" if funding is not None and funding > CROWDED_FUNDING else ""
            flags.append(f"{sym}: largos apiñados (L/C {ratio:.2f}{extra})")
        elif ratio < CROWDED_LS_SHORT:
            extra = (" y funding negativo: riesgo de short squeeze"
                     if funding is not None and funding < -CROWDED_FUNDING else "")
            flags.append(f"{sym}: cortos apiñados (L/C {ratio:.2f}{extra})")
    return flags


# --- lectura actual --------------------------------------------------------------

def append_csv(path, fieldnames, rows):
    """Añade filas; si el archivo existe con menos columnas, lo reescribe con las nuevas (vacías en las filas viejas)."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    header = list(fieldnames)
    if os.path.exists(path):
        with open(path, encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            header = list(reader.fieldnames or [])
            missing = [f for f in fieldnames if f not in header]
            old = list(reader) if missing else None
        if missing:
            header += missing
            tmp = path + ".tmp"
            with open(tmp, "w", newline="", encoding="utf-8") as fh:
                writer = csv.DictWriter(fh, fieldnames=header, restval="")
                writer.writeheader()
                writer.writerows(old)
            os.replace(tmp, path)
            print(f"  {os.path.basename(path)}: columnas nuevas {', '.join(missing)}")
    with open(path, "a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=header, restval="", extrasaction="ignore")
        if fh.tell() == 0:
            writer.writeheader()
        writer.writerows(rows)


def known_titles(path):
    if not os.path.exists(path):
        return set()
    with open(path, encoding="utf-8", newline="") as fh:
        return {row["titulo"] for row in csv.DictReader(fh)}


def snapshot(state_dir, agent=None, use_laya=True):
    """Imprime la lectura actual, la añade a los CSV de estado y devuelve el agente de Laya (para reutilizarlo)."""
    now = datetime.now(timezone.utc)
    print(f"\nSentimiento y posicionamiento · {now:%Y-%m-%d %H:%M} UTC")
    fng = load_fng()
    fng_t, fng_v = fng[-1]
    fng7 = statistics.mean(v for _, v in fng[-7:])
    print(f"Fear & Greed: {fng_v} ({bucket_name(fng_v, FNG_BUCKETS)}) · media 7 días {fng7:.0f} · "
          f"dato del {fmt_time(fng_t)[:10]}")
    reading = {"fecha": now.isoformat(timespec="seconds"), "fng": fng_v,
               "fng_clase": bucket_name(fng_v, FNG_BUCKETS), "fng_media7": round(fng7, 1)}
    rows = []
    for sym in SYMBOLS:
        funding = load_funding(sym)
        last_rate = funding[-1][1]
        mean3 = trailing_mean(funding, FUNDING_WINDOW)[-1][1]
        try:
            ls = load_long_short(sym)
            ratio, longs = ls[-1][1], ls[-1][2]
            ratio7 = statistics.mean(r for _, r, _ in ls[-42:])  # 7 días de periodos de 4 h
        except Exception as exc:
            print(f"  aviso: ratio largos/cortos de {sym} no disponible ({exc.__class__.__name__})")
            ratio = longs = ratio7 = None
        rows.append([sym, f"{last_rate:+.4f} %", f"{mean3:+.4f} %", bucket_name(mean3, FUNDING_BUCKETS),
                     f"{ratio:.2f}" if ratio is not None else "-", f"{longs:.0f} %" if longs is not None else "-",
                     f"{ratio7:.2f}" if ratio7 is not None else "-"])
        reading[f"funding_{sym}"] = round(mean3, 5)
        reading[f"ratio_ls_{sym}"] = round(ratio, 3) if ratio is not None else None
    print(render_table(["símbolo", "funding último", "funding medio 3d", "lectura", "largos/cortos",
                        "cuentas largas", "l/c medio 7d"], rows))
    print("Nota: en el histórico ningún filtro por F&G o funding mejora la estrategia (sentimiento.py --validar); "
          "estas lecturas se registran como contexto y para seguir evaluándolas, no bloquean compras.")

    headlines = fetch_headlines()
    agg = None
    if headlines and use_laya:
        agent = agent or load_laya()
        classify(agent, headlines)
        agg = aggregate(headlines)
        print(f"\nTitulares de las últimas {HEADLINE_HOURS} h: {agg['titulares']} · alcistas {agg['alcistas']} · "
              f"bajistas {agg['bajistas']} · neutrales {agg['neutrales']} · puntuación {agg['puntuacion']:+.2f} "
              f"(de -1 a +1, ponderada por relevancia de mercado)")
        for sym in SYMBOLS:
            s = agg["por_activo"][sym]
            print(f"  {sym}: {agg['n_activo'][sym]} titulares" + (f" · puntuación {s:+.2f}" if s is not None else ""))
        ranked = sorted(headlines, key=lambda h: h["p_alcista"] - h["p_bajista"])
        print("  Más bajistas:")
        for h in ranked[:3]:
            print(f"    {h['p_bajista']:.0%} bajista · {h['fuente']}: {h['titulo']}")
        print("  Más alcistas:")
        for h in ranked[-3:][::-1]:
            print(f"    {h['p_alcista']:.0%} alcista · {h['fuente']}: {h['titulo']}")
        path = os.path.join(state_dir, "titulares.csv")
        known = known_titles(path)
        append_csv(path, TITULAR_FIELDS, [
            {"lectura": reading["fecha"], "publicado": fmt_time(h["publicado"]) if h["publicado"] else "",
             "fuente": h["fuente"], "titulo": h["titulo"], "etiqueta": h["etiqueta"], "confianza": h["confianza"],
             "p_alcista": h["p_alcista"], "p_bajista": h["p_bajista"], "p_neutral": h["p_neutral"],
             "p_mercado": h["p_mercado"], "activos": " ".join(h["activos"])}
            for h in headlines if h["titulo"] not in known])
    elif headlines:
        print(f"\nTitulares de las últimas {HEADLINE_HOURS} h: {len(headlines)} (sin clasificar: --sin-laya)")
    else:
        print("\nSin titulares disponibles.")
    reading.update(titulares=len(headlines),
                   alcistas=agg["alcistas"] if agg else None, bajistas=agg["bajistas"] if agg else None,
                   neutrales=agg["neutrales"] if agg else None,
                   puntuacion=round(agg["puntuacion"], 3) if agg and agg["puntuacion"] is not None else None)
    for sym in SYMBOLS:
        s = agg["por_activo"][sym] if agg else None
        reading[f"puntuacion_{sym}"] = round(s, 3) if s is not None else None
    csv_path = os.path.join(state_dir, "sentimiento.csv")
    velocity = mention_velocity(csv_path, now, len(headlines))
    reading["velocidad"] = round(velocity, 2)
    for sym in SYMBOLS:
        reading[f"compuesto_{sym}"] = composite_score(reading[f"puntuacion_{sym}"], velocity, fng_v,
                                                      reading[f"funding_{sym}"])
    flags = positioning_flags(reading)
    reading["banderas"] = "; ".join(flags)
    print(f"\nPuntuación compuesta (-100 miedo extremo .. +100 codicia extrema; 30 % titulares, 15 % velocidad de "
          f"menciones, 30 % F&G, 25 % funding invertido) · velocidad de menciones {velocity:.2f}x"
          + ("" if agg else " · sin titulares clasificados: componente social neutro"))
    print("  " + " · ".join(f"{sym} {reading[f'compuesto_{sym}']:+.1f} {composite_label(reading[f'compuesto_{sym}'])}"
                            for sym in SYMBOLS))
    print("Banderas de posicionamiento: " + ("; ".join(flags) if flags else "ninguna"))
    append_csv(csv_path, READING_FIELDS, [reading])
    extremes = {}
    if agg:
        ranked = sorted(headlines, key=lambda h: h["p_alcista"] - h["p_bajista"])
        extremes = {"bajistas": [{"fuente": h["fuente"], "titulo": h["titulo"], "p": round(h["p_bajista"], 3)}
                                 for h in ranked[:5]],
                    "alcistas": [{"fuente": h["fuente"], "titulo": h["titulo"], "p": round(h["p_alcista"], 3)}
                                 for h in ranked[-5:][::-1]]}
    _write_cache(os.path.join(state_dir, "sentimiento.json"),
                 {**reading, "titulares_extremos": extremes, "banderas_lista": flags,
                  "compuesto_etiqueta": {sym: composite_label(reading[f"compuesto_{sym}"]) for sym in SYMBOLS}})
    return agent


# --- validación histórica -----------------------------------------------------------

def forward_stats(events, prices):
    """events: [(t_ms, valor)] -> por rango: n y retorno medio a cada horizonte; se devuelve como dict."""
    out = {}
    for d in HORIZONS:
        rets = [r for t, _ in events if (r := prices.forward(t, d)) is not None]
        out[d] = rets
    return out


def fng_table(fng, prices):
    print("\n--- Fear & Greed y retornos posteriores (entrada en la apertura de las 04:00 UTC del día del dato) ---")
    events = [(t + 4 * 3_600_000, v) for t, v in fng]
    rows = []
    for lo, hi, name in FNG_BUCKETS + [(-math.inf, math.inf, "todos los días")]:
        sel = [(t, v) for t, v in events if lo < v <= hi]
        if not sel:
            continue
        btc = forward_stats(sel, prices["BTCUSDT"])
        cells = [name, str(len(sel))]
        for d in HORIZONS:
            cells.append(fmt_pct(statistics.mean(btc[d])) if btc[d] else "-")
        cells.append(f"{sum(r > 0 for r in btc[30]) / len(btc[30]) * 100:.0f}%" if btc[30] else "-")
        for sym in ("ETHUSDT", "SOLUSDT"):
            rets = forward_stats(sel, prices[sym])[30]
            cells.append(fmt_pct(statistics.mean(rets)) if rets else "-")
        rows.append(cells)
    print(render_table(["rango del índice", "días", "BTC 1d", "BTC 7d", "BTC 30d", "BTC 30d > 0", "ETH 30d",
                        "SOL 30d"], rows))


def funding_table(symbol, funding, prices):
    print(f"\n--- Funding medio de 3 días de {symbol} y retornos posteriores (entrada en la vela que abre en la "
          f"liquidación) ---")
    events = trailing_mean(funding, FUNDING_WINDOW)
    rows = []
    for lo, hi, name in FUNDING_BUCKETS + [(-math.inf, math.inf, "todas las liquidaciones")]:
        sel = [(t, v) for t, v in events if lo < v <= hi]
        if not sel:
            continue
        st = forward_stats(sel, prices)
        cells = [name, str(len(sel))]
        for d in HORIZONS:
            cells.append(fmt_pct(statistics.mean(st[d])) if st[d] else "-")
        cells.append(f"{sum(r > 0 for r in st[30]) / len(st[30]) * 100:.0f}%" if st[30] else "-")
        rows.append(cells)
    print(render_table(["rango del funding", "liquidaciones", "1d", "7d", "30d", "30d > 0"], rows))


class FilteredStrategy(Strategy):
    """La misma estrategia, pero solo abre posición cuando el filtro de sentimiento lo permite.
    La señal de entrada es el momento en que (condiciones y filtro) pasan a cumplirse a la vez, así que un
    filtro que bloquea retrasa la entrada en vez de perder la tendencia entera."""

    def __init__(self, allow, fng, funding, base=None, **params):
        super().__init__(**params)
        self.allow, self.fng, self.funding, self.base = allow, fng, funding, base

    def prepare(self, k):
        s = dict(self.base) if self.base is not None else super().prepare(k)
        s["permitido"] = [self.allow(self.fng.at(t), self.funding.at(t)) for t in s["open_time"]]
        return s

    def _state(self, s, i):
        return s["permitido"][i] and all(self.conditions(s, i))

    def entry_signal(self, s, i):
        return i >= 1 and self._state(s, i) and not self._state(s, i - 1)


def run_filters(data, fng, funding, params, capital_each, periods):
    fng_tl = Timeline(fng)
    fund_tl = {sym: Timeline(trailing_mean(rows, FUNDING_WINDOW)) for sym, rows in funding.items()}
    base_series = {sym: Strategy(**params).prepare(k) for sym, k in data.items()}
    filters = {"sin filtro": lambda f, u: True, **FILTERS}
    summary = {}
    for period_name, (start_ms, end_ms) in periods.items():
        rows, base_m, bhs = [], None, {}
        for fname, allow in filters.items():
            accounts = {}
            for sym, k in data.items():
                strat = FilteredStrategy(allow, fng_tl, fund_tl[sym], base=base_series[sym], **params)
                s = strat.prepare(k)
                start = bisect_left(s["open_time"], start_ms)
                end = bisect_left(s["open_time"], end_ms) if end_ms else None
                accounts[sym], bhs[sym] = run_prepared(strat, s, sym, capital_each, start, end)
            m = portfolio_metrics(accounts, INTERVAL)
            if base_m is None:
                base_m = m
            rows.append([fname, fmt_pct(m["retorno_pct"]), fmt(m["max_dd_pct"]) + "%", str(m["operaciones"]),
                         fmt(m["acierto_pct"]) + "%", fmt(m["factor_beneficio"]), fmt(m["sharpe"]),
                         "-" if fname == "sin filtro" else fmt_pct(m["retorno_pct"] - base_m["retorno_pct"])])
            summary.setdefault(period_name, {})[fname] = m
        bh = portfolio_bh(bhs, capital_each)
        print(f"\n--- Estrategia con filtro de entradas · {period_name} ---")
        print(render_table(["filtro de entradas", "retorno", "caída máx", "ops", "acierto", "F.benef", "Sharpe",
                            "dif. retorno"], rows))
        print(f"Comprar y mantener en el periodo: {fmt_pct(bh['retorno_pct'])} (caída {fmt(bh['max_dd_pct'])}%)")
    return summary


def read_filters(summary):
    print("\nLectura de los filtros:")
    for period_name, by_filter in summary.items():
        base = by_filter["sin filtro"]
        better = [f for f, m in by_filter.items() if f != "sin filtro"
                  and m["retorno_pct"] > base["retorno_pct"] and m["max_dd_pct"] <= base["max_dd_pct"]]
        worse = [f for f, m in by_filter.items() if f != "sin filtro" and m["retorno_pct"] < base["retorno_pct"]]
        print(f"  - {period_name}:")
        print(f"      mejoran el retorno sin aumentar la caída: {', '.join(better) or 'ninguno'}")
        print(f"      empeoran el retorno: {', '.join(worse) or 'ninguno'}")


def validate_headlines(prices, state_dir):
    print("\n--- Titulares clasificados con Laya ---")
    path = os.path.join(state_dir, "sentimiento.csv")
    readings = []
    if os.path.exists(path):
        with open(path, encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                if row.get("puntuacion"):
                    t = int(datetime.fromisoformat(row["fecha"]).timestamp() * 1000)
                    readings.append((t, float(row["puntuacion"])))
    if len(readings) < MIN_READINGS:
        print(f"{len(readings)} lecturas con puntuación en {path}; hacen falta al menos {MIN_READINGS} "
              f"(unos {MIN_READINGS // 6} días con una lectura cada 4 h) para medir si anticipan el precio. "
              f"No hay histórico gratuito de titulares, así que esta parte solo se valida hacia delante.")
        return
    rows = []
    for days in (1, 3, 7):
        pairs = [(s, r) for t, s in readings if (r := prices.forward(t, days)) is not None]
        if len(pairs) < MIN_READINGS:
            continue
        xs, ys = zip(*pairs)
        corr = statistics.correlation(xs, ys) if len(set(xs)) > 1 else math.nan
        pos = [r for s, r in pairs if s > 0]
        neg = [r for s, r in pairs if s <= 0]
        rows.append([f"{days} d", str(len(pairs)), fmt(corr),
                     fmt_pct(statistics.mean(pos)) if pos else "-", fmt_pct(statistics.mean(neg)) if neg else "-"])
    print(render_table(["horizonte", "lecturas", "correlación", "BTC tras puntuación > 0",
                        "BTC tras puntuación <= 0"], rows))


def validate(capital, state_dir):
    client = BinanceClient()
    data = {sym: load_history(client, sym, INTERVAL, parse_date(HISTORY_START)) for sym in SYMBOLS}
    prices = {sym: Prices(k) for sym, k in data.items()}
    fng = load_fng()
    funding = {sym: load_funding(sym) for sym in SYMBOLS}
    print(f"Validación de la capa de sentimiento · velas {INTERVAL} · capital {capital:,.0f} USDT "
          f"({capital / 3:,.0f} por símbolo)")
    print(f"Fear & Greed: {len(fng)} días, {fmt_time(fng[0][0])[:10]} -> {fmt_time(fng[-1][0])[:10]}")
    for sym in SYMBOLS:
        print(f"Funding {sym}: {len(funding[sym])} liquidaciones, {fmt_time(funding[sym][0][0])[:10]} -> "
              f"{fmt_time(funding[sym][-1][0])[:10]}")
    print("Retornos medidos sobre aperturas de velas 4h, sin comisiones; los filtros sí pasan por el motor "
          "completo (comisión, deslizamiento, stop).")

    fng_table(fng, prices)
    for sym in SYMBOLS:
        funding_table(sym, funding[sym], prices[sym])

    params, periods = DEFAULT_PARAMS, {}
    baseline_path = os.path.join(state_dir, "baseline.json")
    baseline = _read_cache(baseline_path)
    if baseline:
        params = baseline["params"]
        oos = baseline.get("fuera_de_muestra", {}).get("desde")
        if oos:
            periods[f"fuera de muestra de la base (desde {oos})"] = (parse_date(oos), None)
    periods = {"desde 2018-02-01 (inicio del índice)": (parse_date("2018-02-01"), None),
               "desde 2021-01-01": (parse_date("2021-01-01"), None), **periods}
    print(f"\nParámetros de la estrategia: {params} ({'base del paper trading' if baseline else 'por defecto'})")
    summary = run_filters(data, fng, funding, params, capital / 3, periods)
    read_filters(summary)
    validate_headlines(prices["BTCUSDT"], state_dir)


class Tee:
    def __init__(self, *streams):
        self.streams = streams

    def write(self, text):
        for s in self.streams:
            s.write(text)
        return len(text)

    def flush(self):
        for s in self.streams:
            s.flush()


# --- CLI ------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="Capa de sentimiento: Fear & Greed, funding, ratio largos/cortos y "
                                             "titulares clasificados con Laya.")
    ap.add_argument("--validar", action="store_true", help="validación histórica de F&G y funding y de su uso como "
                                                           "filtro de entradas de la estrategia")
    ap.add_argument("--guardar", action="store_true", help="con --validar: guarda el informe en validaciones/")
    ap.add_argument("--cada", type=float, metavar="HORAS", help="repite la lectura cada HORAS horas")
    ap.add_argument("--sin-laya", action="store_true", help="no clasifica titulares (no carga el modelo)")
    ap.add_argument("--estado", default="estado", help="carpeta de estado (por defecto: estado)")
    ap.add_argument("--capital", type=float, default=10_000, help="capital de la validación (por defecto 10000)")
    args = ap.parse_args()

    if args.validar:
        buffer, original = io.StringIO(), sys.stdout
        sys.stdout = Tee(original, buffer)
        try:
            validate(args.capital, args.estado)
        finally:
            sys.stdout = original
        if args.guardar:
            os.makedirs("validaciones", exist_ok=True)
            path = os.path.join("validaciones", f"{datetime.now(timezone.utc):%Y-%m-%d}_sentimiento.txt")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(buffer.getvalue())
            print(f"\nInforme guardado en {path}")
        return

    while True:
        try:
            # el modelo no se conserva entre lecturas: cargado ocupa unos 3,5 GB y recargarlo cuesta ~30 s
            snapshot(args.estado, None, use_laya=not args.sin_laya)
            gc.collect()
        except Exception as exc:  # fuentes caídas: en bucle se reintenta en la siguiente lectura
            if not args.cada:
                raise
            print(f"error en la lectura: {exc!r}; se reintenta en la siguiente")
        if not args.cada:
            return
        step = args.cada * 3600
        target = (time.time() // step + 1) * step + 120  # dos minutos después del cierre de vela
        print(f"Siguiente lectura: {fmt_time(int(target * 1000))} UTC (Ctrl+C para salir)", flush=True)
        wait_until(target)


if __name__ == "__main__":
    main()
