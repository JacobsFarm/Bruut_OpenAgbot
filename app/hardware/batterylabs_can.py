"""
BatteryLabs-accu (MBH3/MBH3+) op dezelfde CAN-bus als de VESC's.

De accu stuurt uit zichzelf, elke seconde, standaard 11-bits frames in
little-endian (CANopen-achtig). Bron: BatteryLabs CAN BSI Guide v2.4.

  0x18F  PACK DATA 1   lading (alle / actieve accu's), spanning, aantal accu's
  0x28F  PACK DATA 2   toestand, stroom, lader, min/max lading en temperatuur
  0x38F  PACK DATA 3   wat de accu nu toestaat: laad-/ontlaadstroom en -spanning
  0x48F+ INDIVIDUAL    per accu (node 15 = master, 16, 17, ... = slaves)
  0x58F+ SDO-antwoord  op een vraag van ons (capaciteit, SOH, cycli)

Daarnaast stuurt hij 0x351/0x355/0x356/0x35A in het formaat dat omvormers
gebruiken (Victron/Pylontech). Dat staat niet in de gids; we lezen er alleen
de nauwkeurigere stroom (0,1 A) en temperatuur (0,1 °C) uit, en de alarmbits.
Gemeten op de robot: 0x28F geeft ontladen als +1 A, 0x356 als -1,0 A.

Grenzen uit het datasheet MBH3 (BL_MBH3_31102_DS6): 14S, 58,8 V vol, 39,2 V
leeg, 60 A continu / 100 A 3 s, ontladen -20 tot 60 °C, laden 0 tot 45 °C.
Let op: onder 50 % lading en 25 uur niet gebruikt zet de accu CAN uit
(slaapstand); dan zie je hem pas terug na de key, de knop of 2 A stroom.

Wij schrijven niets naar de accu behalve leesvragen (SDO 0x40), en alleen als
'battery.can_sdo_poll' aan staat.
"""

import struct
import time
from collections import deque

STATES = {10: "Standby", 20: "Ready", 30: "Disengaged", 40: "Ontladen", 50: "Laden", 70: "Error"}
# Toestanden waarin een accu stroom kan leveren of opnemen
ACTIVE_STATES = (20, 40, 50)

# Datasheet MBH3, hoofdstuk 2 en 5
DISCHARGE_CONT_A = 60.0
TEMP_DISCHARGE_C = (-20, 60)
TEMP_CHARGE_C = (0, 45)
TEMP_MARGIN_C = 5

# Verbruik optellen: stroom x tijd. Een gat langer dan dit telt niet mee.
INTEGRATE_MAX_GAP_S = 2.0
POWER_WINDOW_S = 300.0  # gemiddeld vermogen over de laatste 5 minuten

MASTER_NODE = 15
ONLINE_S = 3.5          # frames komen elke seconde; na 3,5 s stil = weg
SDO_INTERVAL_S = 2.0    # één leesvraag per 2 s, verdeeld over de accu's

# SDO-leesvragen (index laag, index hoog, subindex) uit hoofdstuk 12 van de gids
SDO_READS = {
    "capaciteit": (30, 61, 0),     # data 0-1: volle capaciteit Ah, 2-3: resterend Ah
    "soh_pct": (30, 62, 0),
    "cycli": (30, 63, 0),
    "wh_sinds_laden": (30, 74, 0),
}
_SDO_BY_INDEX = {(lo | hi << 8, sub): name for name, (lo, hi, sub) in SDO_READS.items()}


def state_name(code):
    return None if code is None else STATES.get(code, f"onbekend ({code})")


class _Battery:
    """Eén accu uit het pak (INDIVIDUAL DATA 1 en de SDO-antwoorden)."""

    def __init__(self, node):
        self.node = node
        self.last_rx = None
        self.permission = None
        self.heating_mode = None
        self.heating = None
        self.chem = None
        self.cells = None
        self.soc = None
        self.state = None
        self.current = None
        self.temp = None
        # Via SDO, alleen als de accu antwoordt
        self.capacity_ah = None
        self.remaining_ah = None
        self.soh_pct = None
        self.cycles = None
        self.wh_since_charge = None

    def status(self, now):
        return {
            "node": self.node,
            "master": self.node == MASTER_NODE,
            "online": self.last_rx is not None and now - self.last_rx < ONLINE_S,
            "soc_pct": self.soc,
            "state": state_name(self.state),
            "current_a": self.current,
            "temp_c": self.temp,
            "cells": self.cells,
            "permission": self.permission,
            "heating_mode": self.heating_mode,
            "heating": self.heating,
            "capacity_ah": self.capacity_ah,
            "remaining_ah": self.remaining_ah,
            "soh_pct": self.soh_pct,
            "cycles": self.cycles,
            "wh_since_charge": self.wh_since_charge,
        }


class BatteryLabsPack:
    """
    Leest het BatteryLabs-pak mee van de CAN-bus. VescBus geeft elk standaard
    frame aan handle(); tick() mag regelmatig aangeroepen worden voor de
    SDO-leesvragen.
    """

    def __init__(self, sdo_poll=True):
        self.sdo_poll = sdo_poll
        self.last_rx = None
        self.frames = 0
        # PACK DATA 1
        self.soc = None
        self.soc_active = None
        self.voltage = None
        self.n_active = None
        self.n_passive = None
        # PACK DATA 2
        self.state = None
        self.current = None        # A, + = ontladen, hele ampères
        self.charger = None
        self.soc_max = None
        self.soc_min = None
        self.temp_max = None
        self.temp_min = None
        # PACK DATA 3
        self.max_charge_v = None
        self.max_charge_a = None
        self.max_discharge_a = None
        self.min_discharge_v = None
        # Omvormer-frames (0x35x)
        self.current_fine = None   # A, + = ontladen, 0,1 A
        self.current_fine_rx = None
        self.temp_fine = None
        self.alarm_bits = None
        self.batteries = {}
        # Verbruik van het hele pak sinds de app draait (uit stroom x spanning)
        self.used_ah = 0.0
        self.used_wh = 0.0
        self.charged_ah = 0.0
        self.charged_wh = 0.0
        self._last_integrate = None
        self._power_hist = deque()     # (tijd, W), één per seconde
        self._next_sdo = 0.0
        self._sdo_i = 0

    # ------------------------------------------------------------------
    # Ontvangen
    # ------------------------------------------------------------------
    def handle(self, arb_id, data, now=None):
        """True als het frame van de accu was."""
        now = time.monotonic() if now is None else now
        try:
            if arb_id == 0x18F and len(data) >= 8:
                self.soc, raw_v, self.soc_active, self.n_active, self.n_passive = struct.unpack_from("<BIBBB", data)
                self.voltage = round(raw_v / 1024.0, 2)
            elif arb_id == 0x28F and len(data) >= 8:
                (self.state, self.current, charger, self.soc_max, self.soc_min,
                 t_max, t_min) = struct.unpack_from("<BhBBBBB", data)
                self.charger = bool(charger)
                self.temp_max, self.temp_min = t_max - 55, t_min - 55
            elif arb_id == 0x38F and len(data) >= 8:
                v_ch, i_ch, i_dis, v_dis = struct.unpack_from("<HHHH", data)
                self.max_charge_v, self.max_charge_a = v_ch / 10.0, i_ch / 10.0
                self.max_discharge_a, self.min_discharge_v = i_dis / 10.0, v_dis / 10.0
            elif 0x48F <= arb_id <= 0x4FF and len(data) >= 8:
                bat = self._battery(arb_id - 0x480)
                perm, heat, bat.chem, bat.cells, bat.soc, bat.state, cur, temp = struct.unpack_from("<BBBBBBbB", data)
                bat.permission = perm == 1          # 1 = ja, 2 = nee
                bat.heating_mode = heat & 0x0F
                bat.heating = bool(heat & 0x10)
                bat.current, bat.temp = cur, temp - 55
                bat.last_rx = now
            elif 0x58F <= arb_id <= 0x5FF and len(data) >= 8:
                self._sdo_reply(arb_id - 0x580, data)
            elif arb_id == 0x356 and len(data) >= 6:
                _volt, cur, temp = struct.unpack_from("<hhh", data)
                self.current_fine = -cur / 10.0     # dit frame telt ontladen negatief
                self.current_fine_rx = now
                self.temp_fine = temp / 10.0
            elif arb_id == 0x35A and len(data) >= 4:
                self.alarm_bits = bytes(data).hex(" ") if any(data) else None
            elif arb_id in (0x351, 0x355):
                pass                                # zelfde als 0x38F / 0x18F
            else:
                return False
        except struct.error:
            return False
        self.last_rx = now
        self.frames += 1
        return True

    def _battery(self, node):
        bat = self.batteries.get(node)
        if bat is None:
            bat = self.batteries[node] = _Battery(node)
        return bat

    def _sdo_reply(self, node, data):
        if data[0] == 0x80:                         # abort: dit object kent hij niet
            return
        name = _SDO_BY_INDEX.get((data[1] | data[2] << 8, data[3]))
        if name is None:
            return
        bat = self._battery(node)
        lo, hi = struct.unpack_from("<HH", data, 4)
        if name == "capaciteit":
            bat.capacity_ah, bat.remaining_ah = lo, hi
        elif name == "soh_pct":
            bat.soh_pct = lo
        elif name == "cycli":
            bat.cycles = lo | hi << 16
        elif name == "wh_sinds_laden":
            bat.wh_since_charge = lo | hi << 16

    # ------------------------------------------------------------------
    # Leesvragen (SDO)
    # ------------------------------------------------------------------
    def tick(self, send_std, now=None):
        """Verbruik bijwerken, en één SDO-leesvraag per SDO_INTERVAL_S."""
        now = time.monotonic() if now is None else now
        self._integrate(now)
        if not self.sdo_poll or now < self._next_sdo or not self.online(now):
            return
        self._next_sdo = now + SDO_INTERVAL_S
        nodes = sorted(self.batteries) or [MASTER_NODE]
        names = list(SDO_READS)
        i = self._sdo_i % (len(nodes) * len(names))
        self._sdo_i += 1
        node, name = nodes[i // len(names)], names[i % len(names)]
        lo, hi, sub = SDO_READS[name]
        send_std(0x600 + node, bytes((0x40, lo, hi, sub, 0, 0, 0, 0)))

    # ------------------------------------------------------------------
    # Verbruik
    # ------------------------------------------------------------------
    def _integrate(self, now):
        """Stroom en vermogen optellen tot Ah en Wh; + = ontladen, - = laden."""
        last, self._last_integrate = self._last_integrate, now
        amps = self.current_a(now) if self.online(now) else None
        if amps is None or self.voltage is None or last is None:
            return
        dt = now - last
        if dt <= 0 or dt > INTEGRATE_MAX_GAP_S:
            return
        watts = amps * self.voltage
        if amps >= 0:
            self.used_ah += amps * dt / 3600.0
            self.used_wh += watts * dt / 3600.0
        else:
            self.charged_ah -= amps * dt / 3600.0
            self.charged_wh -= watts * dt / 3600.0
        hist = self._power_hist
        if not hist or now - hist[-1][0] >= 1.0:
            hist.append((now, watts))
        while hist and now - hist[0][0] > POWER_WINDOW_S:
            hist.popleft()

    def power_w(self, now=None):
        now = time.monotonic() if now is None else now
        amps = self.current_a(now) if self.online(now) else None
        return None if amps is None or self.voltage is None else amps * self.voltage

    def avg_power_w(self, now=None, min_span_s=30.0):
        """Gemiddeld vermogen over de laatste minuten; None als er te weinig is."""
        now = time.monotonic() if now is None else now
        hist = self._power_hist
        if len(hist) < 2 or hist[-1][0] - hist[0][0] < min_span_s or now - hist[-1][0] > ONLINE_S:
            return None
        return sum(w for _, w in hist) / len(hist)

    def remaining_ah_reported(self):
        """Resterende Ah volgens de accu's zelf (SDO), of None als niet alle antwoorden er zijn."""
        bats = [b for b in self.batteries.values() if b.last_rx is not None]
        if not bats or any(b.remaining_ah is None for b in bats):
            return None
        return float(sum(b.remaining_ah for b in bats))

    def wh_since_charge(self):
        vals = [b.wh_since_charge for b in self.batteries.values() if b.wh_since_charge is not None]
        return sum(vals) if vals else None

    # ------------------------------------------------------------------
    # Uitlezen
    # ------------------------------------------------------------------
    def online(self, now=None):
        now = time.monotonic() if now is None else now
        return self.last_rx is not None and now - self.last_rx < ONLINE_S

    def current_a(self, now=None):
        """Stroom van het hele pak, + = ontladen. De fijne waarde als die er is."""
        now = time.monotonic() if now is None else now
        if self.current_fine_rx is not None and now - self.current_fine_rx < ONLINE_S:
            return self.current_fine
        return None if self.current is None else float(self.current)

    def warnings(self, now=None):
        now = time.monotonic() if now is None else now
        if not self.online(now):
            return ["accu stuurt geen CAN-data meer"] if self.last_rx is not None else []
        out = []
        if self.state == 70:
            out.append("accu meldt Error: het pak is uitgeschakeld")
        elif self.state == 30:
            out.append("accu is Disengaged (veiligheidsgrens bereikt)")
        elif self.state == 10:
            out.append("accu staat op Standby: geen spanning op de uitgang")
        if self.n_passive:
            out.append(f"{self.n_passive} accu('s) passief: doen niet mee")
        if self.alarm_bits:
            out.append(f"accu-alarm (0x35A: {self.alarm_bits})")
        if self.max_discharge_a is not None and self.max_discharge_a <= 0 and self.state in ACTIVE_STATES:
            out.append("accu staat geen ontlaadstroom toe")
        lo, hi = TEMP_CHARGE_C if self.state == 50 else TEMP_DISCHARGE_C
        if self.temp_max is not None and self.temp_max >= hi - TEMP_MARGIN_C:
            out.append(f"accu warm: {self.temp_max} °C (grens {hi} °C)")
        if self.temp_min is not None and self.temp_min <= lo + TEMP_MARGIN_C:
            out.append(f"accu koud: {self.temp_min} °C (grens {lo} °C)")
        return out

    def status(self, now=None):
        now = time.monotonic() if now is None else now
        age = None if self.last_rx is None else now - self.last_rx
        temp = self.temp_fine
        if temp is None and self.temp_max is not None:
            temp = self.temp_max
        return {
            "online": self.online(now),
            "age_ms": None if age is None else round(age * 1000),
            "frames": self.frames,
            "soc_pct": self.soc,
            "soc_active_pct": self.soc_active,
            "soc_min_pct": self.soc_min,
            "soc_max_pct": self.soc_max,
            "voltage_v": self.voltage,
            "current_a": self.current_a(now),
            "state_code": self.state,
            "state": state_name(self.state),
            "charger": self.charger,
            "temp_c": temp,
            "temp_min_c": self.temp_min,
            "temp_max_c": self.temp_max,
            "active": self.n_active,
            "passive": self.n_passive,
            "max_charge_v": self.max_charge_v,
            "max_charge_a": self.max_charge_a,
            "max_discharge_a": self.max_discharge_a,
            "min_discharge_v": self.min_discharge_v,
            "alarm_bits": self.alarm_bits,
            "power_w": None if self.power_w(now) is None else round(self.power_w(now)),
            "avg_power_w": None if self.avg_power_w(now) is None else round(self.avg_power_w(now)),
            "used_ah": round(self.used_ah, 3),
            "used_wh": round(self.used_wh, 1),
            "charged_ah": round(self.charged_ah, 3),
            "charged_wh": round(self.charged_wh, 1),
            "remaining_ah_reported": self.remaining_ah_reported(),
            "wh_since_charge": self.wh_since_charge(),
            "warnings": self.warnings(now),
            "batteries": [self.batteries[n].status(now) for n in sorted(self.batteries)],
        }


class BatteryGuard:
    """
    Accubewaking voor de aandrijving: eerst melden, dan rustiger rijden, en
    pas stoppen als de accu het echt niet meer kan of wil. Doel: de accu nooit
    zelf de stroom laten afsnijden, want dan valt ook de Jetson uit.

    Niveaus (status()["level"]):
      ok        niets aan de hand
      let_op    melding vooraf, rijdt normaal (bijna leeg, stroom loopt op, kou)
      afremmen  maximale snelheid omlaag (factor) tot de stroom weer past
      stop      niet rijden; komt in drive_fault, de navigators stoppen hun missie

    Stuurt de accu niets (geen CAN of een andere accu), dan grijpt de bewaking
    niet in: dan rijdt hij zoals voorheen. Instellingen: battery.protection.
    """

    DEFAULTS = {
        "enabled": True,
        "warn_current_pct": 65,     # melden vanaf dit deel van de toegestane stroom
        "derate_current_pct": 80,   # vanaf hier afremmen ...
        "min_factor": 0.4,          # ... tot deze fractie van de topsnelheid op 100 %
        "over_limit_stop_s": 5.0,   # langer boven 100 % = stoppen
        "stop_hold_s": 10.0,        # zo lang blijft die stop staan
        "min_allowed_a": 15.0,      # staat de accu minder toe: stoppen
        "low_allowed_a": 30.0,      # staat hij minder toe: melden
        "stop_soc_pct": 3,          # lading: stoppen
        "derate_soc_pct": 5,        # lading: rustiger (factor 0,6)
        "warn_soc_pct": 10,         # lading: melden, terug naar de laadplek
        "low_voltage_margin_v": 1.5,  # binnen zoveel van de minimumspanning: rustiger
        "recover_per_s": 0.1,       # zo snel mag de snelheid weer omhoog
        "charger_stop_s": 10.0,     # zo lang laden bij stilstand = lader aangesloten
    }

    def __init__(self, pack, config=None):
        self.pack = pack
        cfg = dict(self.DEFAULTS)
        cfg.update(config or {})
        self.cfg = cfg
        self.enabled = bool(cfg["enabled"])
        self.stop = None            # reden, of None
        self.factor = 1.0           # maximale snelheid als fractie van de topsnelheid
        self.derate_reason = None
        self.warnings = []
        self.level = "ok"
        self._over_since = None
        self._stop_until = 0.0
        self._stop_reason_hold = None
        self._charge_still_since = None
        self._last = None

    def update(self, now=None, moving=False):
        """
        moving: rolt de robot nu (gevraagde of gemeten snelheid niet 0). Laden
        tijdens het rijden is terugwinnen (bergaf, afremmen), geen lader: dan
        niet stoppen. Pas laden bij stilstand, langer dan charger_stop_s, telt
        als lader aangesloten.
        """
        now = time.monotonic() if now is None else now
        dt = 0.0 if self._last is None else min(now - self._last, 1.0)
        self._last = now
        p, c = self.pack, self.cfg
        warnings = list(p.warnings(now))
        stop, factor, reason = None, 1.0, None

        if p.online(now):
            amps = p.current_a(now)
            limit = p.max_discharge_a if p.max_discharge_a else DISCHARGE_CONT_A
            ratio = None if amps is None or limit <= 0 else amps / limit

            # Laden: bij stilstand een lader, tijdens het rijden terugwinnen
            charging = bool(p.charger) or p.state == 50
            if charging and not moving:
                self._charge_still_since = self._charge_still_since or now
            else:
                self._charge_still_since = None
            charger_connected = (self._charge_still_since is not None
                                 and now - self._charge_still_since >= c["charger_stop_s"])

            # --- Stoppen ------------------------------------------------
            if p.state == 70:
                stop = "accu meldt Error"
            elif p.state == 30:
                stop = "accu is Disengaged (veiligheidsgrens bereikt)"
            elif p.state == 10:
                stop = "accu staat op Standby: geen spanning"
            elif charger_connected:
                stop = "lader aangesloten"
            elif p.max_discharge_a is not None and p.max_discharge_a < c["min_allowed_a"]:
                stop = f"accu staat maar {p.max_discharge_a:.0f} A toe"
            elif p.soc is not None and p.soc <= c["stop_soc_pct"]:
                stop = f"accu leeg ({p.soc} %)"

            if ratio is not None and ratio > 1.0:
                self._over_since = self._over_since or now
                if now - self._over_since >= c["over_limit_stop_s"]:
                    self._stop_until = now + c["stop_hold_s"]
                    self._stop_reason_hold = (f"accustroom {amps:.0f} A langer dan {c['over_limit_stop_s']:.0f} s "
                                              f"boven de toegestane {limit:.0f} A")
                    self._over_since = None
            else:
                self._over_since = None
            if stop is None and now < self._stop_until:
                stop = self._stop_reason_hold

            # --- Afremmen -----------------------------------------------
            if ratio is not None:
                start = c["derate_current_pct"] / 100.0
                if ratio > start:
                    span = max(1.0 - start, 0.01)
                    f = 1.0 - (ratio - start) / span * (1.0 - c["min_factor"])
                    factor, reason = max(c["min_factor"], f), f"accustroom {amps:.0f} van {limit:.0f} A"
                elif ratio > c["warn_current_pct"] / 100.0:
                    warnings.append(f"accustroom {amps:.0f} van de toegestane {limit:.0f} A")
            if (p.min_discharge_v and p.voltage is not None
                    and p.voltage <= p.min_discharge_v + c["low_voltage_margin_v"] and factor > 0.5):
                factor, reason = 0.5, f"spanning {p.voltage:.1f} V dicht bij het minimum {p.min_discharge_v:.1f} V"
            if p.soc is not None and p.soc <= c["derate_soc_pct"] and factor > 0.6:
                factor, reason = 0.6, f"accu bijna leeg ({p.soc} %)"

            # --- Melden -------------------------------------------------
            if p.soc is not None and c["derate_soc_pct"] < p.soc <= c["warn_soc_pct"]:
                warnings.append(f"accu bijna leeg ({p.soc} %): terug naar de laadplek")
            if (moving and amps is not None and amps < 0 and p.max_charge_a
                    and -amps > p.max_charge_a):
                warnings.append(f"terugwinnen {-amps:.0f} A, de accu laat maar {p.max_charge_a:.0f} A laden")
            if (p.max_discharge_a is not None and c["min_allowed_a"] <= p.max_discharge_a < c["low_allowed_a"]):
                warnings.append(f"accu beperkt de stroom tot {p.max_discharge_a:.0f} A (kou, warmte of lading)")
        else:
            self._over_since = None
            self._charge_still_since = None

        if not self.enabled:
            stop, factor, reason = None, 1.0, None

        # Snel omlaag, langzaam weer omhoog: geen pendelen rond de grens
        if factor < self.factor:
            self.factor = factor
        else:
            self.factor = min(factor, self.factor + c["recover_per_s"] * dt)
        self.stop = stop
        self.derate_reason = reason if self.factor < 0.999 else None
        if self.derate_reason is None and self.factor < 0.999:
            self.derate_reason = "accu: snelheid komt weer op"
        self.warnings = warnings
        self.level = ("stop" if stop else "afremmen" if self.factor < 0.999
                      else "let_op" if warnings else "ok")
        return self

    def status(self):
        return {
            "enabled": self.enabled,
            "level": self.level,
            "stop": self.stop,
            "factor": round(self.factor, 2),
            "derate_reason": self.derate_reason,
            "warnings": self.warnings,
        }
