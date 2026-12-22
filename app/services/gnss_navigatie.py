"""
Gedeelde bouwstenen voor de navigators, gebouwd op wat de ZED-X20D levert:
een echte neus-heading (THS) en RTK-positie op 25 Hz, met de draaisnelheid,
de leeftijd van de data en de leeftijd van de RTK-correcties erbij.

  GnssBewaker     - mag er op deze meting gereden worden, en hoe hard?
  LijnRegelaar    - stuurhoek om een lijn of een gebogen pad te volgen:
                    Stanley (standaard) of pure pursuit.
  LijnOppakker    - ligt hij al op de lijn, of komt hij er nog naartoe?

Alle hoeken in KOMPAS-graden (0 = noord, met de klok mee) en een positieve
stuurhoek is naar rechts, net als in de rest van het systeem.
"""
import math
from collections import deque

R_EARTH = 6371000.0


def norm180(hoek):
    """Hoekverschil naar -180 .. +180 graden."""
    return (hoek + 180.0) % 360.0 - 180.0


def lijn_frame(lat, lon, ref_lat, ref_lon, koers_deg):
    """(lat, lon) in het frame van een lijn door ref met richting koers: (langs, rechts) in meters."""
    noord = R_EARTH * math.radians(lat - ref_lat)
    oost = R_EARTH * math.radians(lon - ref_lon) * math.cos(math.radians(ref_lat))
    b = math.radians(koers_deg)
    return noord * math.cos(b) + oost * math.sin(b), -noord * math.sin(b) + oost * math.cos(b)


def peiling(lat1, lon1, lat2, lon2):
    """Kompasrichting van punt 1 naar punt 2."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dlmb = math.radians(lon2 - lon1)
    y = math.sin(dlmb) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlmb)
    return math.degrees(math.atan2(y, x)) % 360.0


def afstand_m(lat1, lon1, lat2, lon2):
    """Afstand in meters tussen twee posities (haversine)."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    a = (math.sin((phi2 - phi1) / 2) ** 2
         + math.cos(phi1) * math.cos(phi2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return R_EARTH * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def pad_krommingen(xs, ys, max_kromming=None, venster=0):
    """
    Kromming (1/m, positief = bocht naar RECHTS) in elk punt van een polylijn,
    met x naar rechts/oost en y vooruit/noord. Uit drie opeenvolgende punten
    (de cirkel erdoorheen); op een cirkelboog met vaste stap is dat exact
    1/straal. Een knik tussen twee rechte stukken geeft een piek: die wordt
    begrensd op max_kromming (wat het voertuig kan sturen) en met 'venster'
    punten aan weerszijden uitgesmeerd, zodat de stuurhoek er niet in een
    stap naartoe springt.
    """
    n = len(xs)
    k = [0.0] * n
    for i in range(1, n - 1):
        ax, ay = xs[i] - xs[i - 1], ys[i] - ys[i - 1]
        bx, by = xs[i + 1] - xs[i], ys[i + 1] - ys[i]
        la, lb = math.hypot(ax, ay), math.hypot(bx, by)
        lc = math.hypot(xs[i + 1] - xs[i - 1], ys[i + 1] - ys[i - 1])
        if la < 1e-6 or lb < 1e-6 or lc < 1e-6:
            continue
        # Kruisproduct > 0 = linksom in een x-rechts/y-omhoog stelsel; rechtsom is hier positief.
        waarde = -2.0 * (ax * by - ay * bx) / (la * lb * lc)
        if max_kromming is not None:
            waarde = max(-max_kromming, min(max_kromming, waarde))
        k[i] = waarde
    if n > 2:
        k[0], k[-1] = k[1], k[-2]
    if venster > 0:
        glad = []
        for i in range(n):
            stuk = k[max(0, i - venster):i + venster + 1]
            glad.append(sum(stuk) / len(stuk))
        k = glad
    return k


# Tijd tussen het besluit om te sturen en het moment dat de wielen op gang zijn (s).
STUUR_TRAAG_S = 0.1


def pad_koers(koers_stuk, krommingen, afstanden, i, s):
    """
    Koers van een gebogen pad op booglengte s, op het stuk [i, i+1]. De koers
    van het stuk zelf (koers_stuk) geldt in het midden ervan; op een boog met
    een punt per 0,5 m verspringt die bij elk punt bijna 10 graden, en het
    stuur sprong mee. Met de kromming loopt hij vloeiend door.
    """
    midden = 0.5 * (afstanden[i] + afstanden[i + 1])
    kromming = 0.5 * (krommingen[i] + krommingen[i + 1])
    return (koers_stuk + math.degrees(kromming * (s - midden))) % 360.0


def boog_afwijking(afwijking_m, krommingen, afstanden, i, s):
    """
    Afwijking t.o.v. de boog in plaats van t.o.v. de rechte koorde tussen de
    padpunten i en i+1. Midden tussen twee punten op 0,5 m ligt de boog ruim
    1 cm naast de koorde; dat gaf bij elk padpunt een tikje op het stuur.
    """
    kromming = 0.5 * (krommingen[i] + krommingen[i + 1])
    return afwijking_m + 0.5 * kromming * max(0.0, s - afstanden[i]) * max(0.0, afstanden[i + 1] - s)


def kromming_vooruit(krommingen, afstanden, i, s, snelheid_mps, insturen_s):
    """
    De kromming waarop NU gestuurd moet worden, op booglengte s (op het stuk
    na padpunt i).

    Een pad gaat in een punt over van recht op een boog, maar een stuur draait
    daar tijd over. Daarom het gemiddelde van de kromming over het stuk pad
    waar hij in insturen_s overheen rijdt, met de robot in het midden: het
    stuur begint de helft van die tijd voor de overgang en loopt gelijkmatig
    door tot erna. Zo springt de stuuropdracht niet, en ligt de kleine fout
    die overblijft gelijk verdeeld rond de overgang. STUUR_TRAAG_S schuift het
    geheel naar voren voor het commando en het optrekken van de stappenmotoren.

    afstanden[i] = booglengte van het pad tot punt i (m). De kromming van een
    punt geldt van halverwege het vorige tot halverwege het volgende punt.
    """
    laatste = len(krommingen) - 1
    v = max(0.2, snelheid_mps)
    midden = s + v * STUUR_TRAAG_S
    half = max(0.01, 0.5 * v * insturen_s)
    begin, eind = midden - half, midden + half
    j = i
    while j > 0 and 0.5 * (afstanden[j - 1] + afstanden[j]) > begin:
        j -= 1
    som, a = 0.0, begin
    while a < eind:
        # Voor het eerste en na het laatste punt loopt de kromming gewoon door.
        b = eind if j >= laatste else min(eind, 0.5 * (afstanden[j] + afstanden[j + 1]))
        if b > a:
            som += krommingen[j] * (b - a)
            a = b
        j += 1
    return som / (eind - begin)


class LijnOppakker:
    """
    Na een bocht (en bij de start) komt hij centimeters naast de lijn en een
    paar graden scheef binnen. Tot hij binnen lane_capture_xte_m EN
    lane_capture_heading_deg op de lijn ligt, hoort de integrator van de
    LijnRegelaar stil te staan: wat die in de aanloop optelt is geen vaste
    fout, en het kost daarna meters om het weer kwijt te raken. In de sim:
    afwijking na de eerste 5 m gewas van 1,3-2,3 naar 0,4-1,1 cm RMS.

    Een vaste fout groter dan de drempel (helling, scheef stuur) moet juist
    WEL weg: komt hij STIL_S lang niet dichter bij de lijn, dan is de aanloop
    voorbij en gaat de integrator ook aan. lane_capture_timeout_s rijden is
    het laatste vangnet. lane_capture_xte_m = 0 zet het wachten uit.
    """
    STIL_S = 1.5             # zo lang ...
    STIL_M = 0.02            # ... binnen deze bandbreedte = hij komt niet dichterbij

    def __init__(self, config):
        nav = config.get("navigation", {})
        self.xte_m = float(nav.get("lane_capture_xte_m", 0.05))
        self.koers_deg = float(nav.get("lane_capture_heading_deg", 3.0))
        self.timeout_s = float(nav.get("lane_capture_timeout_s", 20.0))
        self.nieuwe_lijn()

    def nieuwe_lijn(self, lijn_id=None):
        self._lijn = lijn_id
        self.opgepakt = False
        self._tijd = 0.0
        self._venster = deque()          # (rijtijd, afwijking) van de laatste STIL_S

    def bijwerken(self, afwijking_m, koersfout_deg, dt, lijn_id=None):
        """Per regelstap; eenmaal opgepakt blijft dat zo tot de volgende lijn. Geeft 'opgepakt'."""
        if lijn_id != self._lijn:
            self.nieuwe_lijn(lijn_id)
        if self.opgepakt:
            return True
        self._tijd += dt
        venster = self._venster
        venster.append((self._tijd, afwijking_m))
        stil = False
        while self._tijd - venster[0][0] >= self.STIL_S:
            stil = True
            venster.popleft()
        if stil:
            waarden = [e for _, e in venster]
            stil = max(waarden) - min(waarden) <= self.STIL_M and abs(koersfout_deg) <= 10.0
        if (stil or self.xte_m <= 0.0 or self._tijd > self.timeout_s
                or (abs(afwijking_m) <= self.xte_m and abs(koersfout_deg) <= self.koers_deg)):
            self.opgepakt = True
        return self.opgepakt


class GnssBewaker:
    """
    Beoordeelt per regelstap de GNSS-meting en geeft de toegestane snelheid.

    Positie en koers worden APART beoordeeld: de heading uit de twee
    antennes werkt ook zonder RTK-correcties, de centimeterpositie niet.

      - geen positie, geen fix, of de laatste meting ouder dan
        max_position_age_s (op 25 Hz hoort er elke 40 ms een te komen) -> stop
      - geen geldige heading -> stop
      - RTK fixed -> rijden
      - RTK float -> beleid 'rtk_float' (standaard langzaam)
      - DGPS / GPS / geschat -> beleid 'dgps' (standaard stop: een meter
        naast de lijn is in het gewas niet goed te maken)
      - RTK, maar de correcties zijn ouder dan max_correction_age_s -> als
        float behandelen: de ontvanger rekent dan nog even door op oude data
    Een beleid is "rijden", "langzaam" of "stop".

    De standaardwaarden komen uit de rit van 2 nov 2026. De correcties waren
    daar twee keer tot 29 s oud terwijl de ontvanger RTK fixed bleef melden en
    de afwijking onder 2,5 cm bleef; de oude grens van 10 s remde dus 24 s
    lang voor niets af. En 'langzaam' op 1 km/h komt uit op min_erpm, waar de
    wielen pendelen (440-1230 eRPM bij 900 gevraagd): vandaar 2 km/h.
    """

    def __init__(self, config):
        c = config.get("navigation", {}).get("gnss", {})
        self.float_beleid = c.get("rtk_float", "langzaam")
        self.float_max_kmh = float(c.get("float_max_kmh", 2.0))
        self.dgps_beleid = c.get("dgps", "stop")
        self.dgps_max_kmh = float(c.get("dgps_max_kmh", 2.0))
        self.max_positie_leeftijd_s = float(c.get("max_position_age_s", 0.3))
        self.max_correctie_leeftijd_s = float(c.get("max_correction_age_s", 30.0))
        # Langzamer op ruwe grond (spreiding van de pitch over 1 s). Boven
        # start_deg gaat de snelheid lineair omlaag tot min_kmh bij vol_deg.
        # start_deg = 0 zet het uit.
        r = config.get("navigation", {}).get("ruwheid", {})
        self.ruw_start = float(r.get("start_deg", 0.0))
        self.ruw_vol = float(r.get("vol_deg", 2.0))
        self.ruw_min_kmh = float(r.get("min_kmh", 1.5))

    def beoordeel(self, pos, gevraagd_kmh):
        """Geeft (toegestane km/h, melding). 0 km/h = stilstaan; melding None = alles in orde."""
        kmh, melding = self._beoordeel_gnss(pos, gevraagd_kmh)
        if kmh > 0.0 and self.ruw_start > 0.0:
            ruw = pos.get("ruwheid_deg")
            if ruw is not None and ruw > self.ruw_start and kmh > self.ruw_min_kmh:
                deel = min(1.0, (ruw - self.ruw_start) / max(0.01, self.ruw_vol - self.ruw_start))
                kmh = kmh - (kmh - self.ruw_min_kmh) * deel
                ruw_melding = f"ruw veld ({ruw:.1f} graad) - {kmh:.1f} km/h"
                melding = f"{melding} | {ruw_melding}" if melding else ruw_melding
        return kmh, melding

    def _beoordeel_gnss(self, pos, gevraagd_kmh):
        if not pos or (pos.get("lat", 0.0) == 0.0 and pos.get("lon", 0.0) == 0.0):
            return 0.0, "Wacht op GNSS-positie"
        fix = pos.get("fix", 0)
        if fix == 0:
            return 0.0, "Geen GNSS-fix"
        leeftijd = pos.get("positie_leeftijd_s")
        if leeftijd is not None and leeftijd > self.max_positie_leeftijd_s:
            return 0.0, f"GNSS-positie {leeftijd:.2f} s oud (max {self.max_positie_leeftijd_s:.2f} s)"
        if not pos.get("heading_geldig", False):
            return 0.0, "Wacht op GNSS-heading (THS)"

        correctie = pos.get("correctie_leeftijd_s")
        if fix == 4 and (correctie is None or correctie <= self.max_correctie_leeftijd_s):
            return gevraagd_kmh, None
        if fix in (4, 5):
            reden = ("RTK float" if fix == 5
                     else f"RTK-correcties {correctie:.0f} s oud")
            return self._beleid(self.float_beleid, self.float_max_kmh, gevraagd_kmh, reden,
                                "navigation.gnss.rtk_float")
        soort = {1: "standaard GPS", 2: "DGPS", 6: "geschatte positie"}.get(fix, f"fix {fix}")
        return self._beleid(self.dgps_beleid, self.dgps_max_kmh, gevraagd_kmh,
                            f"geen RTK ({soort})", "navigation.gnss.dgps")

    @staticmethod
    def _beleid(beleid, max_kmh, gevraagd_kmh, reden, sleutel):
        if beleid == "rijden":
            return gevraagd_kmh, f"{reden} - rijdt door"
        if beleid == "langzaam":
            return min(gevraagd_kmh, max_kmh), f"{reden} - langzaam (max {max_kmh:.1f} km/h)"
        return 0.0, f"{reden} - stilstaan (instelling {sleutel})"


class LijnRegelaar:
    """
    Stuurhoek om een rechte lijn te volgen.

    STANLEY (standaard) stuurt op twee dingen tegelijk: de koersfout (neus
    t.o.v. de lijn) en de zijdelingse afwijking van de VOORAS, die met
    atan(k*e / (v_zacht + v)) wordt teruggestuurd. Daar komt een demping op
    de draaisnelheid bij. Dat werkt alleen met een betrouwbare neus-heading
    en draaisnelheid op hoge rate - precies wat de dubbele antenne geeft.
    Anders dan pure pursuit heeft hij geen vaste 'lookahead': hij trekt
    kaarsrecht op de lijn zonder de lijn af te snijden, ook op lage snelheid.

    PURE PURSUIT stuurt op een punt 'lookahead' meter verderop op de lijn.
    Robuust en vergevingsgezind, maar met een blijvende kleine afwijking en
    trager bij lage snelheid. Nog te kiezen via navigation.line_controller.

    Bij Stanley komt een INTEGRERENDE term: een helling (de robot glijdt
    zijwaarts weg) of een voorwiel dat net niet recht staat geeft anders een
    vaste afwijking van centimeters naast de lijn. Met RTK en een stabiele
    heading is die term veilig te gebruiken. Hij is begrensd, telt alleen
    dicht bij de lijn en tijdens het rijden, en begint per lijn opnieuw.
    In de simulatie (1.5 graad scheef stuur / 3 cm/s zijdrift) haalt dat de
    afwijking terug van 3.7 / 9.2 cm naar 1.5 / 2.3 cm RMS. Pure pursuit
    houdt bewust zijn oude gedrag (zonder integrator) als terugvaloptie.

    Wat de integrator op een lijn geleerd heeft, neemt hij mee naar de
    volgende lijn met hetzelfde 'leer_id' (bij AB-banen: dezelfde
    rijrichting). Een scheef stuur blijft scheef en een helling duwt in
    dezelfde rijrichting dezelfde kant op, dus beginnen op nul kost elke baan
    opnieuw 8 a 10 seconden met 3-6 cm afwijking (rit van 2 nov 2026) - en
    dat zijn net de eerste meters gewas.
    """

    # Tijdconstante van het gemiddelde dat wordt meegenomen, en hoe lang er
    # op een lijn geintegreerd moet zijn voordat dat gemiddelde iets zegt.
    I_GEM_TAU_S = 5.0
    I_LEER_MIN_S = 10.0

    ACHTERUIT_M = 0.8        # lengte waarover hij achteruit naar het pad terugloopt

    def __init__(self, config, wielbasis, max_hoek):
        nav = config.get("navigation", {})
        self.soort = nav.get("line_controller", "stanley")
        st = nav.get("stanley", {})
        self.k = float(st.get("gain", 1.0))                 # 1/s: hoe hard de afwijking terugstuurt
        self.v_zacht = float(st.get("soft_speed_mps", 0.5))  # voorkomt overreactie bij lage snelheid
        self.k_koers = float(st.get("heading_gain", 1.0))
        self.k_draai = float(st.get("yaw_damping_s", 0.05))  # graden stuur per graad/s draaien
        self.k_i = float(nav.get("integral_gain", 4.0))     # graden stuur per meter.seconde afwijking
        self.i_max = float(nav.get("integral_max_deg", 6.0))
        self.i_zone = float(nav.get("integral_zone_m", 0.3))
        self.i_meenemen = bool(nav.get("integral_carry_over", True))
        # Hoe snel de stuurmotoren een hoek halen (graden/s, inclusief hun
        # optrekramp): bepaalt hoe vroeg de vooruitsturing in een bocht begint.
        self.stuursnelheid_dps = max(5.0, float(nav.get("steering_rate_dps", 40.0)))
        self.insturen_s = float(nav.get("curve_blend_s", 0.6))   # zo lang over het in- en uitsturen van een bocht
        self.rust_s = max(0.0, float(nav.get("curve_smoothing_s", 0.15)))
        self.begin()
        self.wielbasis = wielbasis
        self.max_hoek = max_hoek
        self._integraal = 0.0                                # graden stuur
        self._lijn = None
        self._leer = None                                    # leer_id van de huidige lijn
        self._i_gem = 0.0                                    # traag gemiddelde van de integrator
        self._i_tijd = 0.0                                   # seconden geintegreerd op deze lijn
        self._geleerd = {}                                   # leer_id -> integrator om mee te beginnen

    def begin(self):
        """Nieuwe rit: niets meenemen van hoe het stuur de vorige keer stond."""
        self._regeling = None            # "lijn" of "boog": wie er het laatst stuurde
        self._laatste = 0.0              # laatste stuurhoek (graden)
        self._rest = 0.0                 # wat daarvan nog over is na een wissel van regeling
        self._bijsturing = 0.0           # gladgestreken correctie bovenop de bocht (graden)

    def _overnemen(self, regeling, hoek, dt):
        """
        Begrenst de stuurhoek. Neemt de bochtregeling het over van de
        lijnregeling (of andersom), dan verdwijnt het verschil tussen die twee
        in enkele tienden van een seconde in plaats van in een sprong.
        """
        if regeling != self._regeling:
            self._rest = self._laatste - hoek if self._regeling else 0.0
            self._regeling = regeling
        self._rest *= self.rust_s / (self.rust_s + max(dt, 1e-3))
        self._laatste = max(-self.max_hoek, min(self.max_hoek, hoek + self._rest))
        return self._laatste

    def _nieuwe_lijn(self, lijn_id, leer_id):
        """Bewaart wat op de vorige lijn geleerd is en zet de integrator klaar voor de nieuwe."""
        if self._leer is not None and self._i_tijd >= self.I_LEER_MIN_S:
            self._geleerd.pop(self._leer, None)              # opnieuw achteraan: nieuwste blijft het langst
            self._geleerd[self._leer] = self._i_gem
            while len(self._geleerd) > 8:
                self._geleerd.pop(next(iter(self._geleerd)))
        self._lijn, self._leer = lijn_id, (leer_id if self.i_meenemen else None)
        self._integraal = self._geleerd.get(self._leer, 0.0) if self._leer is not None else 0.0
        self._i_gem, self._i_tijd = self._integraal, 0.0

    def stuur(self, heading, lijn_koers, afwijking_m, snelheid_kmh, draaisnelheid_dps, lookahead_m,
              lijn_id=None, dt=0.04, leer_id=None, integreer=True):
        """
        heading      - neus (graden)
        lijn_koers   - richting van de lijn in de rijrichting (graden)
        afwijking_m  - regelpunt (midden achteras) t.o.v. de lijn, + = rechts ervan
        lijn_id      - wisselt per baan / lijnstuk: dan begint de integrator opnieuw
        leer_id      - lijnen met hetzelfde leer_id beginnen met wat de vorige
                       geleerd heeft in plaats van op nul; None = altijd op nul
        integreer    - False = integrator vasthouden (tijdens het oppakken van de
                       lijn: wat hij dan optelt is de aanloop, geen vaste fout)
        Geeft de stuurhoek van het virtuele midden van de vooras (graden, + = rechts).
        """
        if self.soort == "pure_pursuit":
            doel = lijn_koers + math.degrees(math.atan2(-afwijking_m, max(0.5, lookahead_m)))
            return self.pure_pursuit(doel, heading, lookahead_m)

        if lijn_id != self._lijn:
            self._nieuwe_lijn(lijn_id, leer_id)
        v = max(0.0, snelheid_kmh / 3.6)
        # Integreren alleen als hij rijdt, dicht bij de lijn en ongeveer in de
        # goede richting; anders (oppakken van de lijn) zou hij oplopen.
        if (integreer and v > 0.2 and abs(afwijking_m) < self.i_zone
                and abs(norm180(lijn_koers - heading)) < 20.0):
            stap = min(dt, 0.2)
            self._integraal -= self.k_i * afwijking_m * stap
            self._integraal = max(-self.i_max, min(self.i_max, self._integraal))
            self._i_tijd += stap
            self._i_gem += (self._integraal - self._i_gem) * min(1.0, stap / self.I_GEM_TAU_S)

        koersfout = norm180(lijn_koers - heading)          # + = lijn ligt rechts van de neus
        # Afwijking van de vooras: wijst de neus schuin weg, dan ligt de vooras
        # verder van de lijn dan de achteras.
        e_voor = afwijking_m + self.wielbasis * math.sin(math.radians(-koersfout))
        terug = math.degrees(math.atan2(-self.k * e_voor, self.v_zacht + v))
        hoek = self.k_koers * koersfout + terug - self.k_draai * draaisnelheid_dps + self._integraal
        return self._overnemen("lijn", hoek, dt)

    def volg_boog(self, koers_stuk, afwijking_m, krommingen, afstanden, i, s, snelheid_kmh):
        """
        Op stuk i van een gebogen pad, booglengte s: (koers van het pad,
        afwijking ervan, kromming om nu op te sturen), voor stuur_pad() en
        stuur_achteruit().
        """
        return (pad_koers(koers_stuk, krommingen, afstanden, i, s),
                boog_afwijking(afwijking_m, krommingen, afstanden, i, s),
                kromming_vooruit(krommingen, afstanden, i, s, snelheid_kmh / 3.6, self.insturen_s))

    def _met_bijsturing(self, vooruit, correctie, dt):
        """
        Stuurhoek van de bocht zelf plus de correctie, begrensd. De correctie
        gaat door een licht filter (curve_smoothing_s): de ruis op de
        GNSS-koers liet de stuurmotoren anders 25x per seconde een halve
        graad heen en weer tikken. De bocht zelf komt van het pad en wordt
        niet vertraagd.
        """
        if self._regeling != "boog":
            self._bijsturing = correctie
        elif dt > 0.0:
            self._bijsturing += (correctie - self._bijsturing) * dt / (self.rust_s + dt)
        return self._overnemen("boog", vooruit + self._bijsturing, dt)

    def stuur_pad(self, heading, pad_koers, afwijking_m, kromming, snelheid_kmh, draaisnelheid_dps, dt):
        """
        Stuurhoek om een GEBOGEN pad te volgen (kopakkerbocht, rondje, overgang).

        Drie delen:
          - vooruitsturing: de stuurhoek die bij de bocht van het pad hoort,
            atan(wielbasis x kromming). Die rijdt de boog al zonder dat er
            eerst een fout hoeft te ontstaan. De aanroeper geeft de kromming
            een stukje VOORUIT op het pad: de stuurmotoren hebben tijd nodig
            (ca. 35 graden/s), dus beginnen ze te draaien voordat de bocht er is.
          - Stanley op de raaklijn van het pad: koersfout plus de afwijking
            van de vooras, net als op een rechte baan.
          - demping op de draaisnelheid, maar alleen op het verschil met de
            draaisnelheid die bij de bocht hoort (snelheid x kromming);
            anders werkt de demping de bocht zelf tegen.
        Geen integrator: een bocht duurt daar te kort voor.

        pad_koers   - richting van het pad op de plek van de robot (graden)
        afwijking_m - regelpunt t.o.v. het pad, + = rechts ervan
        kromming    - 1/m, + = het pad buigt naar rechts
        """
        v = max(0.0, snelheid_kmh / 3.6)
        koersfout = norm180(pad_koers - heading)
        e_voor = afwijking_m + self.wielbasis * math.sin(math.radians(-koersfout))
        terug = math.degrees(math.atan2(-self.k * e_voor, self.v_zacht + v))
        vooruit = math.degrees(math.atan(self.wielbasis * kromming))
        draai_pad = math.degrees(v * kromming)
        correctie = self.k_koers * koersfout + terug - self.k_draai * (draaisnelheid_dps - draai_pad)
        return self._met_bijsturing(vooruit, correctie, dt)

    def stuur_achteruit(self, heading, pad_koers, afwijking_m, kromming, dt):
        """
        Stuurhoek om een pad ACHTERUIT te volgen. pad_koers, afwijking_m (+ =
        rechts van het pad) en kromming zijn gezien in de rijrichting.

        De achteras gaat voorop, dus die ligt op het pad zelf: vooruitsturing
        op de kromming, plus terugsturen op afwijking en koersfout zodat hij
        zonder doorschieten naar het pad loopt (kritisch gedempt, over een
        lengte van ACHTERUIT_M). De voorwielen sturen achteruit gespiegeld.
        """
        koersfout = math.radians(norm180(heading + 180.0 - pad_koers))
        l = self.ACHTERUIT_M
        # Ver naast het pad hooguit onder 30 graden erheen, niet er dwars op.
        fout = max(-0.5, min(0.5, afwijking_m / (2.0 * l)))
        k = kromming - 2.0 / l * (fout + koersfout)
        vooruit = -math.degrees(math.atan(self.wielbasis * kromming))
        return self._met_bijsturing(vooruit, -math.degrees(math.atan(self.wielbasis * k)) - vooruit, dt)

    def pure_pursuit(self, doel_peiling, heading, lookahead_m):
        """Stuurhoek naar een punt op 'lookahead_m' meter in richting doel_peiling."""
        alpha = math.radians(norm180(doel_peiling - heading))
        hoek = math.degrees(math.atan2(2.0 * self.wielbasis * math.sin(alpha), max(0.5, lookahead_m)))
        self._regeling, self._laatste = "punt", max(-self.max_hoek, min(self.max_hoek, hoek))
        return self._laatste
