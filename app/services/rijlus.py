"""
Wat elke navigator (waypoints, AB-banen, veldmissie) per regelstap hetzelfde
doet: wachten op een nieuwe GNSS-meting, kijken of er nog gereden mag worden,
op tijd afremmen, en de ritlog bijhouden.
"""
import logging
import math
import time

from app.services.gnss_navigatie import GnssBewaker, LijnRegelaar, norm180
from app.services.logger import DriveLogger


class RijLus:
    def __init__(self, gps_system, vehicle_controller, config):
        self.logger = logging.getLogger(type(self).__module__)
        self.drive_logger = DriveLogger()
        self.gps = gps_system
        self.vehicle = vehicle_controller

        vehicle_cfg = config.get("vehicle", {})
        self.wheelbase = vehicle_cfg.get("wheelbase_m", 1.2)
        # Grootste stuurhoek van het virtuele midden van de vooras. Dit is NIET
        # de wiellimiet uit de config: het binnenste voorwiel staat bij Ackermann
        # scherper dan het midden. De VehicleController leidt hem af uit
        # wielbasis en spoorbreedte.
        self.max_angle = vehicle_controller.max_center_angle
        # Iets rustiger afremmen dan de aandrijving kan, zodat hij het ook haalt.
        self.rem_mps2 = 0.8 * float(vehicle_cfg.get("decel_mps2", 0.8))

        self.bewaker = GnssBewaker(config)
        self.regelaar = LijnRegelaar(config, self.wheelbase, self.max_angle)

        self._epoch = -1
        self._klok = 0.0
        self._dt = 0.04                  # werkelijke tijd sinds de vorige regelstap

    def _begin_lus(self):
        self._epoch = -1
        self._klok = time.perf_counter()
        self.regelaar.begin()

    def _wacht_op_meting(self):
        """
        Wacht op de volgende meting (25 Hz) en zet _dt. Komt er 0.1 s niets,
        dan toch een rondje: de GnssBewaker zet hem dan stil. De klok is
        monotoon: verspringt de systeemtijd (NTP), dan merkt de regeling er niets van.
        """
        self._epoch = self.gps.wacht_op_epoch(self._epoch, timeout=0.1)
        nu = time.perf_counter()
        self._dt, self._klok = nu - self._klok, nu

    def _stopreden(self, richting=1):
        """
        Waarom de missie moet stoppen, of None: de aandrijving (CAN weg, een
        VESC-fout, een vastgelopen wiel, het stuur) of de geofence in de
        rijrichting. Opnieuw rijden gaat via een nieuwe start.
        """
        fout = self.vehicle.drive_fault
        return f"aandrijving: {fout}" if fout else self.vehicle.blokkade(richting)

    def _remgrens_kmh(self, afstand_m, eind_kmh=0.0):
        """Hoogste snelheid waarmee hij over afstand_m nog tot eind_kmh kan afremmen."""
        return 3.6 * math.sqrt((eind_kmh / 3.6) ** 2 + 2.0 * self.rem_mps2 * max(0.0, afstand_m))

    def _log(self, pos, modus, wp_idx, koers_doel, stuurhoek, doel_kmh, dist_wp, lookahead, xte, regelaar):
        if not self.drive_logger:
            return
        try:
            self.drive_logger.log_regel(
                modus=modus, wp_idx=wp_idx, lat=pos["lat"], lon=pos["lon"], fix=pos.get("fix", 0),
                hdop=pos.get("hdop", 99.0), heading_echt=pos["heading"], heading_doel=koers_doel,
                heading_fout=norm180(koers_doel - pos["heading"]), stuurhoek=stuurhoek, doel_kmh=doel_kmh,
                echt_kmh=pos.get("speed_kmh", 0.0), dist_wp=dist_wp, lookahead=lookahead, dt=self._dt,
                motor=self.vehicle.log_snapshot(), xte=xte, regelaar=regelaar, gnss=pos)
        except Exception as e:
            self.logger.error(f"Fout bij loggen: {e}")
