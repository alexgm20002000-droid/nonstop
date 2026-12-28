"""Lee fiestas y horarios escritos como texto normal en las webs de los clubes."""
import re
from collections import Counter
from datetime import datetime, timedelta
from urllib.parse import urljoin, urlparse

from bs4 import NavigableString

import sources

# ---------- fechas y horas ----------
MONTHS = {n: i for i, names in enumerate((
    "enero ene january jan", "febrero feb february", "marzo mar march", "abril abr april apr", "mayo may", "junio jun june",
    "julio jul july", "agosto ago august aug", "septiembre setiembre sept sep september", "octubre oct october",
    "noviembre nov november", "diciembre dic december dec"), 1) for n in names.split()}
DAYS = {"lun": 0, "mar": 1, "mie": 2, "mié": 2, "jue": 3, "vie": 4, "sab": 5, "sáb": 5, "dom": 6,
        "mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
DAY = (r"(?:lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bados?|domingos?|lun|mar|mi[eé]|jue|vier|vie|s[aá]b|dom|"
       r"(?:mon|tues|wednes|thurs|fri|satur|sun)day|mon|tue|wed|thu|fri|sat|sun)\b")
_MONTH = "|".join(sorted(MONTHS, key=len, reverse=True))
DATE = re.compile(rf"(?:\b(?P<wd>{DAY})[.,]?\s*(?:d[ií]a\s*)?)?(?<![\d.,:/€])(?:"
                  rf"(?P<d>\d{{1,2}})(?:st|nd|rd|th)?\s*(?:de\s+)?(?P<m>{_MONTH})\b\.?(?:\s*(?:de\s+|,\s*)?(?P<y>20\d\d)\b)?|"
                  rf"(?P<d2>\d{{1,2}})[./](?P<m2>\d{{1,2}})(?:[./](?P<y2>(?:20)?\d\d))?(?![\d.,:/]|\s*[h€]))", re.I)
DAYS_BEFORE = re.compile(rf"(?<![\d:.])\d{{1,2}}\s*(?:-|–|y|al?)\s*(?=\d{{1,2}}\s*(?:de\s+)?(?:{_MONTH})\b)", re.I)  # el "26-" de "26-27 dic."
_T = r"(?:[01]?\d|2[0-4])(?:[:.][0-5]\d\s*(?:h|[ap]\.?m)?|\s*(?:h|[ap]\.?m))(?:rs|oras)?\b"
_TO = r"\s*(?:-|–|—|\ba\b|\bto\b|\bhasta\b)\s*(?:las?\s+)?"
RANGE = re.compile(rf"(?<![\d.,€])({_T}|\d{{1,2}}){_TO}({_T})(?!\s*€)", re.I)
UNTIL = re.compile(rf"hasta\s+(?:las?\s+)?({_T})", re.I)
TIME = re.compile(rf"(?<![\d.,€])({_T})(?!\s*€)", re.I)
PRICE = re.compile(r"(\d+(?:[.,]\d{1,2})?)\s*€|€\s*(\d+(?:[.,]\d{1,2})?)")


def clock(text):
    h, m, half = re.match(r"(\d{1,2})(?:[:.](\d\d))?\s*([ap](?=\.?m))?", text.strip(), re.I).groups()
    h = int(h) % 12 + 12 * (half.lower() == "p") if half and int(h) <= 12 else int(h) % 24
    return timedelta(hours=h, minutes=int(m or 0))


def to_date(m, today):
    """Fecha de una coincidencia de DATE. Sin año, la más cercana a hoy; si el día de la semana no cuadra, None."""
    day, month = int(m["d"] or m["d2"]), MONTHS.get((m["m"] or "").lower()) or int(m["m2"] or 0)
    year = m["y"] or m["y2"]
    years = [int(year) % 100 + 2000] if year else [today.year - 1, today.year, today.year + 1]
    options = []
    for y in years:
        try:
            options.append(datetime(y, month, day))
        except ValueError:
            pass
    if m["wd"]:
        options = [d for d in options if d.weekday() == DAYS[m["wd"].lower()[:3]]]
    return min(options, key=lambda d: abs(d - today), default=None)


# ---------- fiestas ----------
NOISE = re.compile(r"(?:pr[oó]xim[oa]s? |nuestr[oa]s |todos los |ver )?(?:eventos?|conciertos?|fiestas?|agenda|calendario|programaci[oó]n|"
                   r"entradas?(?: desde.*)?|fecha|hora|lugar|destacado|reservas|tickets?|reservar?|comprar?(?: entradas?)?|m[aá]s info(?:rmaci[oó]n)?|info|leer m[aá]s|saber m[aá]s|"
                   r"info y reservas|hoy|mañana|esta noche|habr[aá] venta\b.*|(?:entradas? |venta )?anticipad[ao]s?\b.*|(?:en )?taquilla\b.*|no se toman reservas.*|"
                   r"agotad[oa]s?|sold out|gratis|precio.*|club|(?:la )?sala.*|madrid|dsd free|tbc|tba|apertura.*|ampliar|descargar|contacto|"
                   r"(?:buy|book|comprar|reserva aqu[ií]|selecciona|navegaci[oó]n|ven a|ver|descubre|ap[uú]ntate|skip|cookies)\b.*)\W*", re.I)
CLOSED = re.compile(r"\bcerrad[oa]\b|\bclosed\b|\baplazad[oa]\b|\bcancelad[oa]\b", re.I)
SOCIAL = re.compile(r"(^|\.)(instagram|facebook|twitter|x|tiktok|whatsapp|youtube|google|spotify)\.com$|^wa\.me$")
MAX_CARD, MAX_TITLE = 800, 140


def squeeze(text):
    return " ".join(text.split())


def clean_title(text):
    text = re.sub(r"^\s*copia de ", "", text, flags=re.I)
    for rx in (DATE, RANGE, UNTIL, TIME):
        text = rx.sub(" ", text)
    text = re.sub(rf"\b{DAY}", " ", text, flags=re.I) if len(text.split()) < 3 else text
    text = re.sub(r"(?:\b(?:de|a las?|las|desde)\s*)+$", "", squeeze(text).strip(" -–—·|,.:"), flags=re.I).strip(" -–—·|,.:")
    twice = re.fullmatch(r"(.+?)(?: \1)+", text)  # "Tickets Tickets"
    return text if len(text) > 3 and not NOISE.fullmatch(twice[1] if twice else text) else ""


def card_title(card, place=""):
    """El encabezado más largo de la tarjeta; si no hay, el enlace sin fecha más largo; si no, el texto suelto más largo."""
    links = [a.get_text(" ") for a in card.find_all("a")]
    for texts in ([h.get_text(" ") for h in card.find_all(re.compile("^h[1-6]$"))],
                  [t for t in links if not DATE.search(t)], [t for t in card.find_all(string=True) if type(t) is NavigableString]):  # sin comentarios del código
        best = max((t for t in map(clean_title, texts) if len(t) <= MAX_TITLE and not is_place(t, place)), key=len, default="")
        if best:
            return best
    return ""


def is_place(title, place):
    """El nombre del propio local ("Café Central Ateneo") no es el de una fiesta."""
    title, place = title.lower(), place.lower()
    return bool(place) and title.startswith(place) and len(title[len(place):].split()) < 2


def dated_texts(soup):
    """(texto, bloque) de cada fecha, también si el día y el mes van en etiquetas separadas."""
    month = re.compile(rf"\s*(?:{_MONTH})\.?\s*", re.I)
    for s in soup.find_all(string=True):
        if DATE.search(s):
            yield str(s), s
        elif month.fullmatch(s):
            for up in list(s.parents)[:4]:
                text = squeeze(up.get_text(" "))
                if len(text) > 30:
                    break
                if DATE.search(text):
                    yield text, s
                    break


def find_events(soup, venue, page, today=None):
    """Fiestas de los próximos días. Alrededor de cada fecha busca su tarjeta: el bloque más grande que habla solo de ella."""
    today = today or datetime.now()
    first, last = today.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1), today + timedelta(days=sources.DAYS_AHEAD)
    hits, inside = [], {}
    for text, s in dated_texts(soup):
        if s.parent.name in ("script", "style", "noscript", "template", "title"):
            continue
        dates = {to_date(m, today) for m in DATE.finditer(text)} - {None}
        if not dates:
            continue
        hits.append((s, dates))
        for up in s.parents:
            seen = inside.setdefault(id(up), [set(), 0])
            seen[0] |= dates
            seen[1] += 1
    out = {}
    for s, dates in hits:
        day = next(iter(dates)) if len(dates) == 1 else None
        if not day or not first <= day <= last or len(s) > MAX_TITLE:
            continue
        card = s.parent
        while card.parent is not None and card.parent.name not in ("body", "html", "[document]"):
            up = card.parent
            if len(inside[id(up)][0]) > 1 or (inside[id(up)][1] > inside[id(card)][1] and card_title(card, venue["name"])):
                break
            if len(up.get_text(" ")) > MAX_CARD * 3 or len(squeeze(up.get_text(" "))) > MAX_CARD:
                break
            card = up
        title = card_title(card, venue["name"])
        if not title or sources.BANNER.match(title) or sources.KIDS.search(title) or CLOSED.search(title):
            continue
        text = DATE.sub(lambda m: " " if to_date(m, today) else m[0],
                        DAYS_BEFORE.sub(" ", squeeze(card.get_text(" "))))  # "21.00" no es una fecha
        start, end = day, None
        span, until = RANGE.search(text), UNTIL.search(text)
        at = None if span else TIME.search(UNTIL.sub(" ", text))
        if span:
            start, end = day + clock(span[1]), day + clock(span[2])
        elif at:
            start = day + clock(at[1])
            if until:
                end = day + clock(until[1])
            elif 5 <= start.hour < 22:
                end = start + timedelta(hours=3)
            else:  # sesión de madrugada sin hora de cierre publicada
                end = day + timedelta(hours=6)
        timed = bool(span or at)
        new_year = (day.month, day.day) == (12, 31)
        if timed and start.hour < 6 and start.date() == day.date() and (new_year or venue.get("night_dates")):
            # la fecha es la de la noche en que empieza, no la del día siguiente
            start, end = start + timedelta(days=1), end + timedelta(days=1)
        if not timed:
            end = day + timedelta(hours=23, minutes=59)
        elif end <= start:
            end += timedelta(days=1)
        price = PRICE.search(text)
        price = sources.parse_price(price[1] or price[2]) if price else None
        links = [urljoin(page, a["href"]) for a in ([card] if card.name == "a" else []) + card.find_all("a") + card.find_parents("a") if a.get("href")]
        url = next((u for u in links if u.startswith("http") and not SOCIAL.search(urlparse(u).hostname or "")), page)
        if venue["cat"] == "bar" and (not timed or len(title) > 80):
            continue  # en webs de bares y restaurantes, casi todo lo demás es publicidad
        if not timed and url == page and not card.find(re.compile("^h[1-6]$")):
            continue  # menús y cabeceras
        event = sources.make_event("web", title, "conciertos" if venue["cat"] == "bar" else venue["cat"], start, end,
                                   venue["name"], venue["lat"], venue["lon"], price or None, f"{price:g} €" if price else None,
                                   url, sources.find_genres(title), timed=timed)
        event["end_guessed"] = bool(timed and not span and not until)
        same = out.get((title.lower(), day))
        if not same or (timed and not same["timed"]):
            out[title.lower(), day] = event
    # Cuatro días o más a las 00:00 es una exposición. Se cuenta por la fecha escrita: la del 31 de diciembre ya se ha pasado al día 1.
    allday = Counter(title for (title, _), e in out.items() if e["timed"] and e["start"].endswith("T00:00"))
    out = {k: e for k, e in out.items() if allday[k[0]] < 4}
    full = {(e["url"], e["start"][:10]) for e in out.values() if e["timed"]}
    linked = {e["start"] for e in out.values() if e["url"] != page}
    return [e for e in out.values() if (e["timed"] or (e["url"], e["start"][:10]) not in full)
            and not (e["url"] == page and e["start"] in linked)]


# ---------- horario semanal ----------
OSM_DAYS = ["Mo", "Tu", "We", "Th", "Fr", "Sa", "Su"]
_DAYS = rf"{DAY}(?:\s*(?:-|–|\ba\b|\bal\b|\bto\b)\s*{DAY})?"
WEEKLY = re.compile(rf"\b(?P<days>todos los d[ií]as|cada d[ií]a|every day|{_DAYS}(?:\s*(?:,|\by\b|&|\band\b)\s*{_DAYS})*)"
                    rf"(?:\s*(?:,|y)\s*(?:v[ií]speras?(?: de)?(?: festivos?)?|festivos?))*[\s:·|,-]*(?:(?:de|desde|from)\s+(?:las\s+)?)?"
                    rf"(?P<a>{_T}){_TO}(?P<b>{_T})", re.I)


def find_hours(text):
    """Horario de noche en formato OpenStreetMap, o None. Los de oficina (que no pasan de medianoche) se ignoran."""
    out = {}
    for m in WEEKLY.finditer(squeeze(text)):
        a, b = clock(m["a"]), clock(m["b"])
        if not (b < a or a < timedelta(hours=4)) or b > timedelta(hours=12):
            continue
        parts = []
        for p in re.finditer(_DAYS, m["days"], re.I):
            parts.append("-".join(OSM_DAYS[DAYS[d.lower()[:3]]] for d in re.findall(DAY, p[0], re.I)))
        fmt = lambda t: f"{t.seconds // 3600:02}:{t.seconds % 3600 // 60:02}"
        out.setdefault(",".join(parts) or "Mo-Su", f"{fmt(a)}-{fmt(b)}")
    text = "; ".join(f"{d} {h}" for d, h in out.items())
    return text if {4, 5} <= {d for days in out for d in day_list(days)} else None  # si falta el fin de semana, está a medias: mejor no usarlo


def day_list(text):
    """"Fr-Su,Tu" -> [4, 5, 6, 1]"""
    days = []
    for part in re.split(r"\s*,\s*", text):
        a, _, b = part.partition("-")
        a, b = OSM_DAYS.index(a), OSM_DAYS.index(b or a)
        days += [(a + k) % 7 for k in range((b - a) % 7 + 1)]
    return days


def night_days(text):
    """"Fr,Sa 00:00-06:00" en una discoteca quiere decir la noche del viernes y la del sábado, no la del jueves.
    Si el horario ya nombra la madrugada del domingo, se deja como está."""
    rules, early = [r.strip() for r in text.split(";")], {}
    for i, rule in enumerate(rules):
        m = re.fullmatch(r"((?:Mo|Tu|We|Th|Fr|Sa|Su)(?:[-, ]+(?:Mo|Tu|We|Th|Fr|Sa|Su))*) (0[0-3]:\d\d-\d\d:\d\d)", rule)
        if m:
            early[i] = day_list(m[1]), m[2]
    named = {d for days, _ in early.values() for d in days}
    if 5 not in named or 6 in named:
        return text
    for i, (days, hours) in early.items():
        rules[i] = ",".join(OSM_DAYS[(d + 1) % 7] for d in days) + " " + hours
    return "; ".join(rules)


# ---------- dominios perdidos ----------
GAMBLING = re.compile(r"casinos? (?:online|en l[ií]nea)|tragaperras|\bslots?\b|apuestas|\bgacor\b|\bjackpot\b|\btogel\b|\bruleta\b", re.I)


def is_hijacked(text):
    """El local perdió su dominio y ahora lo usa una web de juego."""
    return len(GAMBLING.findall(text)) >= 8
