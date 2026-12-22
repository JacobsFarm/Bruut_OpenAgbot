import threading

from app.services.gnss_navigatie import afstand_m, lijn_frame, peiling
from app.services.rijlus import RijLus


class Navigator(RijLus):
    """
    De 'Routeplanner en Chauffeur' van de AgBot.
    Volgt een lijst met GPS-waypoints. Geheel onafhankelijk van
    hardware-specifieke (motor) logica.

    Hij volgt het LIJNSTUK van het vorige punt (bij het eerste punt: de
    startpositie) naar het huidige, met dezelfde LijnRegelaar als de
    AB-banen (Stanley of pure pursuit). Een punt is bereikt binnen de
    aankomstdrempel, of zodra de robot de loodlijn door het punt passeert -
    met RTK hoeft hij er niet exact overheen om door te gaan.
    De regellus loopt op het ritme van de GNSS (25 Hz) en de GnssBewaker
    bepaalt of en hoe hard er gereden wordt.
    """
    def __init__(self, gps_system, vehicle_controller, config):
        super().__init__(gps_system, vehicle_controller, config)

        # Pure Pursuit & Navigatie instellingen
        nav_config = config.get("navigation", {})
        self.lookahead_distance = nav_config.get("lookahead_distance_m", 2.0)
        self.arrival_threshold_inter = nav_config.get("arrival_threshold_intermediate_m", 0.6) # Tussen-waypoints
        self.arrival_threshold_final = nav_config.get("arrival_threshold_final_m", 0.3)        # Laatste waypoint
        
        # Missie status
        self.waypoints = []
        self.current_wp_index = 0
        self.target_speed_kmh = 0.0
        self.mode = self.regelaar.soort
        self.segment_start = None      # (lat, lon) waar het huidige lijnstuk begint
        self.route_nr = 0              # telt per geladen route: de integrator begint dan opnieuw

        self.is_active = False
        self.nav_thread = None
        self.state = "IDLE"            # IDLE | WACHT_OP_GNSS | RIJDEN | KLAAR | FOUT
        self.status_message = "Gestopt"

    def load_route(self, waypoints, speed_kmh):
        """
        Laadt een nieuwe route in.
        :param waypoints: Lijst met dicts [{"lat": 52.1, "lon": 4.1}, ...]
        """
        self.waypoints = waypoints
        self.route_nr += 1
        self.current_wp_index = 0
        self.segment_start = None
        self.target_speed_kmh = speed_kmh
        self.logger.info(f"Route geladen met {len(waypoints)} waypoints. Doelsnelheid: {speed_kmh} km/h")

    def start(self):
        """Start de autonome navigatiemissie langs de geladen waypoints."""
        if not self.waypoints:
            self.state = "FOUT"
            self.status_message = "Geen waypoints geladen"
            self.logger.warning("Kan niet starten: Geen waypoints geladen!")
            return

        if self.is_active:
            self.stop()

        # Start een nieuw logbestand voor deze rit (anders wordt er niets gelogd).
        if self.drive_logger:
            self.drive_logger.start_nieuwe_rit(navigatie_modus="Waypoint_Route")

        self.segment_start = None      # eerste lijnstuk begint waar de robot nu staat
        self.is_active = True
        self.state = "RIJDEN"
        self.status_message = f"Route actief ({len(self.waypoints)} punten)"
        self.nav_thread = threading.Thread(target=self._navigation_loop, daemon=True)
        self.nav_thread.start()
        self.logger.info("Autonome navigatie GESTART.")

    def stop(self):
        """Stopt de navigatie direct en zet het voertuig veilig stil."""
        self.is_active = False
        if self.nav_thread and self.nav_thread.is_alive():
            self.nav_thread.join(timeout=1.0)

        # Laat de spieren direct stoppen
        self.vehicle.stop()
        if self.drive_logger:
            self.drive_logger.stop_log()
        if self.state not in ("KLAAR", "FOUT"):
            self.state = "IDLE"
            self.status_message = "Gestopt"
        self.logger.info("Navigatie GESTOPT. Voertuig staat stil.")

    def _navigation_loop(self):
        """
        De hoofd-regellus, op het ritme van de GNSS (25 Hz). Berekent continu
        de positie, het volgende doel en de benodigde stuurcorrectie.
        """
        try:
            self._run_loop()
        except Exception as e:
            # Een onafgevangen fout zou de (daemon) thread stil laten sterven:
            # geen rijden, geen logging, geen melding. Hier maken we hem zichtbaar.
            self.state = "FOUT"
            self.status_message = f"Navigatiefout: {e}"
            self.logger.exception(f"Onverwachte fout in navigatie-lus: {e}")
        finally:
            self.is_active = False
            self.vehicle.stop()
            if self.drive_logger:
                self.drive_logger.stop_log()

    def _run_loop(self):
        self._begin_lus()
        while self.is_active and self.current_wp_index < len(self.waypoints):
            self._wacht_op_meting()

            # 0. Aandrijving en geofence in orde?
            reden = self._stopreden()
            if reden:
                self.state = "FOUT"
                self.status_message = f"Gestopt - {reden}"
                self.logger.error(f"Navigatie gestopt, {reden}")
                break

            # 1. Nieuwste GNSS-meting, en mag daarop gereden worden? Voor het
            #    laatste punt remt hij op tijd af tot de aankomstdrempel.
            curr_pos = self.gps.get_current_position()
            target_wp = self.waypoints[self.current_wp_index]
            is_last_wp = (self.current_wp_index == len(self.waypoints) - 1)
            distance = afstand_m(curr_pos["lat"], curr_pos["lon"], target_wp["lat"], target_wp["lon"])
            gevraagd = self.target_speed_kmh
            if is_last_wp:
                gevraagd = min(gevraagd, max(0.5, self._remgrens_kmh(distance - self.arrival_threshold_final)))
            snelheid, melding = self.bewaker.beoordeel(curr_pos, gevraagd)
            if snelheid <= 0.0:
                if self.state != "WACHT_OP_GNSS":
                    self.logger.warning(f"Navigatie wacht: {melding}")
                self.state = "WACHT_OP_GNSS"
                self.status_message = melding
                self.vehicle.stilstaan()
                continue

            self.state = "RIJDEN"

            curr_lat = curr_pos["lat"]
            curr_lon = curr_pos["lon"]
            curr_heading = curr_pos["heading"]
            if self.segment_start is None:
                self.segment_start = (curr_lat, curr_lon)

            # 2. Huidig lijnstuk: van segment_start naar het doelpunt
            start_lat, start_lon = self.segment_start
            lengte = afstand_m(start_lat, start_lon, target_wp["lat"], target_wp["lon"])
            if lengte < 0.5:
                # Punt ligt op het vorige (of op de startplek): koers recht naar het punt.
                lijn_koers = peiling(curr_lat, curr_lon, target_wp["lat"], target_wp["lon"])
                langs, afwijking = 0.0, 0.0
            else:
                lijn_koers = peiling(start_lat, start_lon, target_wp["lat"], target_wp["lon"])
                langs, afwijking = lijn_frame(curr_lat, curr_lon, start_lat, start_lon, lijn_koers)

            # 3. Aangekomen: binnen de drempel, of de loodlijn door het punt gepasseerd
            threshold = self.arrival_threshold_final if is_last_wp else self.arrival_threshold_inter
            gepasseerd = lengte >= 0.5 and langs >= lengte
            if distance <= threshold or gepasseerd:
                self.logger.info(
                    f"Waypoint {self.current_wp_index} bereikt (afstand {distance:.2f} m"
                    f"{', loodlijn gepasseerd' if gepasseerd and distance > threshold else ''})."
                )
                self.segment_start = (target_wp["lat"], target_wp["lon"])
                self.current_wp_index += 1
                if self.current_wp_index >= len(self.waypoints):
                    self.state = "KLAAR"
                    self.status_message = "Eindbestemming bereikt"
                    self.logger.info("🏁 Eindbestemming bereikt! Missie voltooid.")
                    break # Verlaat de loop, we zijn klaar!
                continue # Direct doorrekenen naar volgende waypoint

            # 4. Stuurhoek met de LijnRegelaar (Stanley of pure pursuit)
            final_steering_angle = self.regelaar.stuur(
                curr_heading, lijn_koers, afwijking, curr_pos.get("speed_kmh", 0.0),
                curr_pos.get("draaisnelheid_dps", 0.0), self.lookahead_distance,
                lijn_id=(self.route_nr, self.current_wp_index), dt=self._dt
            )

            # 5. STUUR HET VOERTUIG AAN
            # De VehicleController handelt het differentieel, smoothing en anti-stall af.
            self.vehicle.drive(snelheid, final_steering_angle, timeout_s=self.vehicle.nav_timeout_s)
            self.status_message = (
                f"Naar punt {self.current_wp_index + 1}/{len(self.waypoints)}: nog {distance:.1f} m, "
                f"afwijking {afwijking:+.2f} m" + (f" | {melding}" if melding else "")
            )

            # 6. LOGGING
            self._log(curr_pos, self.mode, self.current_wp_index, lijn_koers, final_steering_angle, snelheid,
                      distance, self.lookahead_distance, afwijking, self.regelaar.soort)

        # Afronden (stoppen, logbestand afsluiten) gebeurt in _navigation_loop().
