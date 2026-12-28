"""Fuentes de datos: OpenStreetMap (locales), webs de los locales y agendas municipales.

Todas las fechas de eventos son hora local del sitio, sin zona ("2026-12-31T23:30").
"""
import hashlib
import html
import ipaddress
import json
import logging
import re
import socket
import time
from collections import Counter
from datetime import datetime, timedelta
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

import agenda

UA = "PartyFinder/0.1"
DAYS_AHEAD = 14

# ---------- clasificación ----------
# Solo fiesta. "events_venue" queda fuera: son sobre todo caterings y palacios de boda.
OSM_CATS = {"nightclub": "discoteca", "music_venue": "conciertos", "karaoke_box": "karaoke",
            "bar": "bar", "pub": "bar", "biergarten": "bar"}
# Salas de música que en el mapa figuran como teatro.
RESCUED = {2696236497: "conciertos",  # Café Berlín
           3178067745: "conciertos"}  # Sala Galileo Galilei
# Nombres que delatan un bar de copas.
COPAS = re.compile(r"cocktail|c[oó]ctel|copas|\bpub\b|\bclub\b|disco|karaoke|music|lounge", re.I)
GENRES = {
    "techno": r"techno|tekno", "house": r"(?:deep|tech|afro)?[ -]?house(?= |,|\.|$)",
    "electrónica": r"electr[oó]nica|drum ?(?:&|and|n|´n´|'n') ?bass|trance|edm",
    "reggaeton": r"reggaet[oó]n|regueton|reguet[oó]n|perreo|urbano latino",
    "latino": r"salsa y bachata|bachata|merengue|cumbia|m[uú]sica latina",
    "hip hop": r"hip[ -]?hop|\brap\b|\btrap\b", "rock": r"rock|punk|metal(?:era|ero)?|garage",
    "indie": r"indie", "pop": r"\bpop\b", "jazz": r"jazz|swing", "blues y soul": r"blues|soul|funk",
    "flamenco": r"flamenc[oa]", "reggae": r"reggae|\bska\b|\bdub\b",
    "karaoke": r"karaoke", "comedia": r"mon[oó]logos?|stand[ -]?up|comedia|humor",
}
GENRES = {g: re.compile(rf"(?<!\w)(?:{p})(?!\w)", re.I) for g, p in GENRES.items()}


def find_genres(text, minimum=1):
    return [g for g, rx in GENRES.items() if len(rx.findall(text)) >= minimum]


OFFER = re.compile(
    r"(?<!\w)(?:happy ?hours?|hora feliz|[23] ?x ?[12]|dos por uno|"
    r"(?:entrada|acceso) (?:gratis|gratuit[ao])|(?:copa|chupito|consumici[oó]n) gratis|"
    r"\d{1,2} ?[%€] (?:de )?(?:dto\.?|descuento)|cubos? de (?:cervezas?|botellines))(?!\w)", re.I)


def find_offers(text, limit=3):
    """Fragmentos cortos alrededor de cada oferta, sin solaparse."""
    out, last = [], -1
    for m in OFFER.finditer(text):
        if m.start() < last:
            continue
        a, b = max(0, m.start() - 50), min(len(text), m.end() + 70)
        if a:
            a = text.find(" ", a, m.start()) + 1 or m.start()
        if b < len(text):
            b = max(text.rfind(" ", m.end(), b), m.end())
        last = b
        years = [int(y) for y in re.findall(r"\b20\d\d\b", text[a:b])]
        if years and max(years) < datetime.now().year:
            continue  # promoción caducada
        out.append(text[a:b].strip())
        if len(out) == limit:
            break
    return out


def http_url(u):
    """URL http(s) normalizada, o None (evita javascript: y similares)."""
    u = (u or "").strip().split(";")[0]
    if u and "://" not in u and re.match(r"[\w-]+(\.[\w-]+)+", u):
        u = "https://" + u
    return u if u.lower().startswith(("http://", "https://")) else None


# ---------- OpenStreetMap ----------
OVERPASS = ["https://overpass-api.de/api/interpreter", "https://overpass.private.coffee/api/interpreter"]


def overpass_query(s, w, n, e):
    box = f"({s:.4f},{w:.4f},{n:.4f},{e:.4f})"
    return (
        "[out:json][timeout:25];("
        f'nwr["amenity"~"^({"|".join(OSM_CATS)})$"]["name"]{box};'
        f'node(id:{",".join(map(str, RESCUED))}){box};'
        ");out center tags;")


def fetch_venues(s, w, n, e):
    error = None
    for url in OVERPASS:
        try:
            r = requests.post(url, data={"data": overpass_query(s, w, n, e)},
                              headers={"User-Agent": UA}, timeout=(5, 30))
            r.raise_for_status()
            body = r.json()
            # Overpass devuelve 200 con "remark" si se queda sin tiempo: resultado incompleto.
            if "error" in body.get("remark", ""):
                raise RuntimeError(body["remark"])
            return [v for v in map(parse_venue, body["elements"]) if v]
        except (requests.RequestException, ValueError, RuntimeError) as ex:
            error = ex
    raise RuntimeError(f"OpenStreetMap no responde: {error}")


def parse_venue(el):
    t = el.get("tags", {})
    pos = el.get("center", el)
    kind = t.get("amenity")
    cat = RESCUED.get(el["id"]) if el["type"] == "node" else None
    cat = cat or OSM_CATS.get(kind)
    if not cat or not t.get("name") or "lat" not in pos:
        return None
    insta = t.get("contact:instagram") or t.get("instagram") or ""
    if insta and "instagram.com" not in insta:
        insta = "https://www.instagram.com/" + insta.strip().lstrip("@")
    web = http_url(t.get("website") or t.get("contact:website"))
    if web and "instagram.com" in web:
        insta, web = insta or web, None
    return dict(
        id=f"{el['type'][0]}{el['id']}", name=t["name"], cat=cat,
        copas=kind == "pub" or bool(COPAS.search(t["name"])),
        lat=pos["lat"], lon=pos["lon"],
        address=" ".join(filter(None, [t.get("addr:street"), t.get("addr:housenumber")])),
        website=web, instagram=http_url(insta), phone=t.get("phone") or t.get("contact:phone"),
        hours=t.get("opening_hours"),
        genres=find_genres(" ".join([t["name"], t.get("music", ""), t.get("description", "")])))


# ---------- descarga segura de webs ----------
class Blocked(Exception):
    pass


def check_public(url):
    """Las URL vienen de datos que edita cualquiera: nunca pedir direcciones internas."""
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname or p.port not in (None, 80, 443):
        raise Blocked(url)
    for info in socket.getaddrinfo(p.hostname, p.port or 443, type=socket.SOCK_STREAM):
        if not ipaddress.ip_address(info[4][0]).is_global:
            raise Blocked(url)
    # shortcut: un DNS que cambie entre esta comprobación y la conexión la esquiva;
    # al publicar en un servidor, bloquear además la red interna en el cortafuegos.


def safe_get(url, max_bytes=2_000_000, seconds=15):
    deadline = time.monotonic() + seconds
    for _ in range(5):
        check_public(url)
        with requests.get(url, headers={"User-Agent": UA}, timeout=(4, 7),
                          stream=True, allow_redirects=False) as r:
            if r.is_redirect:
                url = urljoin(url, r.headers["location"])
                continue
            body = b""
            for chunk in r.iter_content(65536):
                body += chunk
                if len(body) > max_bytes or time.monotonic() > deadline:
                    break
            return r.status_code, url, body
    raise Blocked("demasiadas redirecciones")


def robots_for(url):
    rp = RobotFileParser()
    status, _, body = safe_get(urljoin(url, "/robots.txt"), 200_000)
    if status >= 500:
        rp.disallow_all = True
    rp.parse(body.decode("utf8", "replace").splitlines() if status == 200 else [])
    return rp


# ---------- webs de locales ----------
AGENDA = re.compile(r"agenda|event|programaci|cartelera|concierto|fiesta|promo|oferta|calendar|happy", re.I)


# Portales donde la página habla también de otros locales: sus ofertas no son de este.
PORTALS = re.compile(r"(^|\.)(privateaser|tripadvisor|facebook|thefork|eltenedor|google|linktr)\.\w+(\.\w+)?$")


def agenda_first(url):
    """Primero la agenda general; las fichas sueltas de eventos, después."""
    path = urlparse(url).path.strip("/").lower()
    general = re.fullmatch(r"([a-z]{2}/)?(agenda|programaci[oó]n|programa|calendar(io)?|(proximos-)?(eventos|events|conciertos|fiestas))(\.\w+)?", path)
    return not general, path.count("/"), len(path)


OLD_POST = re.compile(r"/(20\d\d)/(0[1-9]|1[0-2])/")


def is_old(e):
    """Entrada de blog de hace años: «30 de diciembre» sin año parece de este, pero la dirección dice cuándo se publicó."""
    posted = OLD_POST.search(e["url"] or "")
    return bool(posted) and datetime.fromisoformat(e["start"]) - datetime(int(posted[1]), int(posted[2]), 1) > timedelta(days=330)


def night_of(e):
    """Noche a la que pertenece: hasta las 5:00 cuenta como el día anterior."""
    return (datetime.fromisoformat(e["start"]) - timedelta(hours=5 * e["timed"])).date()


def merge_same(events, venue):
    """Une las fichas repetidas de un local: misma noche y mismo enlace, o misma noche y mismo título, salvo que las horas
    disten más de 2 h (dos sesiones). Manda la que trae hora y ficha propia; se queda el título más completo."""
    general = {venue["website"], venue.get("agenda")}
    front = lambda u: u == venue["website"] or not urlparse(u).path.strip("/")
    listing = lambda u: u in general or not urlparse(u).path.strip("/") or not agenda_first(u)[0]
    words = lambda e: re.findall(r"\w+", e["title"].lower())
    start = lambda e: datetime.fromisoformat(e["start"])
    kept = []
    for e in sorted(events, key=lambda e: (not e["timed"], listing(e["url"]), bool(e.get("end_guessed")))):
        same = next((k for k in kept if night_of(k) == night_of(e)
                     and (k["url"] == e["url"] and not listing(e["url"]) or words(k) == words(e))
                     and not (k["timed"] and e["timed"] and abs(start(k) - start(e)) > timedelta(hours=2))), None)
        if not same and front(e["url"]) and e["timed"] and any(k["timed"] and k["start"] == e["start"] and not listing(k["url"]) for k in kept):
            continue  # anuncio general de la portada: esa sesión ya tiene su ficha
        if not same:
            kept.append(dict(e))
            continue
        same["title"] = max(same["title"], e["title"], key=len)
        same["genres"] = sorted({*same["genres"], *e["genres"]})
        if same["price"] is None:
            same["price"], same["price_label"] = e["price"], e["price_label"]
    return kept


def crawl_site(venue, tz):
    """Lee la agenda conocida, la portada y hasta 2 páginas más de agenda u ofertas."""
    out = dict(genres=[], offers=[], events=[], price_range=None, instagram=None, hours=None, hijacked=False)
    if PORTALS.search(urlparse(venue["website"]).hostname or ""):
        return out
    robots, seen, texts = {}, set(), []
    start = [u for u in (venue.get("agenda"), venue["website"]) if u]
    queue, limit = list(dict.fromkeys(start)), len(set(start)) + 2
    while queue and len(seen) < limit:
        url = queue.pop(0)
        if url in seen or (out["events"] and url not in start and agenda_first(url)[0] and re.search("event|concierto", url, re.I)):
            continue  # con la agenda leída, las fichas sueltas sobran
        site = urlparse(url).netloc
        if site not in robots:
            robots[site] = robots_for(url)
        if not robots[site].can_fetch(UA, url):
            continue
        seen.add(url)
        status, final, body = safe_get(url)
        if status != 200:
            continue
        soup, listed = BeautifulSoup(body, "html.parser"), []
        for node in walk_jsonld(soup):
            ev = parse_event(node, venue, tz, final)
            if ev:
                listed.append(ev)
            out["price_range"] = out["price_range"] or (str(node.get("priceRange") or "")[:20] or None)
        host = urlparse(final).hostname
        for a in soup.find_all("a", href=True):
            link = urljoin(final, a["href"]).split("#")[0]
            if re.match(r"https?://(www\.)?instagram\.com/[\w.]+/?($|\?)", link):
                out["instagram"] = out["instagram"] or link
            elif url in start and urlparse(link).hostname == host and AGENDA.search(link + a.get_text()):
                queue.append(link)
        queue.sort(key=lambda u: (u not in start, agenda_first(u)))
        for tag in soup(["script", "style", "noscript", "template", "svg"]):
            tag.decompose()
        text = " ".join(soup.get_text(" ").split())
        if agenda.is_hijacked(text):
            return dict(genres=[], offers=[], events=[], price_range=None, instagram=None, hours=None, hijacked=True)
        texts.append(text)
        found = agenda.find_events(soup, venue, final)
        if len(listed) == 1:  # ficha de una sola fiesta: los demás textos de esa noche hablan de ella
            found = [e for e in found if night_of(e) != night_of(listed[0])]
        out["events"] += listed + found
        out["hours"] = out["hours"] or agenda.find_hours(text)
        out["offers"] += [dict(text=o, url=final) for o in find_offers(text)]
    out["genres"] = find_genres(" ".join(texts), minimum=2)
    out["offers"] = list({o["text"]: o for o in out["offers"]}.values())[:4]
    parties = {}
    for e in out["events"]:  # la misma fiesta puede salir en varias páginas: gana la que trae hora
        key = " ".join(re.findall(r"\w+", e["title"].lower())), e["start"][:10]
        if key not in parties or (e["timed"] and not parties[key]["timed"]):
            parties[key] = {**e, "checked": f"{datetime.now():%Y-%m-%d}"}
    allday = Counter(title for (title, _), e in parties.items() if e["start"].endswith("T00:00"))
    # lo que "empieza" a las 00:00 cuatro días o más es una exposición, no una fiesta
    out["events"] = merge_same([e for (title, _), e in parties.items() if allday[title] < 4 and not is_old(e)], venue)
    return out


def walk_jsonld(soup):
    def walk(x):
        if isinstance(x, list):
            for y in x:
                yield from walk(y)
        elif isinstance(x, dict):
            yield x
            for y in x.values():
                if isinstance(y, (dict, list)):
                    yield from walk(y)
    for s in soup.find_all("script", type="application/ld+json"):
        try:
            yield from walk(json.loads(s.string or "", strict=False))
        except ValueError:
            pass


def local(iso, tz):
    d = datetime.fromisoformat(iso)
    return d.astimezone(ZoneInfo(tz)).replace(tzinfo=None) if d.tzinfo else d


# Anuncios que algunas webs publican como si fueran un evento.
# Ni anuncios ni restos de la página: etiquetas HTML sueltas o títulos sin una sola letra.
BANNER = re.compile(r".*<\w|[\W\d_]*$|reserva escrib|contacta con |todos los (lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bados|domingos)\b|(celebra|organiza|reserva|alquila) (tu|tus|el|la|nuestr[ao])\b|"
                    r"(enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|octubre|noviembre|diciembre)"
                    r"( 20\d\d)?$", re.I)


# Ni infantil ni exposiciones.
KIDS = re.compile(r"\bexpo(sici[oó]n(es)?)?\b|\bdisney\b|\binfantil|en familia|para niñ[oa]s|pap[aá] noel|cuentacuentos", re.I)


NEW_YEAR = re.compile(r"nochevieja|fin de año|new year|\bnye\b|campanadas", re.I)


def parse_event(node, venue, tz, page):
    types = node.get("@type")
    types = types if isinstance(types, list) else [types]
    if not any(isinstance(t, str) and t.endswith(("Event", "Festival")) for t in types):
        return None
    if "Cancelled" in str(node.get("eventStatus")) or "Postponed" in str(node.get("eventStatus")):
        return None
    try:
        start = local(node["startDate"], tz)
        end = local(node["endDate"], tz) if node.get("endDate") else start
    except (KeyError, ValueError, TypeError):
        return None
    if end - start > timedelta(days=60):
        return None  # avisos permanentes, no eventos
    # Solo fecha: la hora es desconocida. De 0:00 a 23:59: anuncio o exposición, no una fiesta.
    date_only = len(str(node["startDate"])) == 10
    if not date_only and end - start >= timedelta(hours=20):
        return None
    if date_only:
        end = max(end, start) + timedelta(hours=23, minutes=59)
    guessed = not date_only and end <= start
    if guessed:
        end = start + timedelta(hours=3)
    today = datetime.now()
    if end < today - timedelta(days=1) or start > today + timedelta(days=DAYS_AHEAD):
        return None
    clean = lambda s: " ".join(BeautifulSoup(html.unescape(str(s or "")), "html.parser").get_text(" ").split())
    title = clean(node.get("name"))
    if (start.month, start.day) == (12, 31) and not date_only and start.hour < 6 and NEW_YEAR.search(title):
        start, end = start + timedelta(days=1), end + timedelta(days=1)  # "31 de diciembre a la 1:00" es la madrugada del 1
    if not title or BANNER.match(title) or KIDS.search(title):
        return None
    offers = node.get("offers") or {}
    offers = (offers[0] if offers else {}) if isinstance(offers, list) else offers
    offers = offers if isinstance(offers, dict) else {}
    raw = offers.get("price", offers.get("lowPrice"))
    price = parse_price(raw)
    if price == 0 and re.search(r"\d", str(raw)):
        price = None  # un 0 suele ser el valor por defecto del plugin, no una entrada gratis
    # Muchas webs dejan el USD por defecto del plugin: solo mostramos € donde se usa.
    unit = " €" if offers.get("priceCurrency") == "EUR" or tz == "Europe/Madrid" else ""
    label = "Gratis" if price == 0 else f"{price:g}{unit}" if price is not None else None
    # shortcut: se asume que los eventos de la web de un local ocurren en ese local.
    event = make_event("web", title, "conciertos" if venue["cat"] == "bar" else venue["cat"],
                      start, end, venue["name"], venue["lat"], venue["lon"], price, label,
                      http_url(urljoin(page, str(node.get("url") or ""))) or page,
                      find_genres(title + " " + clean(node.get("description"))),
                      timed=not date_only)
    event["end_guessed"] = guessed
    return event


def parse_price(raw):
    """0 si es gratis, None si no se sabe."""
    if raw is None or raw == "":
        return None
    s = str(raw).lower()
    m = re.search(r"\d+(?:[.,]\d{1,2})?", s)
    if m:
        return float(m[0].replace(",", "."))
    return 0.0 if re.search(r"grat|libre|free", s) else None


def make_event(source, title, cat, start, end, place, lat, lon, price, price_label, url, genres,
               timed=True):
    fmt = "%Y-%m-%dT%H:%M"
    key = f"{source}|{title}|{start:{fmt}}|{lat}|{lon}"
    return dict(id=hashlib.sha1(key.encode()).hexdigest()[:16], source=source, title=title, cat=cat,
                start=start.strftime(fmt), end=end.strftime(fmt), place=place, lat=lat, lon=lon,
                price=price, price_label=price_label, url=url, genres=genres, timed=timed)


# ---------- DiscoMadrid ----------
# Su aviso legal permite citar indicando la fuente y enlazando a la página de origen: solo datos sueltos y siempre con enlace.
DISCO_URL = "https://discomadrid.com/fiestas/page/{}/"
DISCO_PAGES = 25


def fetch_discomadrid(places):
    """Fiestas de los próximos días. places: nombre de la sala en DiscoMadrid (minúsculas) -> name, cat, lat, lon."""
    robots, today, out = robots_for(DISCO_URL), datetime.now().replace(hour=0, minute=0, second=0, microsecond=0), []
    for n in range(1, DISCO_PAGES + 1):
        url = DISCO_URL.format(n)
        if not robots.can_fetch(UA, url):
            break
        status, _, body = safe_get(url)
        if status != 200:
            if n == 1:
                raise RuntimeError(f"DiscoMadrid responde {status}")
            break
        page = body.decode("utf-8", "replace")
        out += parse_discomadrid(page, places, today)
        dates = [agenda.to_date(m, today) for m in map(agenda.DATE.search, re.findall(r'es-fecha">([^<]+)', page)) if m]
        if not dates or max(filter(None, dates), default=today) > today + timedelta(days=DAYS_AHEAD):
            break
        time.sleep(0.5)
    return list({e["id"]: e for e in out}.values())


def parse_discomadrid(page, places, today):
    events, missing = [], set()
    for card in BeautifulSoup(page, "html.parser").find_all("article", class_="dm-tarjeta"):
        sala = card.get("data-dm-sala", "")
        place = places.get(sala.lower())
        if sala and not place:
            missing.add(sala)
        date, link, info = card.select_one(".es-fecha"), card.find("a", href=True), card.select_one(".dm-datos")
        date = date and agenda.DATE.search(date.get_text(" "))
        day = date and agenda.to_date(date, today)
        info = info.get_text(" ") if info else ""
        hours = agenda.RANGE.search(info)
        if not (place and day and link and hours) or not today - timedelta(days=1) <= day <= today + timedelta(days=DAYS_AHEAD):
            continue
        start, end = day + agenda.clock(hours[1]), day + agenda.clock(hours[2])
        if start.hour < 6:  # "viernes 00:15" es la noche del viernes
            start, end = start + timedelta(days=1), end + timedelta(days=1)
        if end <= start:
            end += timedelta(days=1)
        price, age = card.select_one(".es-precio"), re.search(r"\+\d\d\b", info)
        price = " ".join(price.get_text(" ").split()) if price and re.search(r"\d|grat", price.get_text(), re.I) else None
        title = " ".join(card["data-dm-fiesta"].split())
        events.append({**make_event("discomadrid", title, place["cat"], start, end, place["name"], place["lat"], place["lon"],
                                    parse_price(price), price, http_url(link["href"]) or DISCO_URL.format(1), find_genres(f"{title} {info}")),
                       "age": age and age[0], "address": place.get("address")})
    if missing:
        logging.getLogger("partyfinder").warning("DiscoMadrid anuncia salas que no están en clubs.json: %s", ", ".join(sorted(missing)))
    return events


# ---------- agenda del Ayuntamiento de Madrid ----------
MADRID_URL = "https://datos.madrid.es/egob/catalogo/206974-0-agenda-eventos-culturales-100.json"
MADRID_CATS = {
    "conciertos": ("Musica", "JazzSoulFunkySwingReagge", "Flamenco"),
    "fiestas": ("FiestasNavidadesReyes", "Navidad", "Ferias", "ActividadesCalleArteUrbano"),
}
MADRID_CATS = {t: c for c, ts in MADRID_CATS.items() for t in ts}
# La agenda es casi toda infantil o de centros culturales: solo pasa lo que empieza tarde o suena a fiesta.
PARTY = re.compile(r"\b(verbenas?|fiestas?|dj|djs|charangas?|orquesta|discoteca)\b", re.I)
NOT_PARTY = re.compile(r"\b(infantil(es)?|familiar(es)?|talleres|taller|cor(o|os|al|ales)|bel[eé]n(es)?|teatro|cine|"
                       r"exposici[oó]n|cuentacuentos|cabalgatas?|aplazad[oa]|cancelad[oa]|suspendid[oa]|"
                       r"parroquia|iglesia|biblioteca|mayores)\b", re.I)
WEEK = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]


def in_madrid(lat, lon):
    return 40.30 < lat < 40.65 and -3.90 < lon < -3.50


def fetch_madrid():
    r = requests.get(MADRID_URL, headers={"User-Agent": UA}, timeout=(5, 40))
    r.raise_for_status()
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    return [e for item in json.loads(r.content, strict=False)["@graph"] for e in parse_madrid(item, today)]


def parse_madrid(x, today):
    """Un evento con recurrencia se despliega en una entrada por día."""
    cat = MADRID_CATS.get(x.get("@type", "").split("/")[-1])
    audience = x.get("audience", "")
    title, place = html.unescape(x["title"]), x.get("event-location", "")
    if not cat or "location" not in x or re.search("Niños|Familias|Mayores", audience) or NOT_PARTY.search(f"{title} {place}"):
        return []
    if not re.fullmatch(r"\d{1,2}:\d\d", x.get("time") or ""):
        return []
    h, m = map(int, x["time"].split(":"))
    if h < 18 or (h < 21 and not PARTY.search(title) and not find_genres(title)):
        return []
    first = datetime.fromisoformat(x["dtstart"][:10])
    last = datetime.fromisoformat(x["dtend"][:10])
    days = x.get("recurrence", {}).get("days", "")
    skip = {tuple(map(int, d.split("/"))) for d in x.get("excluded-days", "").split(";") if d.count("/") == 2}
    price = 0.0 if x.get("free") else parse_price(x.get("price"))
    label = "Gratis" if price == 0 else (x.get("price") or None)
    out = []
    for i in range(-1, DAYS_AHEAD):
        d = today + timedelta(days=i)
        if not first <= d <= last or (d.day, d.month, d.year) in skip:
            continue
        if days and WEEK[d.weekday()] not in days.split(","):
            continue
        start = d.replace(hour=h, minute=m)
        out.append(make_event("madrid", title, cat, start,
                              start + timedelta(hours=2), place,
                              x["location"]["latitude"], x["location"]["longitude"], price, label,
                              http_url(x.get("link")), find_genres(title + " " + x.get("description", ""))))
    return out


# ---------- buscador de zonas ----------
def geocode(q):
    """Da prioridad a Madrid, pero también encuentra otras ciudades."""
    r = requests.get("https://nominatim.openstreetmap.org/search",
                     params={"q": q, "format": "jsonv2", "limit": 1, "accept-language": "es",
                             "viewbox": "-3.90,40.65,-3.50,40.30"},
                     headers={"User-Agent": UA}, timeout=10)
    r.raise_for_status()
    hit = r.json()
    return dict(lat=float(hit[0]["lat"]), lon=float(hit[0]["lon"]), name=hit[0]["display_name"]) if hit else None
