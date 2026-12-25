#!/usr/bin/env python3
"""
Bussie Regionale treinen
De NS-positiefeed kent niet elke regionale trein: de Arriva-treinen rond
Groningen en Leeuwarden staan er bijvoorbeeld niet in. OVapi heeft voor die
ritten wel de actuele tijden per station (trainUpdates.pb). Daaruit schatten
we waar zo'n trein nu is: hoe ver hij is tussen het vorige en het volgende
station, langs de vorm van zijn eigen rit.

Het is dus een schatting en geen GPS; elke trein draagt daarom
"geschat": true, zodat de kaart dat kan laten zien.
"""

import gzip
import json
import logging
import math
import os
import threading
import time
import urllib.error
import urllib.request

log = logging.getLogger("regiotreinen")

FEED_URL = "https://gtfs.ovapi.nl/nl/trainUpdates.pb"
# De feed ververst eens per minuut en vaker vragen geeft 429's (de limiet
# geldt per bestand, dus de bussen hebben hier geen last van). Tussendoor
# rekenen we zelf door, en het bestand is gezipt bijna 2 MB: om de twee
# minuten is genoeg.
INTERVAL = 120
RATE_LIMIT_PAUZE = 180
# Kijkt er niemand, dan halen we ook niets op: de feed is niet klein
RUST_NA = 300
# Tijden ouder dan dit zeggen niets meer over waar een trein nu is
MAX_LEEFTIJD = 15 * 60

# Vervoerders (agency_id) die we aanvullen als de NS ze niet meldt
VERVOERDERS = {"ARR", "BN", "RRREIS", "RNET"}

# Zo lang voor vertrek en na aankomst staat een trein op zijn eindstation
VOOR_VERTREK = 180
NA_AANKOMST = 60
# Deel van de reistijd tussen twee stations dat opgaat aan optrekken, en
# evenveel aan afremmen
OPTREKKEN = 0.15
# Verder (m) van de route ligt een station niet; dan klopt de vorm niet
MAX_NAAST_ROUTE = 600

R = 6378137
RAD = math.pi / 180


def rijprofiel(f):
    """
    Deel van de tijd (0..1) naar (deel van de afstand, snelheid als
    veelvoud van het gemiddelde): optrekken, doorrijden, afremmen.
    """
    f = max(0.0, min(1.0, f))
    a = OPTREKKEN
    top = 1 / (1 - a)
    if f < a:
        return top * f * f / (2 * a), top * f / a
    if f > 1 - a:
        rest = 1 - f
        return 1 - top * rest * rest / (2 * a), top * rest / a
    return top * (f - a / 2), top


class Vorm:
    """De route van een rit, in meters, met afstanden erlangs."""

    def __init__(self, pts):
        self.pts = pts
        self.cum = [0.0]
        for (ax, ay), (bx, by) in zip(pts, pts[1:]):
            self.cum.append(self.cum[-1] + math.hypot(bx - ax, by - ay))

    def afstand(self, x, y, vanaf=0.0):
        """
        Afstand langs de route van een station, niet eerder dan `vanaf`.
        Waar een trein kopmaakt komt de route twee keer langs hetzelfde
        station; dan telt de eerste keer.
        """
        beste, uit = MAX_NAAST_ROUTE, None
        for i in range(len(self.pts) - 1):
            if self.cum[i + 1] < vanaf:
                continue
            ax, ay = self.pts[i]
            dx, dy = self.pts[i + 1][0] - ax, self.pts[i + 1][1] - ay
            len2 = dx * dx + dy * dy
            if not len2:
                continue
            t = max(0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / len2))
            d = self.cum[i] + t * math.sqrt(len2)
            if d < vanaf:
                continue
            naast = math.hypot(x - ax - t * dx, y - ay - t * dy)
            # Een latere passage moet echt dichterbij zijn om te winnen
            if uit is None and naast < beste or uit is not None and (
                    naast < beste - (40 if d - uit > 1500 else 0)):
                beste, uit = naast, d
        return uit

    def punt(self, d):
        """(x, y, dx, dy) op afstand d."""
        laag, hoog = 0, len(self.cum) - 2
        while laag < hoog:
            mid = (laag + hoog + 1) // 2
            if self.cum[mid] <= d:
                laag = mid
            else:
                hoog = mid - 1
        ax, ay = self.pts[laag]
        bx, by = self.pts[laag + 1]
        lengte = self.cum[laag + 1] - self.cum[laag]
        t = max(0.0, min(1.0, (d - self.cum[laag]) / lengte)) if lengte else 0.0
        return ax + t * (bx - ax), ay + t * (by - ay), bx - ax, by - ay


def schat(stops, nu):
    """
    Waar is een trein met deze stops [(d, aankomst, vertrek, naam, vertraging)]?
    Geeft (d, snelheid in m/s, index van het volgende station) of None als hij
    nu niet rijdt.
    """
    if len(stops) < 2:
        return None
    if nu < stops[0][2] - VOOR_VERTREK or nu > stops[-1][1] + NA_AANKOMST:
        return None
    if nu <= stops[0][2]:
        return stops[0][0], 0.0, 1
    for i in range(1, len(stops)):
        d0, vertrek = stops[i - 1][0], stops[i - 1][2]
        d1, aankomst = stops[i][0], stops[i][1]
        if nu < aankomst:
            duur = max(1.0, aankomst - vertrek)
            deel, factor = rijprofiel((nu - vertrek) / duur)
            return d0 + (d1 - d0) * deel, (d1 - d0) / duur * factor, i
        if nu <= stops[i][2]:
            return d1, 0.0, min(i + 1, len(stops) - 1)
    return stops[-1][0], 0.0, len(stops) - 1


class RegioTreinen:
    """
    Houdt de actuele tijden van regionale treinen bij en rekent op verzoek
    uit waar ze zijn. `ritten`, `routes` en `haltes` zijn de tabellen die de
    backend al uit de statische GTFS heeft gehaald.
    """

    def __init__(self, ritten, routes, haltes, lijnen_pad, user_agent):
        self.ritten = ritten
        self.routes = routes
        self.haltes = haltes
        self.lijnen_pad = lijnen_pad
        self.user_agent = user_agent
        self.vormen = {}
        self.center = None
        self.lopend = {}             # treinnummer → rit met stops
        self.slot = threading.Lock()
        self.opgehaald = 0
        self.fouten = 0
        self._etag = None
        self._gevraagd = 0
        self._wakker = threading.Event()

    # -- vormen ------------------------------------------------------------

    def _laad_vormen(self):
        nodig = {r["shape_id"] for r in self.ritten.values()
                 if r.get("nummer")
                 and self.routes.get(r["route_id"], {}).get("agency_id") in VERVOERDERS}
        with open(self.lijnen_pad, encoding="utf-8") as f:
            data = json.load(f)
        self.center = data["center"]
        self.vormen = {r["sid"]: Vorm(r["pts"]) for r in data["lijnen"]
                       if r.get("sid") in nodig and len(r["pts"]) > 1}
        log.info("%d treinvormen geladen", len(self.vormen))

    def _meters(self, lat, lon):
        c = self.center
        return ((lon - c["lon"]) * RAD * R * math.cos(c["lat"] * RAD),
                -(lat - c["lat"]) * RAD * R)

    def _latlon(self, x, y):
        c = self.center
        return (c["lat"] - y / (RAD * R),
                c["lon"] + x / (RAD * R * math.cos(c["lat"] * RAD)))

    # -- ophalen -----------------------------------------------------------

    def _ophalen(self):
        from google.transit import gtfs_realtime_pb2
        headers = {"User-Agent": self.user_agent, "Accept-Encoding": "gzip"}
        if self._etag:
            headers["If-None-Match"] = self._etag
        req = urllib.request.Request(FEED_URL, headers=headers)
        with urllib.request.urlopen(req, timeout=30) as resp:
            ruw = resp.read()
            if resp.headers.get("Content-Encoding", "") == "gzip":
                ruw = gzip.decompress(ruw)
            etag = resp.headers.get("ETag")
        feed = gtfs_realtime_pb2.FeedMessage()
        feed.ParseFromString(ruw)
        lopend = self._verwerk(feed, time.time())
        with self.slot:
            self.lopend = lopend
            self.opgehaald = time.time()
        self._etag = etag

    def _verwerk(self, feed, nu):
        """Uit de feed de ritten die nu (bijna) rijden, met hun stops."""
        uit = {}
        for entity in feed.entity:
            if not entity.HasField("trip_update"):
                continue
            tu = entity.trip_update
            rit = self.ritten.get(tu.trip.trip_id)
            if not rit or not rit.get("nummer"):
                continue
            if self.routes.get(rit["route_id"], {}).get("agency_id") not in VERVOERDERS:
                continue
            if tu.trip.schedule_relationship == 3:       # vervallen
                continue
            vorm = self.vormen.get(rit["shape_id"])
            if not vorm:
                continue

            ruwe = []
            for st in tu.stop_time_update:
                aan = st.arrival.time if st.HasField("arrival") else 0
                ver = st.departure.time if st.HasField("departure") else 0
                # Overgeslagen stations hebben geen tijd (of status 1)
                if st.schedule_relationship == 1 or not (aan or ver):
                    continue
                vertraging = (st.departure if ver else st.arrival).delay
                ruwe.append((st.stop_id, aan or ver, ver or aan, vertraging))
            # Ritten van straks of allang voorbij: niet verder uitrekenen
            if (len(ruwe) < 2 or nu < ruwe[0][2] - VOOR_VERTREK - MAX_LEEFTIJD
                    or nu > ruwe[-1][1] + NA_AANKOMST):
                continue

            stops, d, tijd = [], 0.0, 0
            for stop_id, aan, ver, vertraging in ruwe:
                h = self.haltes.get(stop_id)
                if not h or h.get("lat") is None:
                    continue
                gevonden = vorm.afstand(*self._meters(h["lat"], h["lon"]), vanaf=d)
                if gevonden is None:
                    continue
                d = gevonden
                aan = max(aan, tijd)
                ver = tijd = max(ver, aan)
                stops.append((d, aan, ver, h.get("name", ""), vertraging))
            if len(stops) >= 2:
                uit[rit["nummer"]] = {"rit": rit, "vorm": vorm, "stops": stops}
        return uit

    # -- naar buiten -------------------------------------------------------

    def momentopname(self, behalve=(), nu=None):
        """De treinen die nu rijden, zonder de nummers in `behalve`."""
        self._gevraagd = time.time()
        self._wakker.set()
        nu = nu or time.time()
        with self.slot:
            lopend, opgehaald = self.lopend, self.opgehaald
        if nu - opgehaald > MAX_LEEFTIJD:
            return []
        behalve = {str(n) for n in behalve}
        uit = []
        for nummer, info in lopend.items():
            if nummer in behalve or not nummer.isdigit():
                continue
            stand = schat(info["stops"], nu)
            if not stand:
                continue
            d, v, volgende = stand
            x, y, dx, dy = info["vorm"].punt(d)
            lat, lon = self._latlon(x, y)
            rit = info["rit"]
            richting = rit["direction_id"]
            _, _, _, naam, vertraging = info["stops"][volgende]
            uit.append({
                "nummer": int(nummer),
                "rit": nummer,
                "soort": "arr",
                "lat": round(lat, 5),
                "lon": round(lon, 5),
                # Wereld-y loopt naar het zuiden; koers is kompas
                "koers": round(math.degrees(math.atan2(dx, -dy)) % 360, 1),
                "snelheid": round(v * 3.6, 1),
                "nauw": None,
                "bron": "OVAPI",
                "geschat": True,
                "volgende": naam,
                "vertraging": vertraging,
                "t": int(nu),
                "gezien": int(nu),
                "rid": rit["route_id"],
                "richting": int(richting) if richting.isdigit() else 0,
                "sid": rit["shape_id"],
                "bestemming": rit["trip_headsign"],
            })
        return uit

    def status(self):
        with self.slot:
            return {"ritten": len(self.lopend), "laatste_ophaal": int(self.opgehaald),
                    "fouten": self.fouten, "vormen": len(self.vormen)}

    # -- lus ---------------------------------------------------------------

    def _lus(self):
        while True:
            try:
                self._laad_vormen()
                break
            except Exception as e:
                log.warning("Treinvormen laden mislukt (%s), over 5 min opnieuw", e)
                time.sleep(300)
        while True:
            if time.time() - self._gevraagd > RUST_NA:
                self._wakker.clear()
                self._wakker.wait()
            wacht = INTERVAL
            try:
                self._ophalen()
            except urllib.error.HTTPError as e:
                if e.code == 304:
                    with self.slot:
                        # Ongewijzigde tijden zijn nog steeds de actuele
                        self.opgehaald = time.time()
                else:
                    self.fouten += 1
                    wacht = RATE_LIMIT_PAUZE
                    log.warning("Treintijden ophalen: HTTP %d, %ds pauze", e.code, wacht)
            except Exception as e:
                self.fouten += 1
                log.warning("Treintijden ophalen mislukt: %s", e)
            time.sleep(wacht)

    def start(self):
        threading.Thread(target=self._lus, daemon=True, name="regiotreinen").start()
        log.info("Regionale treinen gestart")
