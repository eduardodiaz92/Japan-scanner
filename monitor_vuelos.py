#!/usr/bin/env python3
"""
Monitor de precios MEX -> Japón.
Acepta: vuelos directos, o con UNA escala solo en aeropuertos permitidos (MTY).
Descarta cualquier itinerario que toque EE.UU. o Canadá.

Uso:
    python monitor_vuelos.py

Variables de entorno:
    SERPAPI_API_KEY      (si falta, usa datos falsos para pruebas)
    DISCORD_WEBHOOK_URL  (si falta, solo imprime las alertas)
"""
import os
import sqlite3
import statistics
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone

import requests

# ----------------------------- CONFIGURACIÓN ------------------------------
CONFIG = {
    "origin": "MEX",
    "destinations": ["NRT"],            # agrega "HND" si te sirve Haneda
    # Barrido de fechas: sale cada `step_days` desde first hasta last_departure,
    # y regresa `trip_days` después. Cada par gasta 1 búsqueda de SerpApi por corrida.
    "first_departure": "2027-02-02",
    "last_departure": "2027-12-01",
    "step_days": 14,
    "trip_days": 28,
    "airlines": {"AM", "NH"},           # Aeroméxico y ANA
    "max_stops": 1,                     # 0 = solo directos, 1 = permite 1 escala
    "allowed_layovers": {"MTY"},        # única escala aceptada (vuelos con 1 escala)
    "currency": "MXN",
    "alert_below": 35000,               # avisa si el precio baja de esto
    "alert_drop_pct": 8,                # o si cae X% vs. promedio histórico
    "always_send_summary": True,        # manda resumen aunque no haya ofertas
    "db_path": "precios.db",
}

# Aeropuertos que NO quieres que toque el itinerario (EE.UU. + Canadá)
BLOCKED_AIRPORTS = {
    # EE.UU.
    "LAX", "SFO", "SEA", "DFW", "IAH", "ORD", "JFK", "EWR", "ATL", "MIA",
    "DEN", "PHX", "LAS", "SAN", "PDX", "HNL", "IAD", "BOS", "MSP", "DTW",
    # Canadá
    "YVR", "YYZ", "YUL", "YYC",
}


def build_date_pairs():
    pairs = []
    d = date.fromisoformat(CONFIG["first_departure"])
    end = date.fromisoformat(CONFIG["last_departure"])
    while d <= end:
        ret = d + timedelta(days=CONFIG["trip_days"])
        pairs.append((d.isoformat(), ret.isoformat()))
        d += timedelta(days=CONFIG["step_days"])
    limit = os.getenv("MAX_PAIRS", "").strip()      # para pruebas baratas
    if limit.isdigit() and int(limit) > 0:
        pairs = pairs[: int(limit)]
    return pairs


# Nombres para mostrar en las alertas (código IATA -> nombre)
AIRLINE_NAMES = {"AM": "Aeroméxico", "NH": "ANA"}


# ------------------------------ MODELO DE DATOS ---------------------------
@dataclass
class Offer:
    price: float
    currency: str
    airline: str            # código IATA, ej. "AM"
    depart_date: str
    return_date: str
    stops: int
    airports: list          # todos los aeropuertos del itinerario (ida)
    link: str = ""
    layovers: list = field(default_factory=list)  # aeropuertos de escala (ida)


# ------------------------------- PROVEEDORES ------------------------------
class Provider:
    def fetch(self, origin, dest, depart, ret, currency) -> list:
        raise NotImplementedError


class MockProvider(Provider):
    """Datos falsos para probar el flujo completo sin API."""

    def fetch(self, origin, dest, depart, ret, currency):
        import random
        base = random.randint(26000, 36000)
        return [
            Offer(base, currency, "AM", depart, ret, 0, [origin, dest]),
            Offer(base + 1500, currency, "NH", depart, ret, 0, [origin, dest]),
            Offer(base - 3000, currency, "AM", depart, ret, 1,
                  [origin, "MTY", "MTY", dest], layovers=["MTY"]),   # válida
            Offer(base - 7000, currency, "AM", depart, ret, 1,
                  [origin, "LAX", "LAX", dest], layovers=["LAX"]),   # descartada
            Offer(base - 9000, currency, "AC", depart, ret, 1,
                  [origin, "YVR", "YVR", dest], layovers=["YVR"]),   # descartada
        ]


class SerpApiProvider(Provider):
    """Google Flights vía SerpApi (plan gratis: 250 búsquedas/mes).
    OJO: escrito según la documentación, sin probar contra la API real.
    Revisa un JSON de respuesta y ajusta los campos si hace falta."""

    URL = "https://serpapi.com/search.json"

    def __init__(self, api_key):
        self.api_key = api_key

    def fetch(self, origin, dest, depart, ret, currency):
        params = {
            "engine": "google_flights",
            "departure_id": origin,
            "arrival_id": dest,
            "outbound_date": depart,
            "return_date": ret,
            "currency": currency,
            "hl": "es",
            "gl": "mx",
            "type": "1",                                   # ida y vuelta
            "stops": "1" if CONFIG["max_stops"] == 0 else "2",  # 1=directo, 2=hasta 1 escala
            "api_key": self.api_key,
        }
        r = requests.get(self.URL, params=params, timeout=60)
        r.raise_for_status()
        data = r.json()
        offers = []
        for item in data.get("best_flights", []) + data.get("other_flights", []):
            legs = item.get("flights", [])
            if not legs or "price" not in item:
                continue
            airports = []
            for leg in legs:
                airports += [leg["departure_airport"]["id"],
                             leg["arrival_airport"]["id"]]
            layovers = [leg["arrival_airport"]["id"] for leg in legs[:-1]]
            code = legs[0].get("flight_number", "??").split()[0]
            offers.append(Offer(
                price=float(item["price"]), currency=currency, airline=code,
                depart_date=depart, return_date=ret, stops=len(legs) - 1,
                airports=airports, layovers=layovers,
                link=data.get("search_metadata", {}).get("google_flights_url", ""),
            ))
        return offers


# --------------------------------- FILTROS --------------------------------
def is_valid(offer: Offer) -> bool:
    if offer.stops > CONFIG["max_stops"]:
        return False
    if offer.airline not in CONFIG["airlines"]:
        return False
    if BLOCKED_AIRPORTS.intersection(offer.airports):
        return False
    # Con escala, solo si TODAS las escalas están en la lista permitida
    if offer.stops > 0 and not set(offer.layovers) <= CONFIG["allowed_layovers"]:
        return False
    return True


def label(offer: Offer) -> str:
    if offer.stops == 0:
        return "directo"
    return f"{offer.stops} escala en {'/'.join(offer.layovers)}"


# ------------------------------ BASE DE DATOS -----------------------------
def init_db(path):
    con = sqlite3.connect(path)
    con.execute(
        """CREATE TABLE IF NOT EXISTS precios (
            consultado TEXT, origen TEXT, destino TEXT,
            salida TEXT, regreso TEXT, aerolinea TEXT,
            escalas INTEGER, escala_en TEXT,
            precio REAL, moneda TEXT, link TEXT)"""
    )
    return con


def save(con, origin, dest, offer: Offer):
    con.execute(
        "INSERT INTO precios VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (datetime.now(timezone.utc).isoformat(), origin, dest,
         offer.depart_date, offer.return_date, offer.airline,
         offer.stops, "/".join(offer.layovers),
         offer.price, offer.currency, offer.link),
    )


def historical_mean(con, dest, depart, ret, airline, stops):
    """Promedio histórico del mismo tipo de vuelo (directo vs. con escala)."""
    rows = con.execute(
        "SELECT precio FROM precios WHERE destino=? AND salida=? "
        "AND regreso=? AND aerolinea=? AND escalas=?",
        (dest, depart, ret, airline, stops),
    ).fetchall()
    prices = [r[0] for r in rows]
    return statistics.mean(prices) if len(prices) >= 5 else None


# --------------------------------- ALERTAS --------------------------------
def notify(text):
    """Envía la alerta a un webhook de Discord (DISCORD_WEBHOOK_URL)."""
    print(f"[ALERTA] {text}")
    url = os.getenv("DISCORD_WEBHOOK_URL")
    if not url:
        return
    try:
        r = requests.post(url, json={"content": text}, timeout=15)
        r.raise_for_status()
    except requests.RequestException as e:
        print(f"No se pudo enviar a Discord: {e}")


# ----------------------------------- MAIN ---------------------------------
def fmt(e):
    name = AIRLINE_NAMES.get(e["airline"], e["airline"])
    return (f"• {e['depart']} → {e['ret']}  {name} {e['label']}: "
            f"${e['price']:,.0f} {e['currency']}")


def run(provider: Provider):
    con = init_db(CONFIG["db_path"])
    pairs = build_date_pairs()
    deals, all_best, errors = [], [], 0

    for dest in CONFIG["destinations"]:
        for depart, ret in pairs:
            try:
                offers = provider.fetch(
                    CONFIG["origin"], dest, depart, ret, CONFIG["currency"]
                )
            except Exception as e:  # red caída, cuota agotada, etc.
                errors += 1
                print(f"Error consultando {dest} {depart}->{ret}: {e}")
                continue

            valid = [o for o in offers if is_valid(o)]
            if not valid:
                print(f"{dest} {depart}->{ret}: sin ofertas válidas")
                continue

            # Mejor oferta por tipo (directo / 1 escala), para no mezclar precios
            best_by_stops = {}
            for o in valid:
                if o.stops not in best_by_stops or o.price < best_by_stops[o.stops].price:
                    best_by_stops[o.stops] = o

            for stops, best in sorted(best_by_stops.items()):
                avg = historical_mean(con, dest, depart, ret, best.airline, stops)
                print(f"{dest} {depart}->{ret}: mejor {best.airline} "
                      f"{label(best)} ${best.price:,.0f} {best.currency}")
                entry = {"depart": depart, "ret": ret, "airline": best.airline,
                         "label": label(best), "price": best.price,
                         "currency": best.currency, "link": best.link}
                all_best.append(entry)
                below = best.price <= CONFIG["alert_below"]
                dropped = avg and best.price <= avg * (1 - CONFIG["alert_drop_pct"] / 100)
                if below or dropped:
                    deals.append(entry)

            for o in valid:
                save(con, CONFIG["origin"], dest, o)
    con.commit()
    con.close()

    # ---- Un solo mensaje por barrido ----
    limit = f"${CONFIG['alert_below']:,.0f} {CONFIG['currency']}"
    head = f"✈️ MEX→Japón · {len(pairs)} fechas revisadas · umbral {limit}"
    warn = f"\n⚠️ {errors} consultas fallaron (¿cuota de SerpApi agotada?)" if errors else ""

    if deals:
        deals.sort(key=lambda e: e["price"])
        lines = [fmt(e) for e in deals[:10]]
        extra = f"\n…y {len(deals) - 10} más" if len(deals) > 10 else ""
        msg = f"{head}\n🔥 Ofertas bajo el umbral:\n" + "\n".join(lines) + extra
        if any(e["label"] != "directo" for e in deals[:10]):
            msg += "\n⚠️ En vuelos con escala, verifica el tramo de regreso antes de comprar."
        if deals[0]["link"]:
            msg += f"\n{deals[0]['link']}"
        notify(msg + warn)
    elif CONFIG["always_send_summary"]:
        if all_best:
            cheapest = min(all_best, key=lambda e: e["price"])
            notify(f"{head}\nSin ofertas bajo el umbral.\n"
                   f"Lo más barato encontrado:\n{fmt(cheapest)}{warn}")
        else:
            notify(f"{head}\nNo se encontraron ofertas válidas.{warn}")


if __name__ == "__main__":
    key = os.getenv("SERPAPI_API_KEY")
    run(SerpApiProvider(key) if key else MockProvider())
