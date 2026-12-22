import time
import math
import logging
import threading

# Importeer de hardware-modules (pas de paden aan als jouw mappenstructuur iets anders heet)
from app.hardware.batterylabs_can import state_name
from app.hardware.motor_logic import MotorController
from app.hardware.stepper_logic import StepperSteering
from app.services.aandrijf_log import AandrijfLog, gnss_velden

class VehicleController:
    """
    De 'Spieren' van de AgBot: twee gestuurde voorwielen (stappenmotoren,
    Ackermann) en twee aangedreven achterwielen (VESC's over CAN).

    Een regellus op 50 Hz maakt van de gevraagde snelheid en stuurhoek een
    eRPM per achterwiel:

      * Elektronisch differentieel, exact uit de stuurgeometrie. Een VESC houdt
        zijn toerental vast in plaats van een gashendel te volgen. Krijgen beide
        wielen in een bocht hetzelfde toerental, dan vechten ze via de grond
        tegen elkaar: schuren, extra stroom, en de neus duwt de bocht uit.
      * Optrekken en afremmen gebeurt op de snelheid van het midden van de
        achteras, met één factor voor beide wielen. Zo blijft de verhouding
        tussen de wielen - de bocht - ook tijdens het optrekken kloppen.
      * Wat niet kan, lossen we op door beide wielen samen te schalen: onder
        min_erpm draait een wiel niet en boven max_erpm mag het niet. De bocht
        blijft gelijk, de snelheid past zich aan.
    """
    # Gemeten eRPM vanaf waar een wiel 'rolt' (rijden begint bij min_erpm, 900)
    ERPM_ROLT = 200

    def __init__(self, config):
        self.logger = logging.getLogger(__name__)

        # 1. Hardware Initialisatie
        self.motor_controller = MotorController(config)
        self.stepper_steering = StepperSteering(config)

        # 2. Voertuig Afmetingen
        vehicle_cfg = config.get("vehicle", {})
        self.wheelbase = vehicle_cfg.get("wheelbase_m", 1.2)
        self.track_width = vehicle_cfg.get("track_width_m", 1.0)
        self.max_steer_angle = config.get("steering", {}).get("max_angle_degrees", 45.0)

        # max_angle_degrees is de limiet van een WIEL. Het binnenste wiel staat
        # bij Ackermann altijd scherper dan het virtuele midden, dus de grootste
        # bruikbare middenhoek ligt lager. Zonder deze afleiding zou het
        # binnenwiel afgekapt worden en klopt de Ackermann-verhouding niet meer.
        self.max_center_angle = self._max_center_angle()

        # 3. Rijgedrag. differential_gain 1.0 = exact volgens de geometrie,
        #    0.0 = beide achterwielen gekoppeld op hetzelfde toerental.
        self.differential_gain = min(2.0, max(0.0, vehicle_cfg.get("differential_gain", 1.0)))
        self.accel_mps2 = vehicle_cfg.get("accel_mps2", 0.5)
        self.decel_mps2 = vehicle_cfg.get("decel_mps2", 0.8)
        # Dodemansknop voor handbediening, zie drive().
        self.manual_timeout_s = vehicle_cfg.get("manual_timeout_s", 1.5)
        # Dezelfde dodemansknop voor de navigators: ze sturen op het ritme van
        # de GNSS (25 Hz). Blijft een navigator hangen (schijf vol, deadlock)
        # zonder te crashen, dan remt de robot na deze tijd af in plaats van
        # op zijn laatste commando door te rijden.
        self.nav_timeout_s = vehicle_cfg.get("nav_timeout_s", 1.0)
        # Zonder stuur niet rijden (stuur-Arduino stil of niet verbonden).
        # False = toch rijden, bv. om de aandrijving op bokken te testen.
        self.steering_fault_stops = bool(config.get("steering", {}).get("fault_stops_drive", True))

        # 4. Doel (gezet door drive()) en wat de regellus nu werkelijk vraagt,
        #    beide als snelheid van het midden van de achteras in m/s. Het doel
        #    is één tuple, zodat de regellus nooit een half bijgewerkt doel leest.
        self._target = (0.0, 0.0, None)   # (m/s, middenhoek in graden, deadline)
        self._speed = 0.0
        self._lock = threading.Lock()

        # 4b. Geofence: een functie die een Poort geeft (vooruit, achteruit,
        #     reden, max_kmh), zie app/services/geofence.py. Zit in de regellus
        #     en geldt dus voor ALLES wat rijdt: navigators en handbediening.
        self.rij_poort = None
        self._blokkade = None            # waarom de laatste rijopdracht geweigerd is

        # 4c. Aandrijflog: elke tik van de regellus een regel (zie aandrijf_log.py).
        #     _diag vult _control_step, _log_tik schrijft hem weg en zoekt de
        #     overgangen die als gebeurtenis in de log komen.
        self.aandrijf_log = AandrijfLog(rate_hz=self.motor_controller.rate_hz)
        self.gps_bron = None            # functie die de RTK-positie geeft, zie app/__init__.py
        self._bron = "navigatie"
        self._stuur_gevraagd = (0.0, 0.0)
        self._diag = {}
        self._vorig = {}
        self._resttijd_min = None      # eens per seconde bijgewerkt in _log_tik
        self._volgende_resttijd = 0.0
        self._wielvenster = {}
        self._wieltoestand = {}

        # 5. Start de regellus
        self.running = True
        self.control_thread = threading.Thread(target=self._control_loop, daemon=True)
        self.control_thread.start()

        self.logger.info(
            f"VehicleController succesvol opgestart gekoppeld aan config.json. "
            f"Wiellimiet {self.max_steer_angle:.1f}° komt neer op maximaal "
            f"{self.max_center_angle:.1f}° middenhoek."
        )

    def _max_center_angle(self):
        """
        Grootste stuurhoek van het virtuele midden waarbij het binnenste
        voorwiel nog net binnen max_steer_angle blijft.
        """
        tangens = math.tan(math.radians(self.max_steer_angle))
        if tangens <= 1e-6:
            return self.max_steer_angle
        radius = self.wheelbase / tangens + (self.track_width / 2.0)
        return math.degrees(math.atan(self.wheelbase / radius))

    def drive(self, speed_kmh, angle_degrees, allow_reverse=False, timeout_s=None, bron="navigatie"):
        """
        Het hoofdcommando voor navigatie en handmatige besturing.

        speed_kmh is de snelheid van het midden van de achteras. Negatief is
        achteruit en wordt alleen uitgevoerd met allow_reverse=True: handmatig
        rijden mag achteruit, en de missievolger in segmenten met richting
        achteruit (hoek steken); de andere navigators rijden alleen vooruit.

        timeout_s maakt er een dodemansknop van: komt er binnen die tijd geen
        nieuw commando, dan remt hij af tot stilstand. De handbediening geeft
        die mee (wifi weg, telefoon op slot), en de navigators ook.
        """
        # Rekenfout of onzin over het netwerk (NaN, oneindig): elke vergelijking
        # daarmee is onwaar, dus geen enkele grens hieronder zou hem stoppen.
        if not (math.isfinite(speed_kmh) and math.isfinite(angle_degrees)):
            self.logger.error(f"Ongeldig rijcommando ({speed_kmh} km/h, {angle_degrees} graden): stilstaan.")
            speed_kmh, angle_degrees = 0.0, self._target[1]

        # 0. Begrens de gevraagde middenhoek. Doen we dit niet, dan kapt de
        #    stuurmodule straks alleen het binnenwiel af en staan de twee
        #    voorwielen niet meer in de juiste Ackermann-verhouding.
        angle_degrees = max(-self.max_center_angle, min(self.max_center_angle, angle_degrees))

        # 1. Stuur de twee voorwielen aan, elk onder zijn eigen Ackermann-hoek
        hoek_links, hoek_rechts = self._calculate_ackermann_steering(angle_degrees)
        self._stuur_gevraagd = (hoek_links, hoek_rechts)
        self.stepper_steering.set_angles(hoek_links, hoek_rechts)

        # 2. Snelheid vastleggen; de regellus rampt ernaartoe.
        if speed_kmh < 0 and not allow_reverse:
            speed_kmh = 0.0
        if abs(speed_kmh) < 0.1:
            speed_kmh = 0.0
        deadline = None if timeout_s is None else time.monotonic() + timeout_s
        self._bron = bron
        self._target = (speed_kmh / 3.6, angle_degrees, deadline)

        self.logger.debug(
            f"Stuur: {angle_degrees:.1f}° (wiel L:{hoek_links:.1f}° R:{hoek_rechts:.1f}°) | "
            f"Doel: {speed_kmh:.2f} km/h"
        )

    def stilstaan(self):
        """
        Afremmen tot stilstand met het stuur in de stand van nu. Recht zetten
        (drive(0, 0)) trekt de robot uit de bocht zolang hij nog uitrolt.
        """
        self.drive(0.0, self._target[1])

    def stop(self):
        """Noodstop: Direct stoppen, negeer de vloeiende overgang."""
        with self._lock:
            self._target = (0.0, self._target[1], None)
            self._speed = 0.0
            self.motor_controller.stop()
        self.aandrijf_log.gebeurtenis("noodstop")
        self.logger.warning("VOERTUIG NOODSTOP GEACTIVEERD.")

    @property
    def steering_fault(self):
        """Waarom er niet gestuurd kan worden (stuur-Arduino stil of niet verbonden), of None."""
        return self.stepper_steering.fault

    @property
    def drive_fault(self):
        """
        Waarom er niet gereden wordt, of None: de aandrijving (CAN weg,
        VESC-fout, stall) of het stuur. Een robot die niet kan sturen mag ook
        niet rijden; de navigators beeindigen hierop hun missie.
        """
        fout = self.motor_controller.fault
        if fout is None and self.motor_controller.guard.stop:
            fout = f"accu: {self.motor_controller.guard.stop}"
        if fout is None and self.steering_fault_stops:
            stuur = self.stepper_steering.fault
            if stuur is not None:
                fout = f"stuur: {stuur}"
        return fout

    def blokkade(self, richting=1):
        """
        Waarom er nu niet vooruit (richting 1) of achteruit (-1) gereden mag
        worden (geofence), of None. De navigators beeindigen hierop hun
        missie, net als bij een drive_fault.
        """
        if self.rij_poort is None:
            return None
        poort = self.rij_poort()
        open_ = poort.achteruit if richting < 0 else poort.vooruit
        return None if open_ else f"geofence: {poort.reden}"

    def reset_drive_faults(self):
        """Vrijgeven na een stall of oververhitting. Hij blijft staan tot het volgende commando."""
        with self._lock:
            self._target = (0.0, self._target[1], None)
            self._speed = 0.0
            self.motor_controller.reset_faults()

    def kromming(self):
        """
        Kromming (1/m, positief = naar rechts) van de bocht die de gevraagde
        stuurhoek nu oplevert: tan(middenhoek) / wielbasis. De GNSS-laag
        gebruikt dit om een gat in de heading te overbruggen (fietsmodel).
        Neemt geen lock: wordt vanuit de GNSS-thread aangeroepen.
        """
        return math.tan(math.radians(self._target[1])) / self.wheelbase

    def _turning_radius(self, angle_degrees):
        """
        Draaistraal van het midden van de ACHTERAS (fietsmodel): het draaipunt
        ligt op het verlengde van de achteras.

        Positief = bocht naar RECHTS, gemeten naar rechts vanaf het voertuig.
        Dat is de conventie van de hele rest van het systeem: de navigators
        rekenen alpha = doelpeiling - koers in kompasgraden (doel naar rechts
        geeft een positieve hoek) en de frontend labelt positief als 'Rechts'.

        Geeft None terug bij rechtuit rijden.
        """
        tangens = math.tan(math.radians(angle_degrees))
        if abs(tangens) < 1e-6:
            return None
        return self.wheelbase / tangens

    def _calculate_ackermann_steering(self, angle_degrees):
        """
        Zet de gevraagde stuurhoek van het virtuele midden om naar een aparte
        hoek per voorwiel.

        Het binnenste wiel draait een kleinere cirkel en moet dus scherper
        staan dan het buitenste. Krijgen beide wielen dezelfde hoek, dan
        vechten ze via de grond tegen elkaar: dat schuurt de banden en belast
        de tandwielkasten permanent.
        """
        radius = self._turning_radius(angle_degrees)
        if radius is None:
            return angle_degrees, angle_degrees  # rechtuit, beide wielen gelijk

        half_track = self.track_width / 2.0

        # Ligt het draaipunt binnen de spoorbreedte, dan klapt de meetkunde om
        # en zou het binnenwiel de andere kant op sturen. Met de standaardlimiet
        # kan dat niet gebeuren, maar we vangen het af in plaats van een
        # verkeerd teken door te laten.
        if abs(radius) <= half_track:
            limiet = math.copysign(self.max_steer_angle, angle_degrees)
            self.logger.warning(
                f"Draaistraal ({radius:.2f} m) valt binnen de spoorbreedte. "
                f"Stuuruitslag begrensd op {limiet:.1f}°."
            )
            return limiet, limiet

        # Positieve hoek = bocht naar rechts, dus dan is het RECHTER wiel het
        # binnenste en moet dat scherper staan. Bij een linkse bocht wordt de
        # straal negatief en draait de verhouding vanzelf om.
        hoek_rechts = math.degrees(math.atan(self.wheelbase / (radius - half_track)))
        hoek_links = math.degrees(math.atan(self.wheelbase / (radius + half_track)))
        return hoek_links, hoek_rechts

    def _wheel_factors(self, angle_degrees):
        """
        Snelheid van elk achterwiel als factor van het midden van de achteras.

        Het binnenwiel loopt een cirkel met straal R - spoor/2, het buitenwiel
        R + spoor/2, met R = wielbasis / tan(middenhoek):
            v_links  = v * (1 + spoor / 2R)
            v_rechts = v * (1 - spoor / 2R)
        Positieve hoek = bocht naar rechts, dan loopt rechts binnen. Dezelfde
        factoren gelden achteruit. differential_gain schaalt het verschil.
        """
        kromming = math.tan(math.radians(angle_degrees)) / self.wheelbase  # 1/R
        half = self.differential_gain * kromming * self.track_width / 2.0
        return max(0.0, 1.0 + half), max(0.0, 1.0 - half)

    def _center_speed_range(self, target, factor_links, factor_rechts):
        """
        Kleinste en grootste snelheid van het midden van de achteras (m/s)
        waarbij BEIDE wielen tussen min_erpm en max_erpm blijven. Beide wielen
        schalen met dezelfde factor mee, dus de bocht verandert daarbij niet.
        """
        motors = self.motor_controller
        max_erpm = motors.max_erpm if target >= 0 else motors.max_erpm_reverse
        hoog, laag = max(factor_links, factor_rechts), min(factor_links, factor_rechts)
        v_max = max_erpm / motors.erpm_per_mps / hoog
        v_min = motors.min_erpm / motors.erpm_per_mps / laag if laag > 0 else v_max
        return min(v_min, v_max), v_max

    @staticmethod
    def _step(value, target, max_step):
        if abs(target - value) <= max_step:
            return target
        return value + math.copysign(max_step, target - value)

    def _forget(self, snapshot):
        """Doel naar stilstand, tenzij drive() intussen al een nieuw doel neerzette."""
        if self._target is snapshot:
            self._target = (0.0, snapshot[1], None)

    def _control_step(self, dt):
        motors = self.motor_controller
        snapshot = self._target
        target, angle, deadline = snapshot
        diag = self._diag = {"Doel_kmh": target * 3.6, "Doel_hoek_deg": angle, "Bron": self._bron,
                             "ERPM_Berekend_L": 0, "ERPM_Berekend_R": 0}
        # Rolt hij? Dan is laden terugwinnen (bergaf), geen lader. Alleen de
        # echte snelheid telt, niet het doel: met de lader eraan mag een nieuw
        # rijcommando de stop niet opheffen.
        rolt = self._speed != 0.0 or any(
            abs(w.node.erpm) >= self.ERPM_ROLT for w in (motors.left, motors.right))
        guard = motors.guard.update(moving=rolt)
        diag["Accu_factor"] = round(guard.factor, 2)

        # Geblokkeerd (verbinding weg, VESC-fout, vastgelopen wiel, stuur
        # antwoordt niet): stilstaan en het doel vergeten. Na herstel rijdt
        # hij pas weer op een nieuw commando, niet vanzelf op het laatste.
        if self.drive_fault is not None:
            self._speed = 0.0
            self._forget(snapshot)
            motors.command(0, 0, dt)
            return

        # Dodemansknop: de handbediening is stil gevallen, of een navigator
        # stuurt niet meer.
        if deadline is not None and time.monotonic() > deadline:
            if target != 0.0:
                self.logger.warning("Geen rijcommando meer ontvangen (dodemansknop): afremmen tot stilstand.")
                self.aandrijf_log.gebeurtenis(
                    f"dodemansknop: geen commando meer van {self._bron}, afremmen vanaf {target * 3.6:.1f} km/h")
            diag["Dodemansknop"] = True
            self._forget(snapshot)
            target = 0.0

        # Geofence. Is de richting waarin hij rijdt of wil rijden dicht, dan
        # direct stilstaan (geen ramp: de bewaking kijkt maar een remweg
        # vooruit) en het doel vergeten. De andere richting blijft open, zodat
        # je er met de hand weer uit kunt.
        if self.rij_poort is not None:
            poort = self.rij_poort()
            richting = target if target != 0.0 else self._speed
            if (richting > 0 and not poort.vooruit) or (richting < 0 and not poort.achteruit):
                if self._blokkade != poort.reden:
                    self._blokkade = poort.reden
                    self.logger.warning(f"Geofence houdt de robot tegen: {poort.reden}")
                self._speed = 0.0
                self._forget(snapshot)
                motors.command(0, 0, dt)
                return
            if richting != 0.0:
                self._blokkade = None
            if poort.max_kmh is not None and abs(target) > poort.max_kmh / 3.6:
                target = math.copysign(poort.max_kmh / 3.6, target)

        # Accu: rustiger rijden als de stroom in de buurt komt van wat de accu
        # nu toestaat (38F), of bij een bijna lege accu. De ramp remt vanzelf af.
        if guard.factor < 0.999 and target != 0.0:
            cap = guard.factor * motors.max_erpm / motors.erpm_per_mps
            if abs(target) > cap:
                target = math.copysign(cap, target)

        factor_links, factor_rechts = self._wheel_factors(angle)
        v_min, v_max = self._center_speed_range(target, factor_links, factor_rechts)
        diag.update(Factor_L=factor_links, Factor_R=factor_rechts, Min_kmh=v_min * 3.6)
        if target != 0.0:
            target = math.copysign(min(max(abs(target), v_min), v_max), target)

        speed = self._speed
        if speed != 0.0 and (target == 0.0 or (speed > 0) != (target > 0)):
            # Stoppen of van richting wisselen: eerst afremmen. Onder de dode
            # zone valt hij in één keer stil; die snelheden bestaan niet.
            speed = self._step(speed, 0.0, self.decel_mps2 * dt)
            if abs(speed) < v_min:
                speed = 0.0
        elif speed == 0.0 and target != 0.0:
            # Wegrijden: in één keer over de dode zone naar de laagste snelheid.
            speed = math.copysign(v_min, target)
        elif target != 0.0:
            rate = self.accel_mps2 if abs(target) > abs(speed) else self.decel_mps2
            speed = self._step(speed, target, rate * dt)
            # Is de bocht intussen veranderd, dan binnen het haalbare blijven.
            speed = math.copysign(min(max(abs(speed), v_min), v_max), speed)
        self._speed = speed

        erpm_links = speed * factor_links * motors.erpm_per_mps
        erpm_rechts = speed * factor_rechts * motors.erpm_per_mps
        diag.update(ERPM_Berekend_L=round(erpm_links), ERPM_Berekend_R=round(erpm_rechts))
        motors.command(erpm_links, erpm_rechts, dt)

    def _control_loop(self):
        """
        Achtergrondproces (thread) op send_rate_hz. Zendt ook bij stilstand:
        die frames zijn de levenslijn van de VESC's. Sterft deze lus, dan
        stoppen de frames en zetten beide VESC's zichzelf uit na hun timeout.
        """
        interval = 1.0 / self.motor_controller.rate_hz
        last = time.monotonic()
        last_error_log = 0.0
        while self.running:
            start = time.monotonic()
            dt, last = min(start - last, 0.2), start
            try:
                with self._lock:
                    self._control_step(dt)
            except Exception as e:
                # Doorlopen, maar de log niet elke 20 ms vullen.
                if start - last_error_log > 5.0:
                    last_error_log = start
                    self.logger.exception(f"Fout in de regellus: {e}")
            # De aandrijflog mag de regellus nooit stilzetten.
            try:
                self._log_tik(start)
            except Exception as e:
                if start - last_error_log > 5.0:
                    last_error_log = start
                    self.logger.exception(f"Fout in de aandrijflog: {e}")
            time.sleep(max(0.001, interval - (time.monotonic() - start)))

    # Wielbewaking voor de aandrijflog, over een venster van VENSTER_S waarin
    # hetzelfde (niet-nul) toerental gestuurd wordt:
    # het wiel 'hapert' als het gemiddeld minder dan LOS_FRACTIE van het
    # gestuurde haalt (komt niet los) of als het gemeten toerental over meer
    # dan PENDEL_FRACTIE ervan slingert (pendelt, bv. 440-1230 bij 900).
    # Eén melding per keer dat het begint, en een melding als het weer rustig loopt.
    # Precies het trillen bij lage toeren; de stall-beveiliging kijkt pas bij hoge stroom.
    VENSTER_S = 1.0
    LOS_FRACTIE = 0.5
    PENDEL_FRACTIE = 0.4

    def _bewaak_wiel(self, key, wiel, online, now):
        node = wiel.node
        venster = self._wielvenster.setdefault(key, [])
        cmd = wiel.erpm_cmd
        if not online or cmd == 0 or (venster and venster[-1][1] != cmd):
            venster.clear()
        if online and cmd != 0:
            venster.append((now, cmd, node.erpm))
        while venster and now - venster[0][0] > self.VENSTER_S:
            venster.pop(0)

        toestand = None
        if venster and now - venster[0][0] >= self.VENSTER_S * 0.9:
            gemeten = [abs(e) for _, _, e in venster]
            gem, laag, hoog = sum(gemeten) / len(gemeten), min(gemeten), max(gemeten)
            if gem < self.LOS_FRACTIE * abs(cmd) or hoog - laag > self.PENDEL_FRACTIE * abs(cmd):
                toestand = ("hapert", f"{cmd} eRPM gestuurd, gemeten {laag:.0f}-{hoog:.0f} "
                                      f"(gemiddeld {gem:.0f})")
        elif venster:
            toestand = self._wieltoestand.get(key)   # venster nog niet vol: niets veranderen

        vorig = self._wieltoestand.get(key)
        naam = (toestand or (None,))[0]
        if naam != (vorig or (None,))[0]:
            if toestand:
                self.aandrijf_log.gebeurtenis(
                    f"wiel {node.name} {toestand[0]}: {toestand[1]}, {node.motor_current:.1f} A")
            elif vorig and venster:
                self.aandrijf_log.gebeurtenis(f"wiel {node.name} draait weer rustig ({node.erpm} eRPM)")
        self._wieltoestand[key] = toestand

    def _log_tik(self, now):
        """Eén regel voor de aandrijflog, plus de overgangen als gebeurtenis."""
        motors = self.motor_controller
        log = self.aandrijf_log
        d = dict(self._diag)
        d["Gerampt_kmh"] = self._speed * 3.6

        for key, kant in (("left", "L"), ("right", "R")):
            wiel = getattr(motors, key)
            node = wiel.node
            online = motors._online(node, now)
            d[f"ERPM_Verstuurd_{kant}"] = wiel.erpm_cmd
            d[f"ERPM_Gemeten_{kant}"] = node.erpm
            d[f"Motorstroom_{kant}_A"] = node.motor_current
            d[f"Duty_{kant}"] = node.duty
            d[f"Temp_FET_{kant}_C"] = node.temp_fet
            d[f"Online_{kant}"] = online
            d[f"Leeftijd_{kant}_ms"] = None if node.last_rx is None else round((now - node.last_rx) * 1000)
            d[f"Foutcode_{kant}"] = motors._fault_code(node, now)

            # Overgangen per wiel
            boots = node.boots
            if boots != self._vorig.get(f"boots_{key}", boots):
                log.gebeurtenis(f"VESC {node.name} (ID {node.id}) is herstart")
            self._vorig[f"boots_{key}"] = boots

            self._bewaak_wiel(key, wiel, online, now)

        accu = motors.battery_voltage()
        d["Accu_V"] = accu
        d["Accustroom_A"] = sum(w.node.input_current for w in (motors.left, motors.right)
                                if motors._online(w.node, now))
        bms = motors.bms
        bms_online = bms.online(now)
        d["Accu_online"] = bms_online
        if bms_online:
            d["Accu_V"] = bms.voltage
            d["Accu_pct"] = bms.soc
            d["Accu_stroom_pak_A"] = bms.current_a(now)
            d["Accu_temp_C"] = bms.temp_max
            d["Accu_toestand"] = state_name(bms.state)
            d["Accu_max_ontladen_A"] = bms.max_discharge_a
            d["Pak_W"] = bms.power_w(now)
            d["Pak_verbruikt_Wh"] = bms.used_wh - bms.charged_wh
            if d["Pak_W"] is not None and bms.voltage is not None:
                d["Overig_W"] = d["Pak_W"] - (d["Accustroom_A"] or 0.0) * bms.voltage
            if now >= self._volgende_resttijd:
                self._volgende_resttijd = now + 1.0
                self._resttijd_min = motors.battery_status()["pack"]["runtime_min"]
            d["Resttijd_min"] = self._resttijd_min
        accu_tekst = (state_name(bms.state) if bms_online
                      else "stuurt geen CAN-data meer" if bms.last_rx is not None else None)
        d["CAN_TX_fouten"] = motors.bus.tx_errors
        d["Stuur_L_deg"], d["Stuur_R_deg"] = self._stuur_gevraagd
        d["Stuurfout"] = self.steering_fault
        fout = self.drive_fault
        d["Aandrijffout"] = fout
        d["Geofence"] = self._blokkade
        if self.gps_bron is not None:
            try:
                d.update(gnss_velden(self.gps_bron()))
            except Exception as e:
                d["Fix_Soort"] = f"fout: {e}"   # de rest van de regel toch bewaren

        # Overgangen voor het hele voertuig
        for sleutel, waarde, aan, uit in (
            ("fout", fout, "aandrijving geblokkeerd: {}", "aandrijving weer vrij"),
            ("geofence", self._blokkade, "geofence houdt tegen: {}", "geofence weer vrij"),
            ("bron", self._bron, "bestuurd door: {}", None),
            ("accu", accu_tekst, "accu: {}", None),
            ("accu_bewaking", self._accu_bewaking_tekst(), "accubewaking: {}", "accubewaking: weer normaal"),
        ):
            if sleutel not in self._vorig:
                self._vorig[sleutel] = waarde
                if waarde and sleutel == "fout":
                    log.gebeurtenis(aan.format(waarde))
                continue
            if waarde != self._vorig[sleutel]:
                if waarde:
                    log.gebeurtenis(aan.format(waarde))
                elif uit:
                    log.gebeurtenis(uit)
                self._vorig[sleutel] = waarde

        # Nieuwe accumeldingen (bijna leeg, stroom loopt op, kou): één keer melden
        nu_meldingen = set(motors.guard.warnings)
        for tekst in nu_meldingen - self._vorig.get("accu_meldingen", set()):
            log.gebeurtenis(f"accu let op: {tekst}")
            self.logger.warning(f"Accu: {tekst}")
        self._vorig["accu_meldingen"] = nu_meldingen

        log.regel(d)

    def _accu_bewaking_tekst(self):
        g = self.motor_controller.guard
        if g.stop:
            return f"stop, {g.stop}"
        if g.derate_reason:
            return f"afremmen, {g.derate_reason.split(' ')[0]}"   # alleen de soort, niet elk getal
        return None

    def status(self):
        """Alle aandrijfdata voor /api/motors: VESC-telemetrie plus de rijopdracht."""
        status = self.motor_controller.status()
        target, angle, deadline = self._target
        factor_links, factor_rechts = self._wheel_factors(angle)
        status["drive"] = {
            "target_kmh": round(target * 3.6, 2),
            "speed_kmh": round(self._speed * 3.6, 2),
            "angle_degrees": round(angle, 2),
            "wheel_factor": {"left": round(factor_links, 3), "right": round(factor_rechts, 3)},
            "differential_gain": self.differential_gain,
            "accel_mps2": self.accel_mps2,
            "decel_mps2": self.decel_mps2,
            "manual_timeout_s": self.manual_timeout_s,
            "deadman_active": deadline is not None,
            "geofence": self._blokkade,
        }
        # Het stuur hoort bij 'waarom rijdt hij niet': zelfde veld als een
        # VESC-fout, zodat de webinterface het op elk tabblad laat zien.
        status["steering_fault"] = self.steering_fault
        if status["fault"] is None:
            status["fault"] = self.drive_fault
        return status

    def log_snapshot(self):
        """Aandrijfkolommen voor de ritlog."""
        return self.motor_controller.log_snapshot()

    def shutdown(self):
        """Veilig afsluiten van de regellus, de CAN-bus en de stuur-Arduino."""
        self.stop()
        self.running = False
        if self.control_thread.is_alive():
            self.control_thread.join(timeout=1.0)
        self.motor_controller.close()
        self.stepper_steering.close()
        self.aandrijf_log.close()
