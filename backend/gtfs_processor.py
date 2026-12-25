#!/usr/bin/env python3
"""
Bussie GTFS-RT Processor
Haalt realtime voertuigposities op van gtfs.ovapi.nl,
filtert per stad/operator, en serveert compacte JSON.
"""

import urllib.request
import urllib.error
import gzip as gziplib
import json
import time
import threading
import logging
import os
import shutil
import sys
from collections import defaultdict, OrderedDict
from http.server import HTTPServer, BaseHTTPRequestHandler
from socketserver import ThreadingMixIn

from google.transit import gtfs_realtime_pb2
from trace_db import get_db, store_positions, generate_route_traces, get_all_traces, get_trace_stats, ruim_op
import trace_db as _tdb_module
# _trace_db is één sqlite3-connectie die zowel de pollthread (schrijft elke 20s)
# als alle HTTP-requestthreads (ThreadingMixIn, dus lezen tegelijk) delen.
# De meeste trace_db-functies (store_positions, generate_route_traces,
# get_all_traces, get_trace_stats) vergrendelen zichzelf al met dit lock-object
# — DB_LOCK hier nogmaals gebruiken om zo'n aanroep zou zelfvergrendeling
# opleveren (Lock is niet reentrant). Alleen de plekken die nog geen eigen
# bescherming hadden (ruim_op, de rauwe .execute() in /api/voertuigen/db)
# krijgen 'm hieronder expliciet.
DB_LOCK = _tdb_module._db_lock
from schepen import Scheepvaart
from ns_trein import Treinen
from ov_trein import RegioTreinen

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data")
FEED_URL = "https://gtfs.ovapi.nl/nl/vehiclePositions.pb"
GTFS_ZIP_URL = "https://gtfs.ovapi.nl/nl/gtfs-nl.zip"
USER_AGENT = "bussie.hodc.nl/0.1 (herm@theijssen.nl)"

# Het ovapi-beleid (gtfs.ovapi.nl/README) zegt dat de realtime-feed maximaal
# één keer per minuut ververst. Pollen we vaker, dan krijgen we 429's en
# verliezen we de data helemaal. 65 s geeft ruimte bovenop de minuut.
POLL_INTERVAL = 65
# Bij een 429 even pas op de place houden in plaats van meteen opnieuw te
# vragen — dat maakt de rate limit alleen erger.
RATE_LIMIT_PAUZE = 90

# Gebied → gebiedsfilter (bounding box lat/lon) en vervoerders.
# Een lege operatorlijst betekent: alle vervoerders in de feed.
CITIES = {
    "nederland": {
        "operators": [],
        "bbox": [50.70, 3.30, 53.60, 7.30],
        "center": [5.4, 52.15],
    },
    # Alleen Groningen kijken kan nog via ?stad=groningen
    "groningen": {
        "operators": ["QBUZZ"],
        "bbox": [53.18, 6.50, 53.28, 6.62],
        "center": [6.563, 53.2265],
    },
}
STANDAARD_GEBIED = "nederland"

# Cache voor statische GTFS data: route_id → {short_name, long_name, type}
ROUTE_CACHE = {}  # route_id → {short_name, long_name, route_type}
VERVOERDER_CACHE = {}  # agency_id → naam
STOP_CACHE = {}   # stop_id → {name, lat, lon}
TRIP_CACHE = {}    # trip_id → {route_id, trip_headsign, direction_id}
# Treinritten uit dezelfde GTFS: de NS-feed geeft alleen een treinnummer, en
# dat nummer staat in trips.txt als trip_short_name. Zo krijgt een trein, net
# als een bus, de vorm van zijn eigen rit mee en kan de kaart hem daarlangs
# laten glijden. Welke rit bij een nummer hoort hangt af van de dag.
TREIN_RITTEN = {}  # treinnummer → [(service_id, route_id, direction_id, shape_id, headsign)]
DIENST_DAGEN = {}  # 'JJJJMMDD' → set(service_id) die die dag rijden
TREIN_ROUTE_TYPE = "2"

# Laatst opgehaalde realtime data per stad
REALTIME_CACHE = {}  # city → {v, ts, vehicles: [...]}
REALTIME_LOCK = threading.Lock()

# AIS-scheepvaart (eigen achtergronddraad met een websocket)
SCHEEPVAART = None
# NS-treinposities (eigen achtergronddraad, elke 5s gepolld)
TREINEN = None
# Regionale treinen die de NS niet meldt, geschat uit hun actuele tijden
REGIOTREINEN = None

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("bussie")


# ---------------------------------------------------------------------------
# Statische GTFS laden
# ---------------------------------------------------------------------------

def load_static_gtfs():
    """Download en parse statische GTFS data (routes, stops, trips)."""
    import zipfile
    import csv
    import io

    zip_path = os.path.join(DATA_DIR, "gtfs-nl.zip")

    # Download als bestand nog niet bestaat of ouder is dan 24 uur
    need_download = True
    if os.path.exists(zip_path) and zipfile.is_zipfile(zip_path):
        age = time.time() - os.path.getmtime(zip_path)
        if age < 86400:
            need_download = False
            log.info("Statische GTFS al aanwezig (%.1f uur oud)", age / 3600)

    if need_download:
        log.info("Statische GTFS downloaden van %s", GTFS_ZIP_URL)
        req = urllib.request.Request(GTFS_ZIP_URL, headers={"User-Agent": USER_AGENT})
        # Eerst naar een tijdelijk bestand, en pas omwisselen als het een
        # gave zip is. Wordt de service tijdens de download herstart, of
        # geeft de bron een foutpagina, dan blijft de vorige bundel staan:
        # liever een dag oud dan geen dienstregeling.
        tijdelijk = zip_path + ".tmp"
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                with open(tijdelijk, "wb") as f:
                    shutil.copyfileobj(resp, f, 1 << 20)
            with zipfile.ZipFile(tijdelijk) as proef:
                proef.getinfo("trips.txt")
            os.replace(tijdelijk, zip_path)
            log.info("Statische GTFS opgeslagen: %s (%d KB)", zip_path, os.path.getsize(zip_path) // 1024)
        except Exception as e:
            if not os.path.exists(zip_path):
                raise
            log.warning("Statische GTFS downloaden mislukt (%s) — door met de vorige bundel", e)

    # Parse ZIP
    log.info("Statische GTFS parsen...")
    with zipfile.ZipFile(zip_path, "r") as zf:
        if "agency.txt" in zf.namelist():
            with zf.open("agency.txt") as f:
                for row in csv.DictReader(io.TextIOWrapper(f, encoding="utf-8")):
                    VERVOERDER_CACHE[row.get("agency_id", "")] = row.get("agency_name", "")

        # Routes
        if "routes.txt" in zf.namelist():
            with zf.open("routes.txt") as f:
                reader = csv.DictReader(io.TextIOWrapper(f, encoding="utf-8"))
                for row in reader:
                    route_id = row.get("route_id", "")
                    ROUTE_CACHE[route_id] = {
                        "short_name": row.get("route_short_name", ""),
                        "long_name": row.get("route_long_name", ""),
                        "route_type": row.get("route_type", ""),
                        "agency_id": row.get("agency_id", ""),
                    }
            log.info("  %d routes geladen", len(ROUTE_CACHE))

        # Stops
        if "stops.txt" in zf.namelist():
            with zf.open("stops.txt") as f:
                reader = csv.DictReader(io.TextIOWrapper(f, encoding="utf-8"))
                for row in reader:
                    stop_id = row.get("stop_id", "")
                    lat = row.get("stop_lat", "")
                    lon = row.get("stop_lon", "")
                    try:
                        lat = float(lat) if lat else None
                        lon = float(lon) if lon else None
                    except ValueError:
                        lat = lon = None
                    STOP_CACHE[stop_id] = {
                        "name": row.get("stop_name", ""),
                        "lat": lat,
                        "lon": lon,
                    }
            log.info("  %d stops geladen", len(STOP_CACHE))

        # Trips (alleen route_id mapping — headsign is nuttig). Het shape_id
        # zegt welke vorm deze rit rijdt; daarmee legt de kaart een bus op de
        # route van zijn eigen rit in plaats van op de hoofdvorm van de lijn.
        # Een miljoen ritten delen dertienduizend vormen, dus we hergebruiken
        # de string in plaats van hem een miljoen keer op te slaan.
        if "trips.txt" in zf.namelist():
            shape_ids = {}
            with zf.open("trips.txt") as f:
                reader = csv.DictReader(io.TextIOWrapper(f, encoding="utf-8"))
                for row in reader:
                    trip_id = row.get("trip_id", "")
                    shape_id = row.get("shape_id", "")
                    route_id = row.get("route_id", "")
                    TRIP_CACHE[trip_id] = {
                        "route_id": route_id,
                        "trip_headsign": row.get("trip_headsign", ""),
                        "direction_id": row.get("direction_id", ""),
                        "shape_id": shape_ids.setdefault(shape_id, shape_id),
                    }
                    # Treinen: op nummer te vinden, want dat is alles wat
                    # de NS-positiefeed van een trein vertelt.
                    nummer = (row.get("trip_short_name") or "").strip()
                    if nummer and ROUTE_CACHE.get(route_id, {}).get("route_type") == TREIN_ROUTE_TYPE:
                        TRIP_CACHE[trip_id]["nummer"] = nummer
                        TREIN_RITTEN.setdefault(nummer, []).append((
                            row.get("service_id", ""),
                            route_id,
                            row.get("direction_id", ""),
                            shape_ids.setdefault(shape_id, shape_id),
                            row.get("trip_headsign", ""),
                        ))
            log.info("  %d trips geladen, %d treinnummers", len(TRIP_CACHE), len(TREIN_RITTEN))

        # Welke diensten rijden op welke dag; zonder dit zou een treinnummer
        # op de rit van een andere dag (en soms een andere route) uitkomen.
        if "calendar_dates.txt" in zf.namelist():
            with zf.open("calendar_dates.txt") as f:
                reader = csv.DictReader(io.TextIOWrapper(f, encoding="utf-8"))
                for row in reader:
                    if row.get("exception_type", "") == "1":
                        DIENST_DAGEN.setdefault(row.get("date", ""), set()).add(row.get("service_id", ""))
            log.info("  %d dienstdagen geladen", len(DIENST_DAGEN))

    log.info("Statische GTFS klaar")


_trein_rit_cache = {}  # (treinnummer, dag) → rit of None
_trein_rit_lock = threading.Lock()


def trein_rit(nummer, nu=None):
    """De rit van een treinnummer vandaag: (route_id, richting, shape_id,
    bestemming), of None als de GTFS hem niet kent.

    Een nummer rijdt doorgaans maar één rit per dag, maar niet elke dag
    dezelfde: in het weekend kan hetzelfde nummer een andere route hebben.
    Een nachttrein na middernacht hoort nog bij de dienst van gisteren.
    """
    nummer = str(nummer)
    ritten = TREIN_RITTEN.get(nummer)
    if not ritten:
        return None
    nu = nu or time.time()
    dag = time.strftime("%Y%m%d", time.localtime(nu))
    sleutel = (nummer, dag)
    with _trein_rit_lock:
        if sleutel in _trein_rit_cache:
            return _trein_rit_cache[sleutel]

    gekozen = None
    for d in (dag, time.strftime("%Y%m%d", time.localtime(nu - 86400))):
        actief = DIENST_DAGEN.get(d)
        if not actief:
            continue
        kandidaten = [r for r in ritten if r[0] in actief]
        if kandidaten:
            gekozen = kandidaten[0]
            break
    if gekozen is None and len(ritten) == 1:
        gekozen = ritten[0]

    uit = None
    if gekozen:
        _, route_id, richting, shape_id, bestemming = gekozen
        uit = {
            "rid": route_id,
            "richting": int(richting) if richting.isdigit() else 0,
            "sid": shape_id,
            "bestemming": bestemming,
        }
    with _trein_rit_lock:
        if len(_trein_rit_cache) > 20000:
            _trein_rit_cache.clear()
        _trein_rit_cache[sleutel] = uit
    return uit


def trein_vervoerder(trein):
    """Wie deze trein rijdt en onder welk lijnnummer, voor zover bekend."""
    route = ROUTE_CACHE.get(trein.get("rid")) or {}
    naam = VERVOERDER_CACHE.get(route.get("agency_id", ""), "")
    if not naam and trein.get("soort") in ("intercity", "sprinter"):
        naam = "NS"
    return {"vervoerder": naam, "lijn": route.get("short_name", "")}


def build_gtfs_ids(city):
    """Bouw gtfs-ids mapping: lijnnummer → [route_ids] voor een stad."""
    city_cfg = CITIES.get(city)
    if not city_cfg:
        return {}

    # Groepeer route_ids per short_name (lijnnummer)
    lines = defaultdict(list)
    for route_id, info in ROUTE_CACHE.items():
        short_name = info.get("short_name", "")
        if not short_name:
            continue
        # Filter op operator via trip_id prefix in route_id
        # route_ids in deze feed zijn numeriek, we moeten via trips filteren
        lines[short_name].append(route_id)

    # Voor Groningen: filter op QBUZZ trips
    # QBUZZ trip_ids hebben format: QBUZZ:gXXX:YYYY in entity.id
    # We kunnen filteren door te kijken welke route_ids voorkomen in QBUZZ vehicles
    # Voor nu: return alles, frontend filtert
    return dict(lines)


# ---------------------------------------------------------------------------
# Realtime polling
# ---------------------------------------------------------------------------

def filter_vehicles(feed, city):
    """Filter feed entities voor een specifieke stad."""
    cfg = CITIES.get(city)
    if not cfg or not feed:
        return []

    operators = set(cfg["operators"])  # leeg = geen filter
    bbox = cfg["bbox"]  # [min_lat, min_lon, max_lat, max_lon]
    min_lat, min_lon, max_lat, max_lon = bbox

    vehicles = []
    for entity in feed.entity:
        if not entity.HasField("vehicle"):
            continue

        v = entity.vehicle

        # Operator filter via entity.id format: "2026-07-26:QBUZZ:g510:7033"
        parts = entity.id.split(":")
        if len(parts) < 2:
            continue
        operator = parts[1]
        if operators and operator not in operators:
            continue

        # Bounding box filter
        if not v.HasField("position"):
            continue
        lat = v.position.latitude
        lon = v.position.longitude
        if lat < min_lat or lat > max_lat or lon < min_lon or lon > max_lon:
            continue

        # Bouw compact vehicle object
        route_id = v.trip.route_id if v.HasField("trip") else ""
        trip_id = str(v.trip.trip_id) if v.HasField("trip") else ""

        # Lijnnummer via route cache
        route_info = ROUTE_CACHE.get(route_id, {})
        line_number = route_info.get("short_name", "")

        # Eindbestemming via trip cache
        trip_info = TRIP_CACHE.get(trip_id, {})
        headsign = trip_info.get("trip_headsign", "")

        # Status: 0=at stop, 1=in transit, 2=approaching
        # GTFS-RT: 0=INCOMING_AT, 1=STOPPED_AT, 2=IN_TRANSITION_TO
        current_status = v.current_status if v.HasField("current_status") else 0

        # Bearing (richting in graden, 0=noord, 90=oost, etc.)
        bearing = None
        if v.HasField("position") and v.position.HasField("bearing"):
            bearing = round(v.position.bearing, 1)

        # Snelheid in m/s
        speed = None
        if v.HasField("position") and v.position.HasField("speed"):
            speed = round(v.position.speed, 1)

        vehicle = {
            "id": entity.id,
            "rid": route_id,
            "tid": trip_id,
            "sid": trip_info.get("shape_id", ""),
            "lijn": line_number,
            "lat": round(lat, 5),
            "lon": round(lon, 5),
            "t": v.timestamp if v.HasField("timestamp") else int(time.time()),
            "st": int(current_status),
            "stop": v.stop_id if v.HasField("stop_id") else None,
            "lbl": v.vehicle.label if v.HasField("vehicle") and v.vehicle.HasField("label") else "",
            "bestemming": headsign,
            "richting": v.trip.direction_id if v.HasField("trip") and v.trip.HasField("direction_id") else None,
            "bearing": bearing,
            "snelheid": speed,
        }
        vehicles.append(vehicle)

    return vehicles


def gevraagd_gebied(qs):
    """Het kaartgebied uit ?bbox=min_lat,min_lon,max_lat,max_lon, of None.

    None betekent: alles. Dat is ook wat een oude frontend zonder bbox krijgt,
    en wat een volledig uitgezoomde kaart vraagt. Een kapotte of onmogelijke
    bbox behandelen we hetzelfde, in plaats van een lege kaart te sturen.
    """
    ruw = (qs.get("bbox") or [""])[0]
    if not ruw:
        return None
    try:
        min_lat, min_lon, max_lat, max_lon = (float(x) for x in ruw.split(","))
    except ValueError:
        return None
    if not (-90 <= min_lat < max_lat <= 90 and -180 <= min_lon < max_lon <= 180):
        return None
    return (min_lat, min_lon, max_lat, max_lon)


def binnen_gebied(gebied, item):
    """Ligt dit voertuig, schip of deze trein in het gevraagde gebied?"""
    if gebied is None:
        return True
    lat, lon = item.get("lat"), item.get("lon")
    if lat is None or lon is None:
        return False
    return gebied[0] <= lat <= gebied[2] and gebied[1] <= lon <= gebied[3]


_last_etag = None
_last_modified = None

def fetch_realtime():
    """Haal realtime vehiclePositions.pb op en parse. Met caching headers."""
    global _last_etag, _last_modified, _rate_limited_until
    try:
        headers = {
            "User-Agent": USER_AGENT,
            # Het ovapi-beleid vraagt expliciet om gzip: de feed is ~225 KB
            # ruw en ~30 KB gecomprimeerd. Dat scheelt bandbreedte én het
            # houdt ons ruimer onder hun rate limit.
            "Accept-Encoding": "gzip",
        }
        # Stuur If-None-Match / If-Modified-Since mee om 304's te krijgen
        if _last_etag:
            headers["If-None-Match"] = _last_etag
        if _last_modified:
            headers["If-Modified-Since"] = _last_modified

        req = urllib.request.Request(FEED_URL, headers=headers)
        with urllib.request.urlopen(req, timeout=30) as resp:
            # Sla caching headers op
            _last_etag = resp.headers.get("ETag", _last_etag)
            _last_modified = resp.headers.get("Last-Modified", _last_modified)
            data = resp.read()
            if resp.headers.get("Content-Encoding", "") == "gzip":
                data = gziplib.decompress(data)
        log.debug("Realtime feed: %d bytes (etag=%s)", len(data), _last_etag)

        feed = gtfs_realtime_pb2.FeedMessage()
        feed.ParseFromString(data)
        return feed
    except urllib.error.HTTPError as e:
        if e.code == 304:
            log.debug("Realtime feed niet gewijzigd (304)")
            return None  # Geen nieuwe data — behoud cache
        if e.code == 429:
            # Ons eigen tempo was de oorzaak: we pollden vaker dan de feed
            # ververst. Niet meteen opnieuw vragen, maar de pas eruit
            # houden. De pauze gebeurt in de poll-lus, niet hier: deze
            # functie wordt ook tijdens het opstarten aangeroepen en dan
            # zou de hele server pas 90 seconden later gaan luisteren.
            _rate_limited_until = time.time() + RATE_LIMIT_PAUZE
            log.warning("Rate limit bereikt (429) — pas %ds pauze",
                        RATE_LIMIT_PAUZE)
            return None
        log.warning("Realtime fetch HTTP %d: %s", e.code, e.reason)
        return None
    except Exception as e:
        log.warning("Realtime fetch failed: %s", e)
        return None


# Trace database + feed timestamp voor data_ts
_trace_db = None
_last_feed_ts = 0
_laatste_opruiming = 0
# Tot wanneer we vanwege een 429 niet mogen vragen.
_rate_limited_until = 0
# Wanneer was de laatste pollronde? De watchdog kijkt hiernaar.
_laatste_ronde_ts = 0
# De draadende poll-lus, zodat de watchdog hem kan herstarten.
_poll_thread = None

def poll_loop():
    """Continu realtime data ophalen, elke POLL_INTERVAL seconden.
    Slaat posities op in SQLite voor route-reconstructie."""
    global _trace_db, _last_feed_ts
    log.info("Realtime poll loop gestart (interval: %ds)", POLL_INTERVAL)
    _trace_db = get_db()
    rondes = 0
    # Even wachten: main() heeft net de eerste fetch gedaan. Twee requests
    # vlak na elkaar is precies wat een 429 veroorzaakt.
    time.sleep(POLL_INTERVAL)
    while True:
        rondes += 1
        # Elke ronde in een eigen try: een exception mag de thread nooit
        # stilletjes doden. Op 23 nov 2026 gebeurde precies dat — een
        # KeyError in de logregel sloopte de lus en de kaart draaide
        # dagenlang op een bevroren snapshot zonder dat iemand het merkte.
        try:
            poll_ronde(rondes)
        except Exception:
            log.exception("Pollronde mislukt — lus gaat verder")
        # Het eigen tempo waarmee de kaart ververst wordt. De feed zelf
        # ververst maximaal per minuut (zie POLL_INTERVAL).
        # Na een 429 wachten we langer: de pas eruit houden maakt de
        # rate limit alleen erger.
        wachttijd = POLL_INTERVAL
        if _rate_limited_until > time.time():
            wachttijd = max(wachttijd, _rate_limited_until - time.time())
        time.sleep(wachttijd)


def watchdog_loop():
    """Kijk elke minuut of de poll-lus nog loopt; zo niet, herstart hem.

    De lus heeft een try/except per ronde, maar als de thread om een
    andere reden weg is (vastgelopen, of een bug buiten de lus), blijft de
    kaart stil bevroren. Deze watchdog vangt dat op.
    """
    log.info("Watchdog gestart")
    while True:
        time.sleep(60)
        global _laatste_ronde_ts
        ouder = time.time() - _laatste_ronde_ts
        # Meer dan drie intervallen zonder ronde: de lus is dood.
        if _laatste_ronde_ts and ouder > POLL_INTERVAL * 3:
            log.error("Poll-lus al %.0f s stil — herstart hem", ouder)
            herstart_poll_lus()
        elif not _laatste_ronde_ts and ouder > 300:
            # Nog geen enkele ronde geweest (bv. rate limit): niet paniek.
            log.warning("Nog geen pollronde geweest — wacht nog even af")


def herstart_poll_lus():
    """Start de poll-lus opnieuw in een nieuwe thread."""
    global _poll_thread
    try:
        t = threading.Thread(target=poll_loop, daemon=True)
        t.start()
        _poll_thread = t
        log.info("Poll-lus herstart")
    except Exception as e:
        log.error("Herstarten poll-lus mislukt: %s", e)


def poll_ronde(rondes):
    """Eén ronde: ophalen, filteren, in de cache zetten en wegschrijven."""
    global _last_feed_ts, _laatste_opruiming
    # Komt er van een eerdere 429, dan wachten we tot de pauze voorbij is.
    if _rate_limited_until > time.time():
        return
    feed = fetch_realtime()
    if feed:
        _last_feed_ts = feed.header.timestamp
        with REALTIME_LOCK:
            all_vehicles = []
            # Alle gebieden bijwerken, niet alleen het standaardgebied: de
            # cache wordt door /api/voertuigen?stad=... per gebied opgehaald.
            for city in CITIES:
                vehicles = filter_vehicles(feed, city)
                REALTIME_CACHE[city] = {
                    "v": 1,
                    "ts": int(time.time()),
                    "voertuigen": vehicles,
                }
                if city == STANDAARD_GEBIED:
                    all_vehicles.extend(vehicles)
            log.info("Realtime update: %s",
                     ", ".join(
                         f"{c}={len(REALTIME_CACHE.get(c, {}).get('voertuigen', []))}"
                         for c in CITIES))

        # Sla posities op in trace database
        if _trace_db and all_vehicles:
            try:
                # store_positions vergrendelt zelf al (_db_lock in
                # trace_db.py) — hier nog eens DB_LOCK pakken zou met hetzelfde
                # (niet-reentrant) lock-object onherroepelijk vastlopen.
                stored = store_positions(_trace_db, all_vehicles)
                if stored > 0:
                    log.debug("  %d posities opgeslagen in trace db", stored)
            except Exception as e:
                # Een SQLite-hik (bv. gelijktijdige /api/traces/regenerate)
                # mag deze thread niet fataal worden.
                log.warning("Wegschrijven posities mislukt: %s", e)

    # Ook zonder verse data telt de ronde als 'de lus doet haar werk':
    # bij een 429 is de lus immers gezond, alleen het antwoord ontbreekt.
    global _laatste_ronde_ts
    _laatste_ronde_ts = time.time()

    # Eén keer per uur de oude posities opruimen. Ná het ophalen, zodat het
    # opruimen (dat tientallen seconden duurt) de verse data niet vertraagt.
    if time.time() - _laatste_opruiming > 3600:
        _laatste_opruiming = time.time()
        try:
            with DB_LOCK:
                ruim_op(_trace_db)
        except Exception as e:
            log.warning("Opruimen mislukt: %s", e)


# ---------------------------------------------------------------------------
# HTTP Server
# ---------------------------------------------------------------------------

# Statische bestanden die net gevraagd zijn, blijven even klaarliggen — in de
# vorm waarin ze de deur uitgaan, dus gezipt als de browser dat aankan. Dat
# scheelt vooral bij de lijnenbundel: die inpakken kost een halve seconde en
# elke eerste bezoeker vroeg erom. Tegels passen er ook in, maar er zijn er
# honderdduizenden, dus het geheel zit aan een budget vast en het minst
# recent gevraagde valt er als eerste uit.
_CACHE_BUDGET = 64 * 1024 * 1024
_cache = OrderedDict()          # (pad, gezipt) → ((mtime_ns, grootte), body)
_cache_bytes = 0
_cache_lock = threading.Lock()
_bouw_lock = threading.Lock()   # voor het eenmalig bouwen van lijnen.bin


def _bestand_cache(path, st, gezipt):
    """De bytes van dit bestand zoals ze verstuurd worden, uit de cache of vers."""
    global _cache_bytes
    sleutel = (path, gezipt)
    stempel = (st.st_mtime_ns, st.st_size)

    with _cache_lock:
        gevonden = _cache.get(sleutel)
        if gevonden and gevonden[0] == stempel:
            _cache.move_to_end(sleutel)
            return gevonden[1]

    with open(path, "rb") as f:
        body = f.read()
    if gezipt:
        body = gziplib.compress(body, 6)

    with _cache_lock:
        oud = _cache.pop(sleutel, None)
        if oud:
            _cache_bytes -= len(oud[1])
        _cache[sleutel] = (stempel, body)
        _cache_bytes += len(body)
        while _cache_bytes > _CACHE_BUDGET and len(_cache) > 1:
            _, weg = _cache.popitem(last=False)
            _cache_bytes -= len(weg[1])

    return body


def _lijnen_bin_pad():
    """Pad naar lijnen.bin; bouw hem als hij ontbreekt of achterloopt."""
    json_pad = os.path.join(DATA_DIR, "lijnen.json")
    bin_pad = os.path.join(DATA_DIR, "lijnen.bin")
    if not os.path.exists(json_pad):
        return bin_pad if os.path.exists(bin_pad) else None

    vers = (os.path.exists(bin_pad)
            and os.path.getmtime(bin_pad) >= os.path.getmtime(json_pad))
    if not vers:
        with _bouw_lock:
            # Twee gelijktijdige eerste bezoekers moeten niet allebei bouwen.
            vers = (os.path.exists(bin_pad)
                    and os.path.getmtime(bin_pad) >= os.path.getmtime(json_pad))
            if not vers:
                from lijn_routes import schrijf_binair
                log.info("lijnen.bin bouwen uit lijnen.json...")
                schrijf_binair(json_pad, bin_pad)
    return bin_pad


class BussieHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        # Stiller dan default
        pass

    def send_error(self, code, message=None, explain=None):
        # Een fout mag nooit blijven plakken. BaseHTTPRequestHandler zet geen
        # cache-headers op een foutpagina, en zonder die headers mogen
        # Cloudflare en de browser zelf een bewaartermijn verzinnen. Een 404
        # van één seconde — tijdens een herstart, of voordat lijnen.bin
        # gegenereerd was — blijft dan uren hangen bij wie hem net ving.
        self._fout = True
        super().send_error(code, message, explain)

    def end_headers(self):
        if getattr(self, "_fout", False):
            self.send_header("Cache-Control", "no-store")
            self._fout = False
        super().end_headers()

    def _send_json(self, data, status=200, cache="public, max-age=30"):
        body = json.dumps(data).encode("utf-8")

        # De voertuigenlijst is rauw meer dan een megabyte en gaat naar elke
        # bezoeker opnieuw over de uplink — Cloudflare cachet hem niet, want
        # hij verandert elke twintig seconden. Gezipt blijft er een achtste
        # van over, en dat is precies het stuk waar het bootscherm op wacht.
        gezipt = False
        if len(body) > 1024 and self._wil_gzip():
            body = gziplib.compress(body, 6)
            gezipt = True

        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", cache)
        if gezipt:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _wil_gzip(self):
        return "gzip" in self.headers.get("Accept-Encoding", "")

    def _send_file(self, path, content_type, cache="public, max-age=600", gzip_ok=True):
        try:
            st = os.stat(path)
        except OSError:
            self.send_error(404)
            return

        # Kaartdata is coördinaten; die comprimeren met een factor 4. Voor de
        # lijnenbundel is dat een halve seconde rekenwerk, en die zou anders
        # bij élk eerste bezoek opnieuw gemaakt worden — dus bewaren we het
        # resultaat tot het bestand zelf verandert.
        gezipt = gzip_ok and self._wil_gzip() and st.st_size > 1024

        # Uit tijdstempel en lengte, niet uit de inhoud: 5 MB hashen per
        # verzoek zou het middel erger maken dan de kwaal. De codering hoort
        # erbij, anders krijgt wie het gezipte antwoord bewaarde een 304 op
        # zijn vraag om het ongezipte.
        etag = '"%x-%x%s"' % (st.st_mtime_ns, st.st_size, "-gz" if gezipt else "")
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache)
            if gezipt:
                self.send_header("Vary", "Accept-Encoding")
            self.end_headers()
            return

        body = _bestand_cache(path, st, gezipt)

        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", cache)
        self.send_header("ETag", etag)
        if gezipt:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]

        # API endpoints
        if path == "/api/voertuigen":
            # Support /api/voertuigen?stad=groningen
            from urllib.parse import urlparse, parse_qs
            qs = parse_qs(urlparse(self.path).query)
            city = qs.get("stad", [STANDAARD_GEBIED])[0]
            if city not in CITIES:
                city = STANDAARD_GEBIED
            with REALTIME_LOCK:
                data = REALTIME_CACHE.get(city, {"v": 1, "ts": 0, "voertuigen": []})
            self._send_json(data)
            return

        if path == "/api/schepen":
            if SCHEEPVAART is None:
                self._send_json({"v": 1, "schepen": [], "uit": True}, cache="no-store")
                return
            # Landelijk varen er zo'n zesduizend; een kaart van één stad ziet
            # er een paar tientallen. Alleen die gaan over de lijn.
            from urllib.parse import urlparse, parse_qs
            gebied = gevraagd_gebied(parse_qs(urlparse(self.path).query))
            alle = SCHEEPVAART.momentopname()
            self._send_json({
                "v": 1,
                "ts": int(time.time()),
                "totaal": len(alle),
                "schepen": [s for s in alle if binnen_gebied(gebied, s)],
            }, cache="public, max-age=10")
            return

        if path == "/api/schepen/status":
            self._send_json(SCHEEPVAART.status() if SCHEEPVAART else {"uit": True},
                            cache="no-store")
            return

        if path == "/api/treinen":
            if TREINEN is None and REGIOTREINEN is None:
                self._send_json({"v": 1, "treinen": [], "uit": True}, cache="no-store")
                return
            from urllib.parse import urlparse, parse_qs
            gebied = gevraagd_gebied(parse_qs(urlparse(self.path).query))
            alle, poll_tijd = TREINEN.momentopname() if TREINEN else ([], time.time())
            # Wat de NS zelf meldt gaat voor; de rest vullen we aan
            if REGIOTREINEN:
                alle = alle + REGIOTREINEN.momentopname(behalve=[t["nummer"] for t in alle])
            # Elke trein krijgt de rit uit de dienstregeling mee (route,
            # richting en vorm), zodat de kaart hem over zijn eigen route
            # kan laten glijden in plaats van over het dichtstbijzijnde spoor.
            uit = []
            for t in alle:
                if not binnen_gebied(gebied, t):
                    continue
                if not t.get("geschat"):
                    t = {**t, **(trein_rit(t["nummer"]) or {})}
                uit.append({**t, **trein_vervoerder(t)})
            self._send_json({
                "v": 1,
                "ts": int(time.time()),
                "poll_tijd": int(poll_tijd),
                "totaal": len(alle),
                "treinen": uit,
            }, cache="public, max-age=3")
            return

        if path == "/api/treinen/status":
            stand = TREINEN.status() if TREINEN else {"uit": True}
            if REGIOTREINEN:
                stand["regio"] = REGIOTREINEN.status()
            self._send_json(stand,
                            cache="no-store")
            return

        if path == "/api/treinen/rit":
            # Herkomst en bestemming van één rit. De positiefeed geeft die
            # niet, dus dit is een aparte navraag bij de NS — alleen op
            # verzoek, en achter een cache in ns_trein.py.
            from urllib.parse import urlparse, parse_qs
            qs = parse_qs(urlparse(self.path).query)
            nummer = (qs.get("nummer") or [""])[0]
            if not TREINEN or not nummer.isdigit():
                self._send_json({"uit": True}, cache="no-store")
                return
            self._send_json(TREINEN.rit(nummer) or {"onbekend": True},
                            cache="public, max-age=300")
            return

        if path == "/api/stations":
            self._send_json({
                "v": 1,
                "stations": TREINEN.stationslijst() if TREINEN else [],
            }, cache="public, max-age=3600")
            return

        if path == "/api/steden":
            steden = []
            for city, cfg in CITIES.items():
                steden.append({
                    "id": city,
                    "naam": city.capitalize(),
                    "center": cfg["center"],
                })
            self._send_json({"steden": steden}, cache="public, max-age=3600")
            return

        if path.startswith("/api/gtfs-ids/"):
            city = path.split("/")[-1]
            ids = build_gtfs_ids(city)
            self._send_json(ids, cache="public, max-age=3600")
            return

        if path == "/api/lijnen":
            # Alle lijnnummers voor een stad met route info
            from urllib.parse import urlparse, parse_qs
            qs = parse_qs(urlparse(self.path).query)
            city = qs.get("stad", [STANDAARD_GEBIED])[0]
            if city not in CITIES:
                city = STANDAARD_GEBIED
            with REALTIME_LOCK:
                data = REALTIME_CACHE.get(city, {})
            vehicles = data.get("voertuigen", [])
            lijnen = {}
            for v in vehicles:
                lijn = v.get("lijn", "")
                if lijn and lijn not in lijnen:
                    lijnen[lijn] = {
                        "lijn": lijn,
                        "bestemming": v.get("bestemming", ""),
                        "richting": v.get("richting"),
                    }
            self._send_json({"lijnen": list(lijnen.values())}, cache="public, max-age=30")
            return

        if path == "/api/traces":
            # Alle gegenereerde route traces
            # (get_all_traces vergrendelt zelf al via _db_lock)
            import trace_db as tdb
            if tdb._trace_db:
                traces = get_all_traces(tdb._trace_db)
                self._send_json(traces, cache="public, max-age=60")
            else:
                self._send_json({}, cache="public, max-age=60")
            return

        if path == "/api/traces/stats":
            # Database statistieken
            # (get_trace_stats vergrendelt zelf al via _db_lock)
            import trace_db as tdb
            if tdb._trace_db:
                stats = get_trace_stats(tdb._trace_db)
                self._send_json(stats, cache="public, max-age=30")
            else:
                self._send_json({"error": "trace db niet actief"})
            return

        if path == "/api/traces/regenerate":
            # Handmatig route traces regenereren
            # (generate_route_traces vergrendelt zelf al via _db_lock)
            import trace_db as tdb
            if tdb._trace_db:
                count = generate_route_traces(tdb._trace_db)
                self._send_json({"generated": count})
            else:
                self._send_json({"error": "trace db niet actief"})
            return

        if path == "/api/voertuigen/db":
            # Eigen datalaag: serveer latest_vehicles uit SQLite
            # Onafhankelijk van de in-memory cache — blijft werken na restart
            from urllib.parse import urlparse, parse_qs
            qs = parse_qs(urlparse(self.path).query)
            city = qs.get("stad", [STANDAARD_GEBIED])[0]
            if city not in CITIES:
                city = STANDAARD_GEBIED
            history = qs.get("history", ["0"])[0] == "2"
            gebied = gevraagd_gebied(qs)
            totaal = 0
            import trace_db as tdb
            if tdb._trace_db:
                # data_ts = feed timestamp (verandert alleen als gtfs.ovapi nieuwe data stuurt)
                # Importeer _last_feed_ts uit de module globals
                import sys
                this_mod = sys.modules.get('__main__')
                data_ts = getattr(this_mod, '_last_feed_ts', 0)

                try:
                    with DB_LOCK:
                        cutoff = int(time.time()) - 300
                        cursor = tdb._trace_db.execute("""
                            SELECT vehicle_id, trip_id, route_id, lijn, richting, bestemming,
                                   lat, lon, status, bearing, speed, lbl, timestamp
                            FROM latest_vehicles
                            WHERE lijn IS NOT NULL AND lijn != ''
                              AND timestamp >= ?
                            ORDER BY lijn
                        """, (cutoff,))
                        # Het shape_id staat niet in de trace-db maar komt uit
                        # de tripcache: die is altijd zo vers als de dienst-
                        # regeling, ook voor rijen die er al even in staan.
                        vehicles = [{
                            "id": r[0], "tid": r[1], "rid": r[2], "lijn": r[3],
                            "richting": r[4], "bestemming": r[5],
                            "lat": r[6], "lon": r[7], "st": r[8],
                            "bearing": r[9], "snelheid": r[10], "lbl": r[11], "t": r[12],
                            "sid": TRIP_CACHE.get(r[1], {}).get("shape_id", ""),
                        } for r in cursor.fetchall()]
                        # Filteren in Python in plaats van in de query: het zijn
                        # er een paar duizend en de query blijft zo eenvoudig.
                        # Het landelijke totaal gaat mee voor de statusregel.
                        totaal = len(vehicles)
                        vehicles = [v for v in vehicles if binnen_gebied(gebied, v)]

                        if history:
                            # Haal voor elk voertuig ook de 1-na-laatste positie op.
                            # MATERIALIZED dwingt SQLite om eerst op stored_at te
                            # filteren (via idx_stored_at) en pas daarna de
                            # window-functie te draaien — zonder die hint plant
                            # de query planner het andersom en scant hij alsnog
                            # de hele (honderden MB's grote) tabel.
                            prev = {}
                            cursor2 = tdb._trace_db.execute("""
                                WITH recent AS MATERIALIZED (
                                    SELECT vehicle_id, lat, lon, timestamp, stored_at
                                    FROM vehicle_positions
                                    WHERE stored_at >= ?
                                )
                                SELECT vehicle_id, lat, lon, timestamp
                                FROM (
                                    SELECT vehicle_id, lat, lon, timestamp,
                                           ROW_NUMBER() OVER (PARTITION BY vehicle_id ORDER BY stored_at DESC) as rn
                                    FROM recent
                                )
                                WHERE rn = 2
                            """, (cutoff,))
                            in_beeld = {v["id"] for v in vehicles}
                            for row in cursor2:
                                if row[0] in in_beeld:
                                    prev[row[0]] = {"lat": row[1], "lon": row[2], "t": row[3]}
                except Exception as e:
                    log.warning("Lezen uit trace db mislukt: %s", e)
                    vehicles = []
                    prev = {}

                if history:
                    self._send_json({
                        "v": 2,
                        "ts": int(time.time()),
                        "data_ts": data_ts,
                        "totaal": totaal,
                        "voertuigen": vehicles,
                        "historie": prev,
                    }, cache="public, max-age=30")
                else:
                    self._send_json({
                        "v": 1,
                        "ts": int(time.time()),
                        "data_ts": data_ts,
                        "totaal": totaal,
                        "voertuigen": vehicles,
                    }, cache="public, max-age=30")
            else:
                self._send_json({"error": "trace db niet actief"})
            return

        # Statische bestanden
        if path == "/" or path == "/index.html":
            # Niet cachen: de pagina bevat de complete UI en stijlen, dus een
            # gecachete versie laat wijzigingen tot 10 minuten wegvallen.
            self._send_file(
                os.path.join(os.path.dirname(__file__), "..", "frontend", "index.html"),
                "text/html; charset=utf-8",
                cache="no-cache, must-revalidate",
            )
            return

        if path == "/favicon.svg":
            self._send_file(
                os.path.join(os.path.dirname(__file__), "..", "frontend", "favicon.svg"),
                "image/svg+xml",
            )
            return

        if path == "/og-image.png":
            self._send_file(
                os.path.join(os.path.dirname(__file__), "..", "frontend", "og-image.png"),
                "image/png",
            )
            return

        if path.endswith(".js"):
            if ".." in path:
                self.send_error(400)
                return
            self._send_file(
                os.path.join(os.path.dirname(__file__), "..", "frontend", path.lstrip("/")),
                "application/javascript; charset=utf-8",
                cache="no-cache, must-revalidate",
            )
            return

        if path.endswith(".css"):
            if ".." in path:
                self.send_error(400)
                return
            self._send_file(
                os.path.join(os.path.dirname(__file__), "..", "frontend", path.lstrip("/")),
                "text/css; charset=utf-8",
                cache="no-cache, must-revalidate",
            )
            return

        if path == "/data/groningen.json":
            map_path = os.path.join(DATA_DIR, "groningen.json")
            if os.path.exists(map_path):
                self._send_file(map_path, "application/json")
            else:
                self.send_error(404, "Kaartdata nog niet gegenereerd")
            return

        if path.startswith("/data/tegels/"):
            # Tegels zijn onveranderlijk zolang de generator niet opnieuw
            # draait, dus die mogen lang in de browsercache blijven.
            rel = path[len("/data/tegels/"):]
            if ".." in rel or rel.startswith("/"):
                self.send_error(400)
                return
            tegel_pad = os.path.join(DATA_DIR, "tegels", rel)
            if rel.endswith(".json") or rel.endswith(".lbl"):
                # De index wijst naar de rest en verandert bij elke herbouw
                self._send_file(tegel_pad, "application/json",
                                cache="no-cache, must-revalidate")
            else:
                # Tegels dragen een bouwstempel in de URL, dus die mogen blijven
                self._send_file(tegel_pad, "application/octet-stream",
                                cache="public, max-age=604800, immutable")
            return

        if path == "/data/steden.json":
            self._send_file(os.path.join(DATA_DIR, "steden.json"), "application/json",
                            cache="public, max-age=3600")
            return

        if path == "/data/lijnen.json":
            lijn_path = os.path.join(DATA_DIR, "lijnen.json")
            if os.path.exists(lijn_path):
                self._send_file(lijn_path, "application/json")
            else:
                self.send_error(404, "Lijnroutes nog niet gegenereerd — draai backend/lijn_routes.py")
            return

        if path == "/data/lijnen.bin":
            # Wat de frontend ophaalt: dezelfde lijnen, maar binair — een
            # derde van de bytes en geen 20 MB tekst om te ontleden.
            bin_path = _lijnen_bin_pad()
            if bin_path:
                self._send_file(bin_path, "application/octet-stream")
            else:
                self.send_error(404, "Lijnroutes nog niet gegenereerd — draai backend/lijn_routes.py")
            return

        self.send_error(404)


class ThreadedHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    port = int(os.environ.get("BUSSIE_PORT", "8900"))

    # Statische GTFS laden
    try:
        load_static_gtfs()
    except Exception as e:
        log.error("Statische GTFS laden mislukt: %s", e)
        log.info("Door zonder statische data — lijnnummers worden beperkt")

    # Eerste realtime fetch
    log.info("Eerste realtime data ophalen...")
    feed = fetch_realtime()
    if feed:
        for city in CITIES:
            vehicles = filter_vehicles(feed, city)
            with REALTIME_LOCK:
                REALTIME_CACHE[city] = {
                    "v": 1,
                    "ts": int(time.time()),
                    "voertuigen": vehicles,
                }
            log.info("Stad %s: %d voertuigen gevonden", city, len(vehicles))

    # Start poll loop in achtergrond. De lus wacht eerst zijn eigen
    # interval af: main() heeft net al een fetch gedaan en twee requests
    # vlak na elkaar is precies wat een 429 veroorzaakt.
    global _poll_thread
    _poll_thread = threading.Thread(target=poll_loop, daemon=True)
    _poll_thread.start()

    # Watchdog: als de poll-lus stilvalt, wordt hij herstart.
    watchdog_thread = threading.Thread(target=watchdog_loop, daemon=True)
    watchdog_thread.start()

    # Scheepvaart via AIS; zonder sleutel blijft dit gewoon uit
    global SCHEEPVAART
    try:
        vaart = Scheepvaart()
        if vaart.start():
            SCHEEPVAART = vaart
    except Exception as e:
        log.warning("Scheepvaart niet gestart: %s", e)

    # Treinen via de NS Virtual Train API; zonder sleutel blijft dit uit
    global TREINEN
    try:
        treinen = Treinen()
        if treinen.start():
            TREINEN = treinen
    except Exception as e:
        log.warning("Treinen niet gestart: %s", e)

    # Regionale treinen die niet in de NS-feed zitten, zoals Arriva in het
    # noorden: geschat uit hun actuele tijden bij OVapi.
    global REGIOTREINEN
    try:
        regio = RegioTreinen(TRIP_CACHE, ROUTE_CACHE, STOP_CACHE,
                             os.path.join(DATA_DIR, "lijnen.json"), USER_AGENT)
        regio.start()
        REGIOTREINEN = regio
    except Exception as e:
        log.warning("Regionale treinen niet gestart: %s", e)

    # Start HTTP server
    server = ThreadedHTTPServer(("0.0.0.0", port), BussieHandler)
    log.info("Bussie backend draait op http://localhost:%d", port)
    log.info("API: /api/voertuigen?stad=groningen")
    server.serve_forever()


if __name__ == "__main__":
    main()