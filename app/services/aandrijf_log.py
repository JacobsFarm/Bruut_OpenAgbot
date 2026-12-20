"""
Aandrijflog: wat er elke tik van de regellus (50 Hz) gevraagd, berekend en naar
de VESC's gestuurd wordt, en wat die terugmelden. Bedoeld om te zien wat er mis
of goed gaat met de aandrijving: trillen, een wiel dat niet loskomt, pendelen
rond min_erpm, een weigering, de dodemansknop.

Elke regel heeft ook de RTK-positie, zodat je van een met de hand gereden rit
achteraf kunt zien waar hij reed (bv. om een veldgrens in te tekenen).

Drie manieren om erbij te komen:
  * Live: de laatste regels en gebeurtenissen (GET /api/aandrijflog).
  * Opname: alles naar data/logs/aandrijving_<datum>_<tijd>.csv tot je stopt
    (of na MAX_OPNAME_S). Start / stop via de webinterface.
  * Terugkijken: de laatste BUFFER_S seconden staan altijd in het geheugen en
    kun je achteraf nog opslaan, ook als je geen opname had lopen.

De regellus roept regel() aan; dat moet snel blijven. Het wegschrijven gebeurt
hier ook, maar gebufferd: een flush per seconde.
"""

import csv
import os
import re
import threading
import time
from collections import deque
from datetime import datetime

KOLOMMEN = [
    "Tijd", "T_s", "Bron",
    # Wat er gevraagd is (drive()) en wat de regellus ervan maakt
    "Doel_kmh", "Doel_hoek_deg", "Gerampt_kmh", "Min_kmh", "Factor_L", "Factor_R",
    # eRPM: berekend uit de snelheid, na de grenzen echt verstuurd, en gemeten
    "ERPM_Berekend_L", "ERPM_Berekend_R", "ERPM_Verstuurd_L", "ERPM_Verstuurd_R",
    "ERPM_Gemeten_L", "ERPM_Gemeten_R",
    # Terug van de VESC's
    "Motorstroom_L_A", "Motorstroom_R_A", "Duty_L", "Duty_R",
    "Accu_V", "Accustroom_A", "Temp_FET_L_C", "Temp_FET_R_C",
    # Van de BatteryLabs-accu zelf (leeg als die niets stuurt); Accustroom_A hierboven
    # is alleen de aandrijving, Accu_stroom_pak_A alles wat uit de accu komt
    "Accu_online", "Accu_pct", "Accu_stroom_pak_A", "Accu_temp_C", "Accu_toestand", "Accu_max_ontladen_A",
    # Verbruik: vermogen van het pak, wat niet naar de wielen gaat, opgeteld sinds de app draait, resttijd
    "Pak_W", "Overig_W", "Pak_verbruikt_Wh", "Resttijd_min",
    # Accubewaking: 1 = vrij, lager = maximale snelheid teruggezet (zie batterylabs_can.BatteryGuard)
    "Accu_factor",
    "Online_L", "Online_R", "Leeftijd_L_ms", "Leeftijd_R_ms",
    "Foutcode_L", "Foutcode_R", "CAN_TX_fouten",
    # Stuur: de gevraagde hoek per voorwiel (Ackermann), en waarom het stuur niet werkt
    "Stuur_L_deg", "Stuur_R_deg", "Stuurfout",
    # RTK/GNSS. Lat/Lon is het regelpunt van de robot, Antenne_Lat/Lon de master-antenne
    # zelf. Leeg zonder fix; de ontvanger meet op 25 Hz, dus elke positie staat er twee keer.
    "Fix_Soort", "Lat", "Lon", "Antenne_Lat", "Antenne_Lon", "Heading_deg", "Heading_Bron",
    "GPS_kmh", "HDOP", "Sats", "Correctie_Leeftijd_s", "Pos_Leeftijd_s", "Hoogte_Grond_m",
    # Waarom hij niet (of anders) rijdt
    "Aandrijffout", "Geofence", "Dodemansknop", "Gebeurtenis",
]

BESTAND = re.compile(r"^aandrijving_[0-9_]+(_terug)?\.csv$")

# Een oudere positie dan dit is geen positie meer (ontvanger of USB weg).
MAX_POSITIE_LEEFTIJD_S = 1.0


def gnss_velden(pos):
    """
    De GNSS-kolommen uit GpsSystem.get_current_position(). Lat/lon als tekst met
    9 decimalen: de getallen in de log worden op 3 decimalen afgerond, en dat
    zou voor een positie 100 m zijn.
    """
    leeftijd = pos.get("positie_leeftijd_s")
    vers = bool(pos.get("fix")) and leeftijd is not None and leeftijd <= MAX_POSITIE_LEEFTIJD_S
    d = {"Fix_Soort": pos.get("fix_soort") if vers else "geen", "Pos_Leeftijd_s": leeftijd}
    if not vers:
        return d
    for kolom, sleutel in (("Lat", "lat"), ("Lon", "lon"),
                           ("Antenne_Lat", "antenne_lat"), ("Antenne_Lon", "antenne_lon")):
        d[kolom] = f"{pos[sleutel]:.9f}"
    if pos.get("heading_geldig"):
        d["Heading_deg"] = pos.get("heading")
        d["Heading_Bron"] = pos.get("heading_bron")
    d["GPS_kmh"] = pos.get("speed_kmh")
    d["HDOP"] = pos.get("hdop")
    d["Sats"] = pos.get("sats")
    d["Correctie_Leeftijd_s"] = pos.get("correctie_leeftijd_s")
    d["Hoogte_Grond_m"] = pos.get("hoogte_grond_m")
    return d


class AandrijfLog:
    BUFFER_S = 60          # zoveel seconden altijd in het geheugen
    MAX_OPNAME_S = 3600    # een vergeten opname stopt na een uur
    LIVE_REGELS = 50       # zoveel regels geeft de live-weergave terug

    def __init__(self, rate_hz=50, log_dir=os.path.join("data", "logs")):
        self.log_dir = log_dir
        os.makedirs(self.log_dir, exist_ok=True)
        self._lock = threading.Lock()
        self._buffer = deque(maxlen=int(self.BUFFER_S * rate_hz))
        self._gebeurtenissen = deque(maxlen=200)
        self._wachtend = []            # gebeurtenissen voor de volgende regel
        self._t0 = time.monotonic()

        self._bestand = None
        self._schrijver = None
        self._opname_naam = None
        self._opname_start = None
        self._opname_regels = 0
        self._laatste_flush = 0.0

    # ------------------------------------------------------------------
    # Vanuit de regellus
    # ------------------------------------------------------------------
    def gebeurtenis(self, tekst):
        """Iets dat gebeurt (weigering, dodemansknop, fout): in de lijst en in de volgende regel."""
        nu = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        with self._lock:
            self._gebeurtenissen.append({"tijd": nu, "tekst": tekst})
            self._wachtend.append(tekst)

    def regel(self, waarden):
        """Eén tik van de regellus. 'waarden' gebruikt de namen uit KOLOMMEN."""
        nu = time.monotonic()
        waarden["Tijd"] = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        waarden["T_s"] = round(nu - self._t0, 3)
        with self._lock:
            if self._wachtend:
                waarden["Gebeurtenis"] = " | ".join(self._wachtend)
                self._wachtend = []
            rij = [_cel(waarden.get(k)) for k in KOLOMMEN]
            self._buffer.append(rij)
            if self._schrijver is None:
                return
            try:
                self._schrijver.writerow(rij)
                self._opname_regels += 1
                if nu - self._laatste_flush >= 1.0:
                    self._laatste_flush = nu
                    self._bestand.flush()
            except OSError as e:
                self._sluit(f"opname gestopt: schrijven mislukt ({e})")
                return
            if nu - self._opname_start >= self.MAX_OPNAME_S:
                self._sluit(f"opname gestopt na {self.MAX_OPNAME_S // 60} minuten")

    # ------------------------------------------------------------------
    # Vanuit de API
    # ------------------------------------------------------------------
    def start(self):
        with self._lock:
            if self._schrijver is not None:
                return self._opname_naam
            naam = f"aandrijving_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
            self._bestand = open(os.path.join(self.log_dir, naam), "w", newline="", encoding="utf-8")
            self._schrijver = csv.writer(self._bestand)
            self._schrijver.writerow(KOLOMMEN)
            self._opname_naam = naam
            self._opname_start = time.monotonic()
            self._opname_regels = 0
        self.gebeurtenis(f"opname gestart: {naam}")
        return naam

    def stop(self):
        with self._lock:
            return self._sluit("opname gestopt")

    def _sluit(self, reden):
        """Onder de lock aanroepen."""
        naam = self._opname_naam
        if self._bestand is not None:
            try:
                self._bestand.close()
            except OSError:
                pass
        self._bestand = self._schrijver = None
        self._opname_naam = self._opname_start = None
        if naam:
            tijd = datetime.now().strftime("%H:%M:%S.%f")[:-3]
            self._gebeurtenissen.append({"tijd": tijd, "tekst": f"{reden}: {naam}"})
        return naam

    def bewaar_terug(self):
        """De laatste BUFFER_S seconden naar een bestand, ook zonder opname."""
        with self._lock:
            rijen = list(self._buffer)
        if not rijen:
            return None
        naam = f"aandrijving_{datetime.now().strftime('%Y%m%d_%H%M%S')}_terug.csv"
        with open(os.path.join(self.log_dir, naam), "w", newline="", encoding="utf-8") as f:
            schrijver = csv.writer(f)
            schrijver.writerow(KOLOMMEN)
            schrijver.writerows(rijen)
        self.gebeurtenis(f"laatste {len(rijen) / 50:.0f} s opgeslagen: {naam}")
        return naam

    def status(self, regels=LIVE_REGELS, stap=5):
        """
        Voor de webinterface: de opname, de gebeurtenissen en de laatste regels.
        'stap' dunt uit (elke 5e regel = 10 per seconde), anders is de tabel
        niet te lezen; in de csv staat alles.
        """
        with self._lock:
            buffer = list(self._buffer)
            gebeurtenissen = list(self._gebeurtenissen)[::-1]
            opname = None if self._opname_naam is None else {
                "naam": self._opname_naam,
                "duur_s": round(time.monotonic() - self._opname_start, 1),
                "regels": self._opname_regels,
            }
        stap = max(1, int(stap))
        laatste = buffer[::-1][::stap][:max(1, int(regels))]
        return {
            "kolommen": KOLOMMEN,
            "regels": laatste,                 # nieuwste eerst
            "gebeurtenissen": gebeurtenissen,  # nieuwste eerst
            "opname": opname,
            "buffer_s": round(len(buffer) / 50, 1),
            "bestanden": self.bestanden(),
        }

    def bestanden(self):
        uit = []
        try:
            namen = os.listdir(self.log_dir)
        except OSError:
            return uit
        for naam in namen:
            if not BESTAND.match(naam):
                continue
            pad = os.path.join(self.log_dir, naam)
            try:
                st = os.stat(pad)
            except OSError:
                continue
            uit.append({
                "naam": naam,
                "kb": round(st.st_size / 1024, 1),
                "tijd": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
            })
        uit.sort(key=lambda b: b["naam"], reverse=True)
        return uit

    def pad(self, naam):
        """Volledig pad van een logbestand, of None (alleen onze eigen bestanden)."""
        if not BESTAND.match(naam or ""):
            return None
        pad = os.path.join(self.log_dir, naam)
        return pad if os.path.isfile(pad) else None

    def verwijder(self, naam):
        pad = self.pad(naam)
        if pad is None or naam == self._opname_naam:
            return False
        os.remove(pad)
        return True

    def close(self):
        with self._lock:
            self._sluit("opname gestopt bij afsluiten")


def _cel(waarde):
    if waarde is None:
        return ""
    if isinstance(waarde, bool):
        return 1 if waarde else 0
    if isinstance(waarde, float):
        return round(waarde, 3)
    return waarde
