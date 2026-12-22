"""
MissieVolger: rijdt een veldmissie (formaat openagbot.veldmissie, gemaakt in
openagbot-fieldsim) als EEN doorlopend pad in plaats van van punt naar punt.

Een missie is een lijst segmenten in rijvolgorde: 'rondje' (kopakker), 'baan'
(recht), 'bocht' en 'overgang' (Dubins-bogen), en bij een boerderijmissie
'transport' en 'doorgang'. Elk segment heeft zijn eigen snelheid en zegt of
het werktuig omlaag hoort.

  - Voortgang = de projectie van de robot op het pad, alleen vooruit en
    gezocht in een venster rond de vorige plek. Een rondje dat vlak langs een
    eerder rondje loopt kan daardoor niet verspringen.
  - Rechte banen stuurt de LijnRegelaar (Stanley met integrator, net als de
    AB-banen). Bochten, rondjes en overgangen volgt hij met vooruitsturing op
    de kromming van het pad plus Stanley op de raaklijn, net als de
    kopakkerbochten van de AB-missie ("pad_regelaar": "pad"), of met pure
    pursuit op een punt 'lookahead' meter verder LANGS HET PAD
    ("pure_pursuit").
  - Snelheid per segment, en op tijd afremmen voor een langzamer segment.
  - Een doorgang met 'bevestigen' (oversteek over een weg): stoppen aan het
    begin en wachten op vrijgave.
  - Segmenten met "richting": "achteruit" (planner met 'heel veld, overlap
    mag': hoek insteken en terugsteken, K-bocht in een punt) rijdt hij
    achteruit. Voor elke wissel van rijrichting remt hij af tot stilstand op
    het keerpunt; pas als hij stilstaat gaat het volgende segment in.
  - De voortgang staat in data/missie_voortgang.json, zodat een missie na een
    stop (accu, storing, geofence) hervat kan worden.

De geofence van de missie gaat bij de start naar de GeofenceBewaker en geldt
tot de missie stopt; de kaart (data/kaart.json) geldt daarnaast altijd.

Missies staan in data/missies/<naam>.json.
"""
import os
import re
import json
import math
import time
import threading
from bisect import bisect_right

from app.services.gnss_navigatie import LijnOppakker, norm180, pad_krommingen
from app.services.geofence import Frame
from app.services.rijlus import RijLus

MISSIE_FORMAT = "openagbot.veldmissie"
MISSIES_DIR = os.path.join("data", "missies")
VOORTGANG_FILE = os.path.join("data", "missie_voortgang.json")
NAAM_RE = re.compile(r"^[A-Za-z0-9_\-]{1,60}$")


def controleer_naam(naam):
    if not NAAM_RE.match(naam or ""):
        raise ValueError("naam van een missie: alleen letters, cijfers, - en _ (max 60 tekens)")
    return naam


def controleer_missie(data):
    """Controleert een missiebestand. Gooit ValueError met een leesbare reden."""
    if not isinstance(data, dict) or data.get("format") != MISSIE_FORMAT:
        raise ValueError(f"geen missiebestand (verwacht \"format\": \"{MISSIE_FORMAT}\")")
    segmenten = data.get("segmenten")
    if not isinstance(segmenten, list) or not segmenten:
        raise ValueError("de missie heeft geen segmenten")
    for i, sg in enumerate(segmenten):
        punten = sg.get("punten") if isinstance(sg, dict) else None
        if not isinstance(punten, list) or len(punten) < 2:
            raise ValueError(f"segment {i}: minstens 2 punten nodig")
        for p in punten:
            try:
                lat, lon = float(p[0]), float(p[1])
            except (TypeError, ValueError, IndexError):
                raise ValueError(f"segment {i}: punt {p!r} is geen [lat, lon]")
            if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0) or (lat == 0.0 and lon == 0.0):
                raise ValueError(f"segment {i}: punt {p!r} is geen geldige positie")
        if float(sg.get("snelheid_kmh", 0.0)) <= 0.0:
            raise ValueError(f"segment {i}: snelheid_kmh ontbreekt")
        if sg.get("richting", "vooruit") not in ("vooruit", "achteruit"):
            raise ValueError(f"segment {i}: richting moet vooruit of achteruit zijn, niet {sg.get('richting')!r}")
    return data


def onveilig(data):
    """Reden waarom deze missie niet gereden mag worden (afgekeurd door de controle vooraf), of None."""
    slecht = [sg.get("label", f"segment {i}") for i, sg in enumerate(data.get("segmenten", []))
              if sg.get("veilig") is False]
    if slecht or data.get("veiligheid", {}).get("ok") is False:
        wat = ", ".join(slecht[:3]) or "de route"
        return f"de veiligheidscontrole van de planner keurt deze missie af ({wat} raakt een verboden gebied)"
    return None


def samenvatting(naam, data):
    """Korte gegevens van een missie voor de lijst in de webinterface."""
    segmenten = data.get("segmenten", [])
    cijfers = data.get("cijfers", {}) or {}
    velden = [v.get("naam") or v.get("id") for v in data.get("velden", [])]
    if not velden and data.get("veld"):
        velden = [data["veld"].get("naam") or data["veld"].get("id")]
    return {
        "naam": naam,
        "soort": data.get("soort", "veld"),
        "gemaakt": data.get("gemaakt"),
        "velden": velden,
        "segmenten": len(segmenten),
        "lengte_m": cijfers.get("length_m"),
        "tijd_min": cijfers.get("time_min"),
        "werkbreedte_m": data.get("werkbreedte_m"),
        "geofence": bool(data.get("geofence")),
        "afgekeurd": onveilig(data),
        "achteruit": sum(1 for sg in segmenten if sg.get("richting") == "achteruit"),
    }


class MissieOpslag:
    """De missies in data/missies/."""

    @staticmethod
    def pad(naam):
        return os.path.join(MISSIES_DIR, controleer_naam(naam) + ".json")

    @classmethod
    def lijst(cls):
        uit = []
        if not os.path.isdir(MISSIES_DIR):
            return uit
        for bestand in sorted(os.listdir(MISSIES_DIR)):
            if not bestand.endswith(".json"):
                continue
            naam = bestand[:-5]
            try:
                with open(os.path.join(MISSIES_DIR, bestand), "r", encoding="utf-8") as f:
                    uit.append(samenvatting(naam, json.load(f)))
            except Exception as e:
                uit.append({"naam": naam, "fout": str(e)})
        return uit

    @classmethod
    def lees(cls, naam):
        pad = cls.pad(naam)
        if not os.path.exists(pad):
            return None
        with open(pad, "r", encoding="utf-8") as f:
            return json.load(f)

    @classmethod
    def bewaar(cls, naam, data):
        controleer_missie(data)
        pad = cls.pad(naam)
        os.makedirs(MISSIES_DIR, exist_ok=True)
        tmp = pad + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, pad)
        return samenvatting(naam, data)

    @classmethod
    def wis(cls, naam):
        pad = cls.pad(naam)
        if os.path.exists(pad):
            os.remove(pad)
            return True
        return False


class Pad:
    """
    Het rijpad van een missie als een polylijn met booglengte, in lokale
    meters. Lange rechte stukken (een baan is in het bestand maar twee punten)
    krijgen tussenpunten: de kromming geldt per punt, en een bocht mag niet
    meetellen in de twintig meter ervoor.
    """
    STAP_M = 0.5

    def __init__(self, data):
        segmenten = data["segmenten"]
        lat0, lon0 = segmenten[0]["punten"][0][:2]
        self.frame = Frame(lat0, lon0)
        self.px, self.py, self.ps = [], [], []
        self.iseg = [0]                  # iseg[i]: segment van het stuk dat EINDIGT in punt i
        self.segmenten = []
        doorgangen = {d.get("id"): d for d in data.get("doorgangen", [])}
        for k, sg in enumerate(segmenten):
            s0 = self.ps[-1] if self.ps else 0.0
            for p in sg["punten"]:
                x, y = self.frame.xy(float(p[0]), float(p[1]))
                if not self.px:
                    self.px.append(x); self.py.append(y); self.ps.append(0.0)
                    continue
                d = math.hypot(x - self.px[-1], y - self.py[-1])
                if d < 0.01:
                    continue
                x0, y0, d0 = self.px[-1], self.py[-1], self.ps[-1]
                n = 1 if d <= 1.5 * self.STAP_M else math.ceil(d / self.STAP_M)
                for i in range(1, n + 1):
                    self.px.append(x0 + (x - x0) * i / n)
                    self.py.append(y0 + (y - y0) * i / n)
                    self.ps.append(d0 + d * i / n)
                    self.iseg.append(k)
            doorgang = doorgangen.get(sg.get("doorgang")) or {}
            self.segmenten.append({
                "nr": k, "type": sg.get("type", ""), "label": sg.get("label", f"segment {k}"),
                "omlaag": sg.get("werktuig") == "omlaag",
                "kmh": float(sg["snelheid_kmh"]),
                "s0": s0, "s1": self.ps[-1],
                "bevestigen": bool(sg.get("bevestigen")),
                "doorgang": sg.get("doorgang"),
                "breedte_m": doorgang.get("breedte_m"),
                "veld": sg.get("veld"),
                "richting": -1 if sg.get("richting") == "achteruit" else 1,
            })
        if len(self.px) < 2:
            raise ValueError("het pad van de missie heeft geen lengte")
        self.lengte = self.ps[-1]
        self.ritten = []

    def bereken_krommingen(self, max_kromming):
        """
        Knipt het pad bij elke wissel van rijrichting; ritten[i] is de rit
        waar stuk i in ligt: (nummer van het eerste punt, booglengtes,
        krommingen in de RIJRICHTING, + = rechts). Per rit apart, want op een
        keerpunt klapt het pad om: dat is geen bocht, en de bocht erna mag de
        rit ervoor niet al laten sturen.
        """
        n = len(self.ps)
        self.ritten = []
        a = 0
        while a < n - 1:
            richting = self.segmenten[self.iseg[a + 1]]["richting"]
            b = a + 1
            while b < n - 1 and self.segmenten[self.iseg[b + 1]]["richting"] == richting:
                b += 1
            rit = (a, self.ps[a:b + 1],
                   pad_krommingen(self.px[a:b + 1], self.py[a:b + 1], max_kromming=max_kromming))
            self.ritten += [rit] * (b - a)
            a = b

    def punt(self, s):
        """(x, y) op booglengte s; voorbij het eind recht door in de laatste richting."""
        if s <= 0.0:
            return self.px[0], self.py[0]
        if s >= self.lengte:
            dx, dy = self.px[-1] - self.px[-2], self.py[-1] - self.py[-2]
            l = math.hypot(dx, dy)
            extra = s - self.lengte
            return self.px[-1] + dx / l * extra, self.py[-1] + dy / l * extra
        lo = self.index(s)
        hi = lo + 1
        t = (s - self.ps[lo]) / (self.ps[hi] - self.ps[lo])
        return self.px[lo] + t * (self.px[hi] - self.px[lo]), self.py[lo] + t * (self.py[hi] - self.py[lo])

    def index(self, s):
        """Nummer van het stuk [i, i+1] waar s op ligt."""
        return max(0, min(bisect_right(self.ps, s) - 1, len(self.ps) - 2))

    def projecteer(self, x, y, s_vorige, terug_m, vooruit_m):
        """
        Dichtstbijzijnde punt op het pad tussen s_vorige - terug_m en
        s_vorige + vooruit_m. Geeft (s, afwijking naar rechts in m, koers van
        het stuk in kompasgraden, nummer van het stuk).
        """
        i = self.index(max(0.0, s_vorige - terug_m))
        eind = min(self.lengte, s_vorige + vooruit_m)
        best = None
        while i < len(self.ps) - 1:
            x1, y1 = self.px[i], self.py[i]
            dx, dy = self.px[i + 1] - x1, self.py[i + 1] - y1
            l2 = dx * dx + dy * dy
            t = ((x - x1) * dx + (y - y1) * dy) / l2
            t = 0.0 if t < 0.0 else 1.0 if t > 1.0 else t
            d = math.hypot(x - (x1 + t * dx), y - (y1 + t * dy))
            if best is None or d < best[0] - 1e-9:
                best = (d, i, t)
            if self.ps[i + 1] >= eind:
                break
            i += 1
        d, i, t = best
        dx, dy = self.px[i + 1] - self.px[i], self.py[i + 1] - self.py[i]
        l = math.hypot(dx, dy)
        rechts = ((x - self.px[i]) * dy - (y - self.py[i]) * dx) / l
        return self.ps[i] + t * l, rechts, math.degrees(math.atan2(dx, dy)) % 360.0, i

    def segment_op(self, s, vanaf=0):
        k = vanaf
        while k < len(self.segmenten) - 1 and s >= self.segmenten[k]["s1"] - 1e-6:
            k += 1
        return k

    def keert_na(self, k):
        """Wisselt de rijrichting aan het eind van segment k?"""
        return k + 1 < len(self.segmenten) and self.segmenten[k + 1]["richting"] != self.segmenten[k]["richting"]

    def keert_voor(self, k):
        """Wisselde de rijrichting aan het begin van segment k?"""
        return k > 0 and self.segmenten[k - 1]["richting"] != self.segmenten[k]["richting"]

    def manoeuvre_begin(self, k):
        """Eerste segment van de manoeuvre (keren / achteruit) waar segment k in zit, of k zelf."""
        while k > 0 and (self.segmenten[k]["richting"] < 0 or self.segmenten[k]["type"] in ("keren", "achteruit")
                         or self.keert_voor(k)):
            k -= 1
        return k


class MissieVolger(RijLus):
    SPOOR_MAX = 100000                       # punten (om de 0,25 m: ruim 25 km); daarna stopt het bijhouden

    def __init__(self, gps_system, vehicle_controller, config, geofence=None):
        super().__init__(gps_system, vehicle_controller, config)
        self.geofence = geofence
        self.half_robot = config.get("vehicle", {}).get("track_width_m", 1.0) / 2.0 + 0.15
        nav = config.get("navigation", {})
        c = config.get("missie", {})
        self.lookahead_m = float(c.get("lookahead_m", 1.5))
        self.lookahead_baan_m = float(nav.get("lookahead_distance_m", 2.0))
        self.pad_regelaar = c.get("pad_regelaar", "pad")             # pad | pure_pursuit
        self.max_afwijking_m = float(c.get("max_afwijking_m", 1.5))
        self.aanloop_max_m = float(c.get("aanloop_max_m", 30.0))
        self.aanloop_kmh = float(c.get("aanloop_snelheid_kmh", 2.0))
        self.oppak_m = float(c.get("oppak_afstand_m", 0.5))
        self.hervat_terug_m = float(c.get("hervat_terug_m", 2.0))
        self.eind_marge_m = float(c.get("eind_marge_m", 0.3))
        self.min_baan_m = float(c.get("min_baan_m", 4.0))
        self.baan_uitloop_m = float(c.get("baan_uitloop_m", 0.4))
        self.keer_marge_m = float(c.get("keer_marge_m", 0.12))       # zo dicht bij een keerpunt: stoppen
        self.keer_voorsturen = bool(c.get("keer_voorsturen", True))  # wielen richten voor hij wegrijdt
        self.keer_stil_kmh = float(c.get("keer_stil_kmh", 0.15))     # onder deze snelheid staat hij stil
        self.kruip_kmh = float(c.get("kruip_snelheid_kmh", 0.4))     # laatste stukje naar een keerpunt
        self.max_kmh = None                  # bovengrens uit de webinterface (None = snelheden van de missie)

        self.oppakker = LijnOppakker(config)

        self.naam = None
        self.missie = None
        self.pad = None
        self.missie_nr = 0                   # telt per start, zodat de kaart een nieuw spoor herkent
        self.s = 0.0
        self.segment = 0
        self.afwijking = 0.0
        self.opgepakt = False
        self.werktuig_omlaag = False
        self.vrijgegeven = set()             # segmentnummers waarvoor al vrijgave is gegeven
        self.keerpunten = 0                  # keer van rijrichting gewisseld in deze rit
        self._spoor = []                     # [lat, lon, 1 = werktuig omlaag]
        self._spoor_xy = (0.0, 0.0)
        self._wacht_segment = None
        self._spoor_lock = threading.Lock()

        self.is_active = False
        self.thread = None
        self.state = "IDLE"                  # IDLE | AANLOOP | RIJDEN | KEREN | WACHT_OP_GNSS | WACHT_OP_VRIJGAVE | KLAAR | FOUT
        self.status_message = "Geen missie"

    # ------------------------------------------------------------------
    #  Laden, starten, stoppen
    # ------------------------------------------------------------------
    def laad(self, naam):
        """Missie uit data/missies/ klaarzetten. Gooit ValueError als dat niet kan."""
        if self.is_active:
            raise ValueError("er rijdt al een missie; stop die eerst")
        data = MissieOpslag.lees(naam)
        if data is None:
            raise ValueError(f"missie '{naam}' staat niet op de robot")
        controleer_missie(data)
        self.pad = Pad(data)
        self.pad.bereken_krommingen(math.tan(math.radians(self.max_angle)) / self.wheelbase)
        self.missie = data
        self.naam = naam
        self.s, self.segment, self.afwijking = 0.0, 0, 0.0
        self.state, self.status_message = "IDLE", f"Missie '{naam}' geladen"
        return self.pad

    def voortgang_op_schijf(self, naam=None):
        """Bewaarde voortgang van deze missie (zelfde bestand, nog niet klaar), of None."""
        try:
            with open(VOORTGANG_FILE, "r", encoding="utf-8") as f:
                v = json.load(f)
        except Exception:
            return None
        naam = naam or self.naam
        if v.get("naam") != naam or v.get("klaar"):
            return None
        data = self.missie if naam == self.naam else MissieOpslag.lees(naam)
        if data is None or v.get("gemaakt") != data.get("gemaakt"):
            return None
        return v

    def _bewaar_voortgang(self, klaar=False):
        if self.pad is None:
            return
        try:
            tmp = VOORTGANG_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                json.dump({"naam": self.naam, "gemaakt": self.missie.get("gemaakt"),
                           "s_m": round(self.s, 2), "totaal_m": round(self.pad.lengte, 2),
                           "segment": self.segment, "klaar": klaar,
                           "tijd": time.strftime("%Y-%m-%dT%H:%M:%S")}, f)
            os.replace(tmp, VOORTGANG_FILE)
        except Exception as e:
            self.logger.error(f"Voortgang niet bewaard: {e}")

    def start(self, naam, hervat=False, max_kmh=None):
        """Start (of hervat) een missie. Geeft None, of de reden waarom het niet kan."""
        if self.is_active:
            self.stop()
        try:
            self.laad(naam)
        except ValueError as e:
            self.state, self.status_message = "FOUT", str(e)
            return str(e)
        reden = onveilig(self.missie)
        if reden:
            self.state, self.status_message = "FOUT", reden
            return reden

        s_start = 0.0
        if hervat:
            v = self.voortgang_op_schijf()
            if v is None:
                return "geen voortgang van deze missie om te hervatten"
            s_start = max(0.0, min(float(v["s_m"]), self.pad.lengte) - self.hervat_terug_m)
            # Midden in een manoeuvre met achteruit: opnieuw beginnen op de rand ervoor (vooruit)
            k = self.pad.segment_op(s_start)
            begin = self.pad.manoeuvre_begin(k)
            if begin != k or self.pad.segmenten[k]["richting"] < 0:
                s_start = max(self.pad.segmenten[begin]["s0"], self.pad.segmenten[begin]["s1"] - self.hervat_terug_m)

        pos = self.gps.get_current_position()
        if pos.get("fix", 0) == 0 or (pos.get("lat", 0.0) == 0.0 and pos.get("lon", 0.0) == 0.0):
            return "geen GNSS-positie: de afstand tot het startpunt is onbekend"
        x, y = self.pad.frame.xy(pos["lat"], pos["lon"])
        sx, sy = self.pad.punt(s_start)
        afstand = math.hypot(x - sx, y - sy)
        if afstand > self.aanloop_max_m:
            reden = (f"de robot staat {afstand:.0f} m van het {'hervatpunt' if hervat else 'startpunt'} "
                     f"(max {self.aanloop_max_m:.0f} m): rij er eerst met de hand naartoe")
            self.state, self.status_message = "FOUT", reden
            return reden

        if self.geofence is not None:
            self.geofence.stop_overbrugging()
            try:
                self.geofence.zet_missie(self.missie.get("geofence"),
                                         (self.missie.get("robot") or {}).get("halve_breedte_m"))
            except ValueError as e:
                reden = f"geofence van de missie is ongeldig: {e}"
                self.state, self.status_message = "FOUT", reden
                return reden

        self.max_kmh = max_kmh
        self.s = s_start
        self.segment = self.pad.segment_op(s_start)
        self.opgepakt = False
        self.afwijking = 0.0
        self.werktuig_omlaag = False
        self.vrijgegeven = set()
        self.keerpunten = 0
        with self._spoor_lock:
            self._spoor = []
        self.missie_nr += 1
        if self.drive_logger:
            self.drive_logger.start_nieuwe_rit(navigatie_modus="Veldmissie",
                                               werkbreedte_m=(self.missie or {}).get("werkbreedte_m"))
        self.is_active = True
        self.state = "AANLOOP"
        self.status_message = f"Naar het {'hervatpunt' if hervat else 'startpunt'} ({afstand:.1f} m)"
        self.thread = threading.Thread(target=self._loop, daemon=True, name="missievolger")
        self.thread.start()
        self.logger.info(f"Veldmissie '{naam}' gestart op s = {s_start:.1f} m van {self.pad.lengte:.0f} m.")
        return None

    def stop(self):
        """Stopt de missie; de voortgang blijft bewaard om te hervatten."""
        was_actief = self.is_active
        self.is_active = False
        if self.thread and self.thread.is_alive() and threading.current_thread() is not self.thread:
            self.thread.join(timeout=1.0)
        self.vehicle.stop()
        if was_actief and self.state not in ("KLAAR", "FOUT"):
            self.state = "IDLE"
            self.status_message = f"Gestopt op {self.s:.0f} van {self.pad.lengte:.0f} m"

    def vrijgeven(self):
        """Vrijgave voor de doorgang waar de robot op wacht."""
        if self.state != "WACHT_OP_VRIJGAVE":
            return False
        self.vrijgegeven.add(self._wacht_segment)
        return True

    # ------------------------------------------------------------------
    #  Regellus
    # ------------------------------------------------------------------
    def _loop(self):
        try:
            self._run()
        except Exception as e:
            self.state = "FOUT"
            self.status_message = f"Fout in de missievolger: {e}"
            self.logger.exception(f"Onverwachte fout in de missievolger: {e}")
        finally:
            self.is_active = False
            self.werktuig_omlaag = False
            self.vehicle.stop()
            self._bewaar_voortgang(klaar=self.state == "KLAAR")
            if self.geofence is not None:
                self.geofence.zet_missie(None)
            if self.drive_logger:
                self.drive_logger.stop_log()

    def vehicle_snelheid(self):
        """Snelheid die de VehicleController nu uitstuurt (m/s, met teken), 0 als hij die niet kent."""
        return float(getattr(self.vehicle, "_speed", 0.0) or 0.0)

    def _snelheid(self, seg):
        """Snelheid nu: die van het segment, op tijd afgeremd voor wat er komt."""
        pad = self.pad
        v = seg["kmh"] / 3.6
        # Vooruitkijken: een langzamer segment of een stop voor een doorgang met vrijgave.
        k = seg["nr"] + 1
        while k < len(pad.segmenten):
            volgend = pad.segmenten[k]
            afstand = volgend["s0"] - self.s
            if afstand > 15.0:
                break
            if volgend["richting"] != seg["richting"]:
                break                       # het keerpunt ervoor regelt de snelheid al (zie hieronder)
            doel = 0.0 if self._vrijgave_nodig(volgend) else volgend["kmh"] / 3.6
            v = min(v, math.sqrt(doel * doel + 2.0 * self.rem_mps2 * max(0.0, afstand)))
            k += 1
        # Naar stilstand op een keerpunt (wissel vooruit/achteruit): hij moet er
        # stilstaan, dus remmen naar het keerpunt min de marge en het laatste
        # stukje kruipen.
        if pad.keert_na(seg["nr"]):
            rest = seg["s1"] - self.keer_marge_m - self.s
            v = min(v, max(self.kruip_kmh / 3.6, math.sqrt(2.0 * self.rem_mps2 * max(0.0, rest))))
        # Naar stilstand aan het eind van het pad.
        v = min(v, math.sqrt(2.0 * self.rem_mps2 * max(0.05, pad.lengte - self.eind_marge_m - self.s)))
        kmh = v * 3.6
        if self.max_kmh is not None:
            kmh = min(kmh, self.max_kmh)
        return kmh

    def _vrijgave_nodig(self, seg):
        return seg["bevestigen"] and seg["nr"] not in self.vrijgegeven

    def _op_keerpunt(self):
        """Is hij bij het eind van dit segment, waar de rijrichting wisselt?"""
        seg = self.pad.segmenten[self.segment]
        return self.opgepakt and self.pad.keert_na(seg["nr"]) and self.s >= seg["s1"] - self.keer_marge_m

    def _rijrichting(self):
        """De kant die hij nu op wil: op een keerpunt al die van het volgende segment."""
        if not self.opgepakt:
            return 1
        return self.pad.segmenten[self.segment + 1 if self._op_keerpunt() else self.segment]["richting"]

    def _run(self):
        pad = self.pad
        self._begin_lus()
        laatste_bewaard = self._klok
        self._wacht_segment = None
        self._voorsturen_tot, self._stuur_vorig = None, 0.0
        while self.is_active:
            self._wacht_op_meting()

            # Rijdt hij achteruit, dan telt de geofence achter hem: in een hoek
            # staat de kopse kant vaak nog tegen de grens als hij terugsteekt.
            reden = self._stopreden(self._rijrichting())
            if reden:
                self.state, self.status_message = "FOUT", f"Gestopt - {reden}"
                self.logger.error(f"Veldmissie gestopt, {reden}")
                break

            pos = self.gps.get_current_position()
            x, y = pad.frame.xy(pos.get("lat", 0.0), pos.get("lon", 0.0))
            heading = pos.get("heading", 0.0)

            # 1. Waar zijn we op het pad? Bij een keerpunt loopt het pad over
            #    zichzelf terug: dan niet voorbij het keerpunt zoeken, en niet
            #    terug in het segment van de andere rijrichting.
            if self.opgepakt:
                sg_nu = pad.segmenten[self.segment]
                terug = min(1.0, max(0.0, self.s - sg_nu["s0"])) if pad.keert_voor(sg_nu["nr"]) else 1.0
                vooruit = min(6.0, max(0.0, sg_nu["s1"] - self.s)) if pad.keert_na(sg_nu["nr"]) else 6.0
                s_nu, afwijking, koers, i = pad.projecteer(x, y, self.s, terug, vooruit)
                self.s = max(self.s, s_nu)
            else:
                s_nu, afwijking, koers, i = pad.projecteer(x, y, self.s, 0.0, 6.0)
                if abs(afwijking) < self.oppak_m and math.hypot(x - pad.punt(s_nu)[0], y - pad.punt(s_nu)[1]) < self.oppak_m:
                    self.opgepakt = True
                    self.s = max(self.s, s_nu)
            self.afwijking = afwijking
            # Keerpunt: stilstaan, dan pas het segment van de andere richting in.
            sg_nu = pad.segmenten[self.segment]
            if self._op_keerpunt():
                if abs(pos.get("speed_kmh", 0.0)) > self.keer_stil_kmh or abs(self.vehicle_snelheid()) > 0.01:
                    self.state, self.status_message = "KEREN", f"Keerpunt in '{sg_nu['label']}': stilstaan"
                    self.werktuig_omlaag = False
                    self.vehicle.stilstaan()
                    continue
                self.s = s_nu = sg_nu["s1"] + 1e-3
                self.keerpunten += 1
                self._voorsturen_tot = math.inf
                _, afwijking, koers, i = pad.projecteer(x, y, self.s, 0.0, 0.5)
            self.segment = pad.segment_op(self.s, self.segment)
            seg = pad.segmenten[self.segment]
            achteruit = seg["richting"] < 0

            # 2. Klaar?
            if self.opgepakt and self.s >= pad.lengte - self.eind_marge_m:
                self.state = "KLAAR"
                self.status_message = f"Missie klaar ({pad.lengte:.0f} m)"
                self.logger.info("Veldmissie voltooid.")
                break

            # 3. Te ver van het pad: iets klopt er niet (glijden, verkeerde missie).
            grens_m = self.max_afwijking_m
            if seg["type"] == "doorgang" and seg["breedte_m"]:
                grens_m = min(grens_m, max(0.2, float(seg["breedte_m"]) / 2.0 - self.half_robot))
            if self.opgepakt and abs(afwijking) > grens_m:
                self.state = "FOUT"
                self.status_message = (f"Gestopt - {abs(afwijking):.2f} m naast het pad in '{seg['label']}' "
                                       f"(max {grens_m:.2f} m)")
                self.logger.error(self.status_message)
                break

            # 4. Wachten op vrijgave aan het begin van een doorgang (oversteek).
            #    Staat hij er al in (hervat, of een meting overgeslagen), dan
            #    ook: zonder vrijgave rijdt hij geen meter over een weg.
            wacht = next((sg["nr"] for sg in pad.segmenten[self.segment:self.segment + 2]
                          if self._vrijgave_nodig(sg) and sg["s0"] - self.s <= 0.4), None)
            if wacht is not None and self.opgepakt:
                self._wacht_segment = wacht
                self.state = "WACHT_OP_VRIJGAVE"
                self.status_message = f"Wacht op vrijgave: {pad.segmenten[wacht]['label']}"
                self.werktuig_omlaag = False
                self.vehicle.stilstaan()
                continue

            # 5. Snelheid: segment, afremmen, en wat de GNSS toelaat.
            gevraagd = self._snelheid(seg) if self.opgepakt else min(self.aanloop_kmh, seg["kmh"])
            snelheid, melding = self.bewaker.beoordeel(pos, gevraagd)
            if snelheid <= 0.0:
                if self.state != "WACHT_OP_GNSS":
                    self.logger.warning(f"Veldmissie wacht: {melding}")
                self.state, self.status_message = "WACHT_OP_GNSS", melding
                self.werktuig_omlaag = False
                self.vehicle.stilstaan()
                continue

            # 6. Sturen.
            v_kmh = pos.get("speed_kmh", 0.0)
            rest_baan = seg["s1"] - self.s
            recht = (self.opgepakt and not achteruit and seg["type"] == "baan" and seg["s1"] - seg["s0"] >= self.min_baan_m
                     and min(rest_baan, self.s - seg["s0"]) > self.baan_uitloop_m and pad.iseg[i + 1] == seg["nr"])
            if recht:
                lijn_id = (self.missie_nr, seg["nr"])
                opgelijnd = self.oppakker.bijwerken(afwijking, norm180(koers - heading), self._dt, lijn_id)
                stuur = self.regelaar.stuur(
                    heading, koers, afwijking, v_kmh, pos.get("draaisnelheid_dps", 0.0), self.lookahead_baan_m,
                    lijn_id=lijn_id, dt=self._dt, leer_id=(self.missie_nr, round(koers / 5.0) % 72),
                    integreer=opgelijnd)
                regelaar = self.regelaar.soort
            elif self.opgepakt and (achteruit or self.pad_regelaar == "pad"):
                # Vooruitsturing op de bocht van het pad (een stukje vooruit,
                # want de stuurmotoren hebben tijd nodig) plus terugsturen op
                # afwijking en koersfout. Zie LijnRegelaar.stuur_pad().
                eerste, afstanden, krommingen = pad.ritten[i]
                koers, afwijking, kromming = self.regelaar.volg_boog(
                    koers, afwijking, krommingen, afstanden, i - eerste, s_nu, v_kmh)
                if achteruit:
                    stuur = self.regelaar.stuur_achteruit(heading, koers, afwijking, kromming, self._dt)
                    koers = (koers + 180.0) % 360.0          # de heading die hierbij hoort, voor het log
                    regelaar = "pad_achteruit"
                else:
                    stuur = self.regelaar.stuur_pad(heading, koers, afwijking, kromming, v_kmh,
                                                    pos.get("draaisnelheid_dps", 0.0), self._dt)
                    regelaar = "pad"
            else:
                s_doel = self.s + self.lookahead_m
                if self.opgepakt and pad.keert_na(seg["nr"]):
                    s_doel = min(s_doel, seg["s1"])
                tx, ty = pad.punt(s_doel)
                afstand = max(0.3, math.hypot(tx - x, ty - y))
                peil = math.degrees(math.atan2(tx - x, ty - y)) % 360.0
                stuur = self.regelaar.pure_pursuit(peil, heading, afstand)
                koers = peil
                regelaar = "pad_pursuit"

            # Net gekeerd: eerst de voorwielen in de stand van het nieuwe stuk,
            # dan pas rijden. Anders rijdt hij de eerste halve meter een
            # verkeerde bocht (van vol links naar vol rechts duurt ruim 1 s).
            if self._voorsturen_tot is not None:
                if self._voorsturen_tot == math.inf:
                    draai = abs(stuur - self._stuur_vorig) if self.keer_voorsturen else 0.0
                    self._voorsturen_tot = self._klok + draai / self.regelaar.stuursnelheid_dps
                if self._klok < self._voorsturen_tot:
                    self.state, self.status_message = "KEREN", f"Wielen richten voor '{seg['label']}'"
                    self.werktuig_omlaag = False
                    self.vehicle.drive(0.0, stuur)
                    continue
                self._voorsturen_tot = None
            self._stuur_vorig = stuur

            self.state = "RIJDEN" if self.opgepakt else "AANLOOP"
            self.werktuig_omlaag = self.opgepakt and seg["omlaag"]
            if achteruit and self.opgepakt:
                self.vehicle.drive(-snelheid, stuur, allow_reverse=True, timeout_s=self.vehicle.nav_timeout_s)
            else:
                self.vehicle.drive(snelheid, stuur, timeout_s=self.vehicle.nav_timeout_s)
            if self.opgepakt:
                self.status_message = (
                    f"{seg['label']} ({self.segment + 1}/{len(pad.segmenten)}): {self.s:.0f} van {pad.lengte:.0f} m, "
                    f"afwijking {afwijking:+.2f} m" + (f" | {melding}" if melding else ""))
            else:
                self.status_message = f"Naar het pad: nog {math.hypot(x - pad.punt(self.s)[0], y - pad.punt(self.s)[1]):.1f} m"

            # 7. Spoor, voortgang, log.
            with self._spoor_lock:
                if not self._spoor or len(self._spoor) < self.SPOOR_MAX and math.hypot(x - self._spoor_xy[0], y - self._spoor_xy[1]) >= 0.25:
                    self._spoor.append([round(pos["lat"], 8), round(pos["lon"], 8), 1 if self.werktuig_omlaag else 0])
                    self._spoor_xy = (x, y)
            if self._klok - laatste_bewaard > 5.0:
                laatste_bewaard = self._klok
                self._bewaar_voortgang()
            self._log(pos, f"missie_{seg['type']}", self.segment, koers, stuur, snelheid, pad.lengte - self.s,
                      self.lookahead_m, afwijking, regelaar)

    # ------------------------------------------------------------------
    #  Voor de webinterface
    # ------------------------------------------------------------------
    def spoor_vanaf(self, vanaf, max_punten=5000):
        with self._spoor_lock:
            vanaf = max(0, min(vanaf, len(self._spoor)))
            return vanaf, self._spoor[vanaf:vanaf + max_punten]

    def status(self):
        pad = self.pad
        uit = {
            "actief": self.is_active, "state": self.state, "bericht": self.status_message,
            "naam": self.naam, "missie_nr": self.missie_nr,
            "werktuig_omlaag": self.werktuig_omlaag, "max_kmh": self.max_kmh,
            "lookahead_m": self.lookahead_m,
        }
        if pad is not None:
            seg = pad.segmenten[min(self.segment, len(pad.segmenten) - 1)]
            rest_s = 0.0
            for sg in pad.segmenten[seg["nr"]:]:
                kmh = sg["kmh"] if self.max_kmh is None else min(sg["kmh"], self.max_kmh)
                rest_s += max(0.0, sg["s1"] - max(self.s, sg["s0"])) / (kmh / 3.6)
            uit.update({
                "s_m": round(self.s, 1), "totaal_m": round(pad.lengte, 1),
                "procent": round(100.0 * self.s / pad.lengte, 1),
                "segment": seg["nr"], "segmenten": len(pad.segmenten),
                "segment_label": seg["label"], "segment_type": seg["type"],
                "segment_kmh": seg["kmh"],
                "achteruit": seg["richting"] < 0, "keerpunten": self.keerpunten,
                "afwijking_m": round(self.afwijking, 3), "opgepakt": self.opgepakt,
                "resterend_min": round(rest_s / 60.0, 1),
            })
        return uit
