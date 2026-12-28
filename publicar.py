"""Escribe lista.json: todo lo que la app del móvil necesita para funcionar sin servidor.
Uso: python publicar.py [archivo]. Relee lo que haya caducado y no escribe nada si la lista sale sospechosamente corta."""
import json
import logging
import sys
import time
from datetime import datetime, timedelta

import app

SOL, TZ = (40.4169, -3.7035), "Europe/Madrid"
DAYS, STEP = 8, 15  # días de horarios que se dejan calculados y cada cuántos minutos se miran
AREA = 10_000  # metros desde Sol: la app enseña locales a 5 km de donde estés, así que se cubre algo más que el centro
MIN_EVENTS, MIN_VENUES = 60, 2000  # lo normal, en diciembre de 2026, son unas 400 fiestas y 2.600 locales
WAIT = 20 * 60
VENUE = ("id", "name", "cat", "copas", "lat", "lon", "approx", "address", "website", "instagram", "phone", "genres", "offers",
         "price_range", "hours_source")


def refresh():
    """Lo mismo que hace la app al abrirse en Sol, repetido hasta que no quede ninguna web por leer."""
    limit = time.time() + WAIT
    for job in (lambda: app.ensure_venues(*SOL, AREA), lambda: app.ensure_agendas(*SOL)):
        try:
            job()
        except Exception as ex:  # servicio caído: valen los datos guardados; si no hay, too_short impide publicar
            logging.warning("no se ha podido actualizar: %s", ex)
    while time.time() < limit:
        with app.db() as c:
            venues = [json.loads(r["doc"]) for r in c.execute("SELECT doc FROM venues")]
        near = [v for v in venues if app.distance(*SOL, v["lat"], v["lon"]) <= AREA]
        pending = app.schedule_crawls(near, TZ) + app.schedule_discomadrid(*SOL)
        if not pending:
            return
        time.sleep(3)
    logging.warning("quedan webs sin leer: se publica lo que hay")


def timeline(v, at):
    """Cambios de estado del local desde at: [[minutos, estado, hora], …]"""
    out = []
    for m in range(0, DAYS * 1440, STEP):
        now = app.status(v, at + timedelta(minutes=m))
        if not out or out[-1][1:] != list(now):
            out.append([m, *now])
    return out


def build(at):
    at = at.replace(minute=at.minute // STEP * STEP)
    tonight = (at - timedelta(hours=5)).date().isoformat()
    with app.db() as c:
        rows = c.execute("SELECT v.doc, s.doc AS site FROM venues v LEFT JOIN sites s ON s.venue_id=v.id").fetchall()
        events = [app.event_doc(r) for r in c.execute(app.EVENTS + "WHERE e.end>? ORDER BY e.start", (tonight,))]
    plans, venues = {}, []
    for r in rows:
        v = json.loads(r["doc"])
        if app.distance(*SOL, v["lat"], v["lon"]) > AREA:
            continue
        app.with_site(v, json.loads(r["site"]) if r["site"] else {})
        app.named_tonight(v, at)
        key = json.dumps([v["hours"], v["cat"], v.get("usual"), round(v["lat"], 1), round(v["lon"], 1)])
        if key not in plans:
            plans[key] = len(plans), timeline(v, at)
        venues.append({**{k: v[k] for k in VENUE if v.get(k)}, "plan": plans[key][0], "food": bool(app.FOOD.search(v["name"]))})
    near = [e for e in events if app.distance(*SOL, e["lat"], e["lon"]) <= app.FAR]
    return dict(at=at.isoformat(timespec="minutes"), days=DAYS, venues=venues, plans=[p for _, p in plans.values()],
                events=app.one_per_night(near))


def too_short(data):
    """Por qué no se debe publicar la lista; None si está bien."""
    for key, least, name in (("events", MIN_EVENTS, "fiestas"), ("venues", MIN_VENUES, "locales")):
        if len(data[key]) < least:
            return f"Solo hay {len(data[key])} {name}: no se publica, se conserva la lista anterior"


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    refresh()
    data = build(app.local_now(TZ))
    if too_short(data):
        sys.exit(too_short(data))
    path = sys.argv[1] if len(sys.argv) > 1 else "lista.json"
    with open(path, "w", encoding="utf8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    print(f"{path}: {len(data['events'])} fiestas y {len(data['venues'])} locales, {data['at']}")
