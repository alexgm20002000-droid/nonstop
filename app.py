"""NonStop: dónde está la fiesta cerca de ti. Arrancar: python app.py"""
import gzip
import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

from flask import Flask, jsonify, request
from opening_hours import OpeningHours
from tzfpy import get_tz

import agenda
import sources

log = logging.getLogger("partyfinder")
DB = os.environ.get("PARTYFINDER_DB", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "party.db"))
TILE = 0.02  # grados, unos 2 km
VENUES_TTL, SITE_TTL, AGENDA_TTL = 7 * 86400, 86400, 12 * 3600
DISCO_TTL = 3 * 86400  # DiscoMadrid se actualiza una o dos veces por semana y nos pidió leerla menos
MAX_RADIUS, CRAWL_BATCH = 5000, 60
DATA_VERSION = 12  # subirla al cambiar la clasificación: lo guardado se descarta y se vuelve a descargar

# Clubes revisados a mano: corrigen o completan el mapa. Con id del mapa, sus datos mandan; sin él, se añaden.
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "clubs.json"), encoding="utf8") as f:
    CLUBS = json.load(f)
SIZES = {club["name"]: club["aforo"] for club in CLUBS if club.get("aforo")}
USUAL_SIZE = 400  # aforo que se supone a una sala sin dato: ni por encima de las grandes ni por debajo de las pequeñas

app = Flask(__name__, static_url_path="")
pool = ThreadPoolExecutor(16)
crawling, crawl_lock = set(), threading.Lock()
osm_lock, geo_lock, agenda_lock = threading.Lock(), threading.Lock(), threading.Lock()


# ---------- base de datos: documentos JSON con las columnas por las que se busca ----------
def db():
    c = sqlite3.connect(DB, timeout=20)
    c.row_factory = sqlite3.Row
    return closing(c)


def init_db():
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    with db() as c:
        c.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS venues(id TEXT PRIMARY KEY, lat REAL, lon REAL, website TEXT, doc TEXT);
        CREATE INDEX IF NOT EXISTS venues_pos ON venues(lat, lon);
        CREATE INDEX IF NOT EXISTS venues_web ON venues(website);
        CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY, owner TEXT, lat REAL, lon REAL,
                                          start TEXT, end TEXT, doc TEXT);
        CREATE INDEX IF NOT EXISTS events_pos ON events(lat, lon);
        CREATE INDEX IF NOT EXISTS events_owner ON events(owner);
        CREATE TABLE IF NOT EXISTS sites(venue_id TEXT PRIMARY KEY, doc TEXT);
        CREATE TABLE IF NOT EXISTS fetched(key TEXT PRIMARY KEY, at REAL);
        """)
        if c.execute("PRAGMA user_version").fetchone()[0] != DATA_VERSION:
            for table in ("venues", "events", "sites", "fetched"):
                c.execute(f"DELETE FROM {table}")
            c.execute(f"PRAGMA user_version={DATA_VERSION}")
            c.commit()
        apply_clubs(c)


def apply_clubs(c):
    """Si clubs.json ha cambiado, sus cambios entran en lo ya guardado: ni se vacía nada ni se espera a la próxima lectura del mapa."""
    version = zlib.crc32(json.dumps(CLUBS).encode())
    if c.execute("SELECT 1 FROM fetched WHERE key='clubs' AND at=?", (version,)).fetchone():
        return
    old = {r["id"]: json.loads(r["doc"]) for r in c.execute("SELECT id, doc FROM venues")}
    if not old:  # aún no hay nada guardado: with_clubs lo hará al leer el mapa
        return
    venues = with_clubs([dict(v) for k, v in old.items() if not k.startswith("c-")], -90, -180, 90, 180)
    c.execute("DELETE FROM venues")
    save_venues(c, venues)
    for v in venues:
        was = old.get(v["id"])
        if was and (was["lat"], was["lon"]) != (v["lat"], v["lon"]):  # sus fiestas se mudan con la sala
            c.execute("""UPDATE events SET lat=?1, lon=?2, doc=json_set(doc, '$.lat', ?1, '$.lon', ?2)
                         WHERE lat=?3 AND lon=?4 AND json_extract(doc, '$.place')=?5""", (v["lat"], v["lon"], was["lat"], was["lon"], was["name"]))
    c.execute("REPLACE INTO fetched VALUES('clubs',?)", (version,))
    c.commit()


def is_fresh(c, key, ttl):
    row = c.execute("SELECT at FROM fetched WHERE key=?", (key,)).fetchone()
    return bool(row) and time.time() - row["at"] < ttl


def mark(c, key, age=0):
    c.execute("REPLACE INTO fetched VALUES(?,?)", (key, time.time() - age))


def save_venues(c, venues):
    c.executemany("REPLACE INTO venues VALUES(?,?,?,?,?)", [(v["id"], v["lat"], v["lon"], v["website"], json.dumps(v)) for v in venues])


def save_events(c, owner, events):
    c.execute("DELETE FROM events WHERE owner=?", (owner,))
    c.executemany("REPLACE INTO events VALUES(?,?,?,?,?,?,?)",
                  [(e["id"], owner, e["lat"], e["lon"], e["start"], e["end"], json.dumps(e)) for e in events])


# ---------- recogida ----------
def bounds(lat, lon, radius):
    dlat = radius / 111_320
    dlon = dlat / max(0.05, math.cos(math.radians(lat)))
    return lat - dlat, lon - dlon, lat + dlat, lon + dlon


def ensure_venues(lat, lon, radius):
    s, w, n, e = bounds(lat, lon, radius)
    tiles = [(i, j) for i in range(math.floor(s / TILE), math.floor(n / TILE) + 1)
             for j in range(math.floor(w / TILE), math.floor(e / TILE) + 1)]

    def stale(c):
        return [t for t in tiles if not is_fresh(c, f"osm:{t[0]}:{t[1]}", VENUES_TTL)]
    with db() as c:  # quien ya tiene su zona guardada no espera a las descargas de otros
        if not stale(c):
            return
    with osm_lock, db() as c:  # una sola petición a Overpass a la vez
        missing = stale(c)
        if not missing:
            return
        s, n = min(t[0] for t in missing) * TILE, (max(t[0] for t in missing) + 1) * TILE
        w, e = min(t[1] for t in missing) * TILE, (max(t[1] for t in missing) + 1) * TILE
        venues = with_clubs(sources.fetch_venues(s, w, n, e), s, w, n, e)
        c.execute("DELETE FROM venues WHERE lat>=? AND lat<? AND lon>=? AND lon<?", (s, n, w, e))
        save_venues(c, venues)
        for i, j in missing:
            mark(c, f"osm:{i}:{j}")
        c.commit()


def with_clubs(venues, s, w, n, e):
    found = {v["id"]: v for v in venues}
    for club in CLUBS:
        if club.get("closed"):
            found.pop(club["id"], None)
        elif club["id"] in found:
            found[club["id"]].update(club)
        elif "lat" in club and s <= club["lat"] < n and w <= club["lon"] < e:
            found[club["id"]] = {**dict(address="", website=None, instagram=None, phone=None, hours=None, genres=[], copas=False), **club}
    return join_repeated(list(found.values()))


def join_repeated(venues):
    """El mapa trae algún local dos veces: mismo nombre a menos de 50 m es el mismo. Manda lo revisado a mano, luego la sala sobre el bar,
    y se completa con lo que solo tenga la otra ficha."""
    known, names, kept = {club["id"]: club for club in CLUBS}, {}, []
    for v in sorted(venues, key=lambda v: (v["id"] not in known, v["cat"] == "bar", not v["hours"], not v["address"], v["id"])):
        twins = names.setdefault(" ".join(v["name"].casefold().split()), [])
        same = next((k for k in twins if distance(k["lat"], k["lon"], v["lat"], v["lon"]) < 50), None)
        if not same:
            twins.append(v)
            kept.append(v)
            continue
        for key in ("address", "website", "instagram", "phone", "hours", "genres"):
            if not same[key] and key not in known.get(same["id"], {}):  # un dato vaciado a mano se queda vacío
                same[key] = v[key]
    return kept


def disco_places():
    return {sala.lower(): club for club in CLUBS for sala in club.get("discomadrid", []) if not club.get("closed")}


def refresh_discomadrid():
    try:
        events = sources.fetch_discomadrid(disco_places())
        with db() as c:
            save_events(c, "discomadrid", events)
            mark(c, "discomadrid")
            c.commit()
    except Exception:
        log.exception("DiscoMadrid")
        with db() as c:  # se conserva lo anterior y se reintenta a las 12 horas
            mark(c, "discomadrid", DISCO_TTL - AGENDA_TTL)
            c.commit()
    finally:
        with crawl_lock:
            crawling.discard("discomadrid")


def schedule_discomadrid(lat, lon):
    """La lee en segundo plano cada tres días. Devuelve 1 mientras está en curso."""
    if distance(lat, lon, 40.4169, -3.7035) > FAR or not disco_places():  # sus fiestas se enseñan hasta FAR
        return 0
    with db() as c:
        if is_fresh(c, "discomadrid", DISCO_TTL):
            return 0
    with crawl_lock:
        if "discomadrid" in crawling:
            return 1
        crawling.add("discomadrid")
    pool.submit(refresh_discomadrid)
    return 1


# Las fiestas se guardan con las coordenadas de su local: por ellas se le encuentra la dirección.
EVENTS = """SELECT e.doc, (SELECT json_extract(v.doc, '$.address') FROM venues v WHERE v.lat=e.lat AND v.lon=e.lon
                           AND json_extract(v.doc, '$.name')=json_extract(e.doc, '$.place')) AS address FROM events e """


def event_doc(row):
    e = json.loads(row["doc"])
    e["address"] = e.get("address") or row["address"]
    if e["place"] in SIZES:
        e["aforo"] = SIZES[e["place"]]
    return e


def with_site(v, site):
    """Completa un local con lo leído en su web."""
    v["offers"], v["price_range"] = site.get("offers", []), site.get("price_range")
    v["instagram"] = v["instagram"] or site.get("instagram")
    v["genres"] = sorted(set(v["genres"]) | set(site.get("genres", [])))
    if site.get("hours"):  # lo que dice el club manda sobre el mapa
        v["hours"], v["hours_source"] = site["hours"], "web"
    if site.get("hijacked"):
        v["website"] = None


def named_tonight(v, at):
    """Un local que algunas noches se llama de otra forma (Moondance es Skin en sus fiestas): «nights» en clubs.json."""
    night = at - timedelta(hours=5)  # la madrugada es de la noche anterior
    for other in v.get("nights", []):
        if {agenda.OSM_DAYS[night.weekday()], f"{night:%Y-%m-%d}"} & set(other["days"]):
            v.update({k: x for k, x in other.items() if k != "days"})


def with_party(v, parties, at):
    """Una fiesta con hora publicada dice más del local que su horario semanal. Primero la que está en marcha; si no hay, la próxima."""
    now, soon = at.isoformat(timespec="minutes"), (at + SOON).isoformat(timespec="minutes")
    live = [e for e in parties if e["start"] <= now < e["end"]]
    if live:
        last = max(live, key=lambda e: e["end"])
        return "open", None if last.get("end_guessed") else last["end"][11:]
    starts = [e["start"] for e in parties if now < e["start"] <= soon]
    return ("soon", min(starts)[11:]) if starts else None


def one_per_night(events):
    """Si la web del club ya anuncia la fiesta de esa noche, sobra la ficha genérica de DiscoMadrid."""
    own = [(e["place"], datetime.fromisoformat(e["start"])) for e in events if e["source"] == "web" and e["timed"]]
    return [e for e in events if e["source"] != "discomadrid" or not any(
        place == e["place"] and abs(datetime.fromisoformat(e["start"]) - start) <= SOON for place, start in own)]


def ensure_agendas(lat, lon):
    if not sources.in_madrid(lat, lon):
        return
    with agenda_lock, db() as c:
        if is_fresh(c, "madrid", AGENDA_TTL):
            return
        save_events(c, "madrid", sources.fetch_madrid())
        mark(c, "madrid")
        c.commit()


def crawl(venue, tz):
    try:
        try:
            info = sources.crawl_site(venue, tz)
        except Exception as ex:  # webs ajenas: cualquier fallo se anota y se reintenta mañana
            log.info("web de %s: %s", venue["name"], ex)
            info = None
        with db() as c:
            if info:
                for key in venue.get("ignore", []):
                    info[key] = [] if key == "events" else None
                shared = c.execute("SELECT count(*) FROM venues WHERE website=?", (venue["website"],)).fetchone()[0]
                events = info.pop("events")
                save_events(c, venue["id"], events if shared <= 1 else [])
                c.execute("REPLACE INTO sites VALUES(?,?)", (venue["id"], json.dumps(info)))
            mark(c, "site:" + venue["id"])
            c.commit()
    finally:
        with crawl_lock:
            crawling.discard(venue["id"])


def schedule_crawls(venues, tz):
    """Encola las webs cercanas sin leer. Devuelve cuántas de esta zona quedan en curso."""
    with db() as c:
        due = [v for v in venues if v["website"] and not is_fresh(c, "site:" + v["id"], SITE_TTL)][:CRAWL_BATCH]
    with crawl_lock:
        new = [v for v in due if v["id"] not in crawling]
        crawling.update(v["id"] for v in new)
    for v in new:
        pool.submit(crawl, v, tz)
    return len(due)


# ---------- horarios ----------
# Horas en que es razonable proponer un local SIN horario publicado (se marca como no confirmado).
USUAL = {"bar": (12, 26), "discoteca": (23.5, 30), "conciertos": (19, 27), "karaoke": (18, 28)}
SOON = timedelta(minutes=90)
WEEK = 7  # noches de fiestas que se enseñan, contando la de hoy
FAR, FAR_MAX = 40_000, 20  # hasta dónde se buscan fiestas (m) y, si se pide un radio y no hay ninguna, cuántas se enseñan
FOOD = re.compile(r"churrer|chocolater|cafeter|restaurante|helader|pizzer", re.I)


DAY_LIST = re.compile(r"\b(Mo|Tu|We|Th|Fr|Sa|Su|PH|SH), +(?=(?:Mo|Tu|We|Th|Fr|Sa|Su|PH|SH)\b)")


@lru_cache(20000)
def parse_hours(text, lat, lon):
    try:
        text = DAY_LIST.sub(r"\1,", text)  # "Fr, Sa 00:00-06:00" se leería como viernes abierto todo el día
        return OpeningHours(text, coords=(lat, lon), auto_timezone=False)
    except Exception:  # horario mal escrito en el mapa: se trata como desconocido
        return None


# En "Mo-Fr 18:00-03:00; Sa 20:00-04:00" la biblioteca aplica la regla del sábado también a la madrugada
# que viene del viernes. Aquí cada noche sigue la regla del día en que empieza.
def night_end(rules, day):
    """Hasta cuándo dura lo que está abierto a las 23:59 de ese día; None si está cerrado."""
    last = day + timedelta(hours=23, minutes=59)
    if rules[0].is_open(last):
        rule = next((r for r in rules[1:] if r.is_open(last)), rules[0])
        return rule.next_change(last) or datetime.max


def open_until(rules, at, chain=True):
    """Hora de cierre si está abierto en ese momento; None si está cerrado. rules: horario completo y sus reglas, de última a primera."""
    today = at.replace(hour=0, minute=0)
    yesterday, tomorrow = today - timedelta(days=1), today + timedelta(days=1)
    end = night_end(rules, yesterday)
    if end and at < end:
        return end
    if not rules[0].is_open(at):
        return None
    rule = next((r for r in rules[1:] if r.is_open(at)), rules[0])
    last = yesterday + timedelta(hours=23, minutes=59)
    if rule.is_open(last) and at < (rule.next_change(last) or datetime.max) <= today + timedelta(hours=12):
        return None  # madrugada de una noche que, según su propia regla, ya había cerrado
    end = rules[0].next_change(at) or datetime.max
    if end >= tomorrow:
        end = night_end(rules, today) or end
        if end == tomorrow and chain:
            end = open_until(rules, tomorrow, chain=False) or end
    return end


def status(v, at):
    """(estado, hora) con estado open | soon | closed | unknown | unlikely. Hora de cierre, o de apertura si es soon."""
    place = round(v["lat"], 1), round(v["lon"], 1)
    hours = v["hours"] if v["cat"] == "bar" or not v["hours"] else agenda.night_days(v["hours"])
    oh = parse_hours(hours, *place) if hours else None
    if oh:
        rules = [oh, *filter(None, (parse_hours(t.strip(), *place) for t in reversed(hours.split(";")) if t.strip()))]
        end = open_until(rules, at)
        if end:
            return "open", end.strftime("%H:%M") if end - at < timedelta(hours=24) else None
        if not oh.is_unknown(at):
            opens = oh.next_change(at)
            if v["cat"] != "bar" and opens and opens - at <= SOON and open_until(rules, opens):
                return "soon", opens.strftime("%H:%M")
            return "closed", None
    a, b = v.get("usual") or USUAL[v["cat"]]
    h = at.hour + at.minute / 60
    return ("unknown" if a <= h < b or a <= h + 24 < b else "unlikely"), None


def party_rank(v):
    """0 discotecas, salas y karaokes; 1 bares de copas o que cierran tarde; 2 otros bares; 3 sitios de comer."""
    if v["cat"] != "bar":
        return 0
    if FOOD.search(v["name"]):
        return 3
    late = v["closes"] and "02:00" <= v["closes"] <= "07:00"
    return 1 if v["copas"] or v["genres"] or late else 2


def local_now(tz):
    return datetime.now(ZoneInfo(tz)).replace(tzinfo=None, second=0, microsecond=0)


def distance(lat1, lon1, lat2, lon2):
    p = math.pi / 180
    a = (math.sin((lat2 - lat1) * p / 2) ** 2
         + math.cos(lat1 * p) * math.cos(lat2 * p) * math.sin((lon2 - lon1) * p / 2) ** 2)
    return round(12_742_000 * math.asin(math.sqrt(a)))


# ---------- API ----------
@app.get("/")
def index():
    return app.send_static_file("index.html")


@app.get("/api/cerca")
def nearby():
    try:
        lat, lon = float(request.args["lat"]), float(request.args["lon"])
        anywhere = "radio" not in request.args  # sin radio: todas las fiestas hasta FAR; los locales, hasta MAX_RADIUS
        radius = min(max(int(request.args.get("radio", MAX_RADIUS)), 200), MAX_RADIUS)
        if not (abs(lat) <= 85 and abs(lon) <= 180):
            raise ValueError
    except (KeyError, ValueError):
        return jsonify(error="Ubicación no válida"), 400
    tz = get_tz(lon, lat) or "UTC"
    at = local_now(tz)

    warnings = []
    for label, job in (("los locales", lambda: ensure_venues(lat, lon, radius)),
                       ("la agenda municipal", lambda: ensure_agendas(lat, lon))):
        try:
            job()
        except Exception:
            log.exception("al actualizar %s", label)
            warnings.append(f"No se han podido actualizar {label}; puede faltar información.")

    s, w, n, e = bounds(lat, lon, radius)
    box = (s, n, w, e)
    s, w, n, e = bounds(lat, lon, FAR)
    wide = (s, n, w, e)
    with db() as c:
        rows = c.execute("""SELECT v.doc, s.doc AS site FROM venues v LEFT JOIN sites s ON s.venue_id=v.id
                            WHERE v.lat BETWEEN ? AND ? AND v.lon BETWEEN ? AND ?""", box).fetchall()
        tonight = (at - timedelta(hours=5)).date()  # la madrugada cuenta como el día anterior
        last = datetime.combine(tonight, datetime.min.time()) + timedelta(days=WEEK, hours=5)
        ev_rows = c.execute(EVENTS + """WHERE e.lat BETWEEN ? AND ? AND e.lon BETWEEN ? AND ?
                               AND e.end>? AND e.start<? ORDER BY e.start""",
                            (*wide, tonight.isoformat(), last.isoformat())).fetchall()

    def near(x):
        x["dist"] = distance(lat, lon, x["lat"], x["lon"])
        return x

    parties = {}
    for x in map(event_doc, ev_rows):
        if x["timed"] and x["source"] != "madrid":
            parties.setdefault(x["place"], []).append(x)
    everything = []
    for r in rows:
        v = near(json.loads(r["doc"]))
        if v["dist"] > radius:
            continue
        with_site(v, json.loads(r["site"]) if r["site"] else {})
        named_tonight(v, at)
        v["status"], hour = status(v, at)
        party = with_party(v, parties.get(v["name"], []), at) if v["cat"] != "bar" else None
        if party and (v["status"] != "open" or party[0] == "open" and party[1]):  # abierto por horario: solo manda la fiesta en marcha que dice cuándo acaba
            (v["status"], hour), v["hours_source"] = party, "fiesta"
        v["closes"], v["opens"] = (None, hour) if v["status"] == "soon" else (hour, None)
        everything.append(v)
    everything.sort(key=lambda v: v["dist"])
    pending = schedule_crawls(everything, tz) + schedule_discomadrid(lat, lon)
    shown = {"open": 0, "soon": 1, "unknown": 2}
    venues = sorted((v for v in everything if v["status"] in shown),
                    key=lambda v: (party_rank(v), shown[v["status"]], v["dist"]))
    events = one_per_night([x for x in map(near, map(event_doc, ev_rows)) if x["dist"] <= FAR])
    for x in events:
        start = datetime.fromisoformat(x["start"])
        x["night"] = max((start - timedelta(hours=5 * x["timed"])).date(), tonight).isoformat()
        x["live"] = x["timed"] and start <= at
    # Lo que aún no ha acabado: noche a noche, por hora y, a la misma hora, la sala más grande y luego la más cercana. Igual en movil.js. Sin hora publicada, al final de su noche.
    events = [x for x in events if (x["end"] > at.isoformat() if x["timed"] else x["end"][:10] >= tonight.isoformat())]
    inside = [x for x in events if anywhere or x["dist"] <= radius]
    far = bool(events) and not inside
    events = sorted(inside or sorted(events, key=lambda x: x["dist"])[:FAR_MAX],
                    key=lambda x: (x["night"], not x["timed"], max(x["start"], at.isoformat()), -x.get("aforo", USUAL_SIZE), x["dist"]))
    return jsonify(at=at.isoformat(), total=len(everything), venues=venues, events=events, far=far,
                   pending=pending, warnings=warnings)


@app.after_request
def compress(r):  # la lista de locales pesa cientos de KB y se pide varias veces: comprimida, la séptima parte
    if r.is_json and not r.direct_passthrough and "gzip" in request.headers.get("Accept-Encoding", "") and len(r.get_data()) > 1000:
        r.set_data(gzip.compress(r.get_data(), 5))
        r.headers["Content-Encoding"] = "gzip"
        r.vary.add("Accept-Encoding")
    return r


@lru_cache(2000)
def cached_geocode(q):
    with geo_lock:  # Nominatim admite como mucho 1 petición por segundo
        time.sleep(1)
        return sources.geocode(q)


@app.get("/api/zona")
def zone():
    q = " ".join(request.args.get("q", "").lower().split())[:120]
    if len(q) < 2:
        return jsonify(error="Escribe una zona"), 400
    try:
        hit = cached_geocode(q)
    except Exception:
        log.exception("geocodificación")
        return jsonify(error="El buscador de zonas no responde"), 502
    return jsonify(hit) if hit else (jsonify(error="No encuentro esa zona"), 404)


init_db()

if __name__ == "__main__":
    from waitress import serve
    logging.basicConfig(level=logging.INFO)
    port = int(os.environ.get("PORT", 8000))
    print(f"NonStop en http://localhost:{port}")
    serve(app, host=os.environ.get("HOST", "127.0.0.1"), port=port, threads=8)
