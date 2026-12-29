"""Horarios de los búhos y bocas de metro de Madrid capital, reducidos a lo que usa «Volver a casa».
Uso: python transporte.py salida.json [emt.zip]. Sin zip, lo descarga. Datos: EMT Madrid y CRTM (licencia: citar «Powered by CRTM»).
Si falta algo importante falla sin escribir, y se queda el último archivo bueno."""
import csv
import io
import json
import os
import re
import sys
import zipfile
from collections import defaultdict
from datetime import date

import requests

EMT = "https://www.arcgis.com/sharing/rest/content/items/868df0e58fca47e79b942902dffd7da0/data"
METRO = "https://services5.arcgis.com/UxADft6QPcvFyDU1/arcgis/rest/services/M4_Red/FeatureServer/{}/query"
ESPECIALES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "noches.json")
MIN_LINEAS, MIN_BOCAS = 28, 200  # lo normal, en diciembre de 2026: 32 líneas y unas 600 bocas


def minutos(hora):
    """Minutos desde las 0:00, sin segundos: el autobús puede pasar en cualquier momento de ese minuto. Las 27:56 son las 3:56 de esa noche."""
    h, m, _ = hora.split(":")
    return int(h) * 60 + int(m)


def buhos(z):
    filas = lambda nombre: csv.DictReader(io.TextIOWrapper(z.open(nombre), "utf-8-sig"))
    lineas = {r["route_id"]: r["route_short_name"] for r in filas("routes.txt") if r["route_short_name"].startswith("N")}
    viajes = {t["trip_id"]: t for t in filas("trips.txt") if t["route_id"] in lineas}
    pasos = defaultdict(list)
    lector = csv.reader(io.TextIOWrapper(z.open("stop_times.txt"), "utf-8-sig"))
    col = {n: i for i, n in enumerate(next(lector))}
    viaje, hora, parada, orden = (col[n] for n in ("trip_id", "departure_time", "stop_id", "stop_sequence"))
    for r in lector:
        if r[viaje] in viajes:
            pasos[r[viaje]].append((int(r[orden]), r[parada], minutos(r[hora])))
    sitio = {s["stop_id"]: (s["stop_name"], round(float(s["stop_lat"]), 5), round(float(s["stop_lon"]), 5)) for s in filas("stops.txt")}
    numero, paradas, grupos = {}, [], {}
    for i, p in sorted(pasos.items()):
        p.sort()
        for _, s, _ in p:
            if s not in numero:
                numero[s] = len(paradas)
                paradas.append(sitio[s])
        t, recorrido, sale = viajes[i], tuple(numero[s] for _, s, _ in p), p[0][2]
        g = grupos.setdefault((lineas[t["route_id"]], t["direction_id"], recorrido), {"n": lineas[t["route_id"]], "a": t["trip_headsign"], "p": recorrido, "t": [], "s": {}})
        tarda = [m - sale for _, _, m in p]
        if tarda not in g["t"]:
            g["t"].append(tarda)
        g["s"].setdefault(t["service_id"], []).append((sale, g["t"].index(tarda)))
    for g in grupos.values():
        for salidas in g["s"].values():
            salidas.sort()
    return paradas, [grupos[k] for k in sorted(grupos)]


def calendario(z):
    """Servicio nocturno de cada día de la semana y festivos. En el cartel de la EMT, los festivos van como el domingo y las vísperas como el sábado."""
    filas = lambda nombre: csv.DictReader(io.TextIOWrapper(z.open(nombre), "utf-8-sig"))
    dias = "monday tuesday wednesday thursday friday saturday sunday".split()
    servicios = {r["service_id"]: r for r in filas("calendar.txt")}
    semana = [next(s for s in ("LJ", "VV", "SA", "FE") if servicios[s][d] == "1") for d in dias]
    iso = lambda f: f"{f[:4]}-{f[4:6]}-{f[6:]}"
    festivos = sorted(iso(r["date"]) for r in filas("calendar_dates.txt") if r["service_id"] == "FE" and r["exception_type"] == "1")
    return semana, festivos, iso(min(r["end_date"] for r in servicios.values()))


def bocas():
    def capa(n, campos, **mas):
        r = requests.get(METRO.format(n), params={"f": "json", "where": "CODIGOMUNICIPIO='079'", "outFields": campos, "outSR": 4326, "resultRecordCount": 2000, **mas}, timeout=40)
        r.raise_for_status()
        return r.json()["features"]
    nombres = {f["attributes"]["CODIGOESTACION"]: f["attributes"]["DENOMINACION"] for f in capa(0, "CODIGOESTACION,DENOMINACION", returnGeometry="false")}
    # Unas pocas bocas cierran antes o no dicen su horario: no se cuenta con ellas.
    return sorted({(titulo(nombres[a["CODIGOESTACION"]]), round(f["geometry"]["y"], 5), round(f["geometry"]["x"], 5), minutos(a["HORAAPERTURA"] + ":00"), minutos(a["HORACIERRE"] + ":00"))
                   for f in capa(1, "CODIGOESTACION,HORAAPERTURA,HORACIERRE") for a in [f["attributes"]]
                   if a["HORAAPERTURA"] == "06:00" and a["HORACIERRE"] == "01:30" and a["CODIGOESTACION"] in nombres})


def titulo(nombre):
    menores = {"de", "del", "la", "las", "los", "el", "y"}
    limpio = " ".join(x if i and x in menores else re.sub(r"(^|[-´])(\w)", lambda m: m[1] + m[2].upper(), x) for i, x in enumerate(nombre.lower().split()))
    return re.sub(r"\bXii\b|\bt(?=\d)", lambda m: m[0].upper(), limpio)


def reducir(z, metro, especiales, hoy):
    paradas, lineas = buhos(z)
    semana, festivos, hasta = calendario(z)
    distintas = len({g["n"] for g in lineas})
    if distintas < MIN_LINEAS or len(metro) < MIN_BOCAS or hasta <= hoy or not festivos or festivos[-1] < hoy:
        raise ValueError(f"Datos incompletos: {distintas} líneas, {len(metro)} bocas, hasta {hasta}, {len(festivos)} festivos")
    return {"v": 1, "fuente": "Powered by CRTM, http://www.crtm.es/", "hecho": hoy, "hasta": hasta, "paradas": paradas, "lineas": lineas, "semana": semana, "festivos": festivos,
            "metro": metro, "especiales": [e for e in especiales if e.get("hasta", e["noche"]) >= hoy]}


def main(salida, zip_emt=None):
    if zip_emt:
        with open(zip_emt, "rb") as f:
            datos = f.read()
    else:
        r = requests.get(EMT, timeout=120)
        r.raise_for_status()
        datos = r.content
    with open(ESPECIALES, encoding="utf8") as f:
        especiales = json.load(f)
    t = reducir(zipfile.ZipFile(io.BytesIO(datos)), bocas(), especiales, date.today().isoformat())
    with open(salida + ".tmp", "w", encoding="utf8") as f:
        json.dump(t, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(salida + ".tmp", salida)
    print(len({g["n"] for g in t["lineas"]}), "líneas,", len(t["paradas"]), "paradas,", len(t["metro"]), "bocas,", os.path.getsize(salida) // 1024, "KB")


if __name__ == "__main__":
    main(*sys.argv[1:3])
